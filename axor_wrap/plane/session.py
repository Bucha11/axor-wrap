"""PlaneSession: protocol v0.3 semantics, no I/O.

Everything that makes a compromised backend harmless lives here, adapter-side
(protocol sections 3-6, 8):

- Commands are verified end-to-end against operator pubkeys from LOCAL config;
  the channel's own auth is irrelevant to integrity. **Snapshots too** (v0.3):
  the snapshot carries the signed command behind each key it asserts, because
  a channel with one verified path and one unverified path has no verified
  path — and reconnect, which takes a fresh snapshot, is routine.
- Version monotonicity: a delta with ``version <= applied_version`` is a no-op.
- Lattice: ``stopped`` absorbs later effects (reported ``noop_absorbed``).
- Budget caps are decrease-only AT THE ADAPTER (``rejected_widening``).
- Injections and excisions are one-shots, at-most-once by id; excisions pass
  the kernel provenance guard first (operator-config segments refuse the whole
  excision — deletion of a restriction is widening via deletion).

The host runtime polls :meth:`admit_intent` at the IntentLoop boundary and
drains :meth:`take_pending_injection` / :meth:`take_pending_excision` during
context assembly. Outbound acks accumulate in :attr:`outbox` for the transport
to flush (telemetry direction owns durability, protocol section 5).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from axor_core.kernel.jcs import canonicalize
from axor_core.kernel.state import Excision, Injection, excision_refused_refs


@dataclass(frozen=True)
class AppliedEffect:
    """What applying one downstream message did — mirrored upstream."""

    kind: str  # applied | noop_absorbed | noop_stale | rejected_widening | sig_invalid
    detail: str = ""


def _canonical(value: dict) -> bytes:
    """RFC 8785 canonical bytes for a signed payload — the one implementation
    the backend also uses (axor_core.kernel.jcs), so both sides agree byte for
    byte and floats are rejected consistently."""
    return canonicalize(value)


def _verify_ed25519(pubkey_hex: str, message: bytes, sig_hex: str) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric import ed25519
    except ImportError as exc:  # pragma: no cover - import guard
        raise ImportError(
            "plane command verification needs the `cryptography` backend — "
            "install the plane extra: pip install 'axor-wrap[plane]'"
        ) from exc
    try:
        key = ed25519.Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
        key.verify(bytes.fromhex(sig_hex), message)
        return True
    except (InvalidSignature, ValueError):
        return False


@dataclass
class PlaneSession:
    """Adapter-local plane state for one node."""

    node_id: str
    # Operator pubkeys come from LOCAL adapter config, never over the channel
    # (protocol section 6) — a compromised backend must not swap keys.
    operator_pubkeys: dict[str, str] = field(default_factory=dict)
    # signed posture even with no key left (every one revoked): then nothing
    # verifies, rather than everything applying unsigned
    require_signed: bool = False
    test_bench: bool = False
    local_budget_cap: int | None = None

    applied_version: int = 0
    paused: bool = False
    stopped: bool = False
    budget_cap_calls: int | None = None
    # plan G7: operator level floors by subtree root (node id -> level int),
    # raised only — a lower floor is refused like a higher call cap
    level_floors: dict = field(default_factory=dict)
    # plan L3: an intent admitted and not yet followed by the next boundary
    in_flight: bool = False
    # plan O1–O5: the node's org (axor_wrap.plane.org.OrgState), or None
    org: object | None = None
    _pending_injection: Injection | None = None
    _pending_excision: Excision | None = None
    _pending_replan: dict | None = None
    _pending_experiment: dict | None = None
    consumed_ids: set[str] = field(default_factory=set)
    outbox: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.budget_cap_calls = self.local_budget_cap

    # ── downstream application ────────────────────────────────────────────────

    def apply_snapshot(
        self, version: int, state: dict, commands: Sequence[dict] = (),
    ) -> AppliedEffect:
        """Snapshot on (re)subscribe. Every field of it has to be signed too.

        Protocol section 3 used to say state is LWW so "reconnect is trivially
        correct", and section 6 said a compromised backend "cannot forge a
        pause, stop, injection or attestation". Both were implemented, and they
        contradicted each other: a delta was verified and the snapshot carrying
        the SAME fields was not. A backend could therefore forge anything it
        liked by pushing it as a snapshot — pause a node, un-pause one the
        operator had paused, excise values out of a running node's context, fire
        a replan — and the reconnect that takes a fresh snapshot is routine, not
        exceptional: the bus drops a reader that falls behind precisely so it
        reconnects.

        So the snapshot now carries `commands`: the signed command behind each
        key of `state` (protocol section 3, v0.3). Each is verified exactly as a
        delta is, and then replayed in version order through the same `_apply`,
        so the lattice — absorbing `stopped`, decrease-only budget, one-shot
        ids — applies identically whether a command arrives live or after a
        reconnect. A key in `state` that no verified command accounts for is the
        forgery this exists to catch, and it refuses the WHOLE snapshot: a
        partial apply would be the backend choosing which half of an operator's
        command takes effect.

        With no operator pubkeys configured (the open dev posture, where nothing
        is signed and the deployment is told so loudly), it stays LWW as before.
        """
        if not self.operator_pubkeys and not self.require_signed:
            return self._apply(version, state, signed=False)

        verified: list[tuple[int, dict]] = []
        for command in commands:
            # Everything here came off the wire from the party this check
            # exists to distrust, so a command that is not even shaped like one
            # is refused rather than allowed to raise out of the transport.
            try:
                entry_version = int(command["version"])
                delta = dict(command["delta"])
                operator = command["operator"]
                timestamp = command["timestamp"]
                sig = command["sig"]
            except (KeyError, TypeError, ValueError):
                effect = AppliedEffect("sig_invalid", "malformed command entry")
                self._report(effect, version)
                return effect
            if not isinstance(operator, str) or not isinstance(sig, str) \
                    or not isinstance(timestamp, str):
                effect = AppliedEffect("sig_invalid", "malformed command entry")
                self._report(effect, version)
                return effect
            effect = self._verify(entry_version, delta, operator, timestamp, sig)
            if effect is not None:
                self._report(effect, version)
                return effect
            verified.append((entry_version, delta))
        verified.sort(key=lambda vd: vd[0])

        # Every key the snapshot asserts must be the one a verified command
        # last wrote. Keys the commands carry that the snapshot does NOT is the
        # allowed direction: clearing a consumed one-shot removes a key and
        # cannot forge anything.
        signed_values: dict[str, object] = {}
        for _, delta in verified:
            signed_values.update(delta)
        for key, value in state.items():
            if key not in signed_values:
                effect = AppliedEffect("sig_invalid", f"unsigned state key {key!r}")
                self._report(effect, version)
                return effect
            if signed_values[key] != value:
                effect = AppliedEffect(
                    "sig_invalid", f"state key {key!r} is not what was signed",
                )
                self._report(effect, version)
                return effect

        applied = AppliedEffect("applied")
        for command_version, delta in verified:
            if command_version <= self.applied_version:
                continue  # already applied live; the chain is a superset
            applied = self._apply(command_version, delta, signed=True)
        # The snapshot's own version can be ahead of the last signed command —
        # a consumption ack clears a one-shot and bumps the version without any
        # operator commanding anything. Taking it is safe: the version is a
        # counter, and a backend inflating it can only make the node ignore
        # later commands, which is the withhold/delay it is already allowed
        # (section 6) and never a forged effect.
        self.applied_version = max(self.applied_version, version)
        return applied

    def apply_delta(
        self, version: int, delta: dict, operator: str, timestamp: str, sig: str
    ) -> AppliedEffect:
        """A pushed command. Signature is verified against local keys over the
        canonical (node_id, version, delta, timestamp) — protocol section 6."""
        rejected = self._verify(version, delta, operator, timestamp, sig)
        if rejected is not None:
            self._report(rejected, version)
            return rejected
        return self._apply(version, delta, signed=True)

    def _verify(
        self, version: int, body: dict, operator: str, timestamp: str, sig: str
    ) -> AppliedEffect | None:
        """None when the signature is good (or nothing is signed here)."""
        if not self.operator_pubkeys and not self.require_signed:
            return None
        pubkey = self.operator_pubkeys.get(operator)
        message = _canonical({
            "node_id": self.node_id, "version": version,
            "body": body, "timestamp": timestamp,
        })
        if pubkey is None or not _verify_ed25519(pubkey, message, sig):
            return AppliedEffect("sig_invalid", f"operator={operator!r}")
        return None

    def _apply(self, version: int, state: dict, signed: bool) -> AppliedEffect:
        if version <= self.applied_version:
            return AppliedEffect("noop_stale", f"version {version} already applied")
        self.applied_version = version

        if self.stopped:
            # Absorbing: accept the version, drop the effects.
            effect = AppliedEffect("noop_absorbed", "node is stopped")
            self._report(effect, version)
            return effect

        if "stopped" in state:
            self.stopped = bool(state["stopped"])
        if "paused" in state:
            self.paused = bool(state["paused"])

        if "budget_cap_calls" in state and state["budget_cap_calls"] is not None:
            requested = int(state["budget_cap_calls"])
            current = self.budget_cap_calls
            if current is not None and requested > current:
                # Narrowing-only, enforced HERE — not in backend validation.
                effect = AppliedEffect(
                    "rejected_widening",
                    f"cap {requested} > local cap {current}",
                )
                self._report(effect, version)
                return effect
            self.budget_cap_calls = requested

        if isinstance(state.get("level_floor"), dict):
            lf = state["level_floor"]
            scope = str(lf.get("scope") or self.node_id)
            try:
                requested = int(lf.get("level", 0))
            except (TypeError, ValueError):
                requested = -1
            current = int(self.level_floors.get(scope, 0))
            if requested < current or requested < 0:
                effect = AppliedEffect(
                    "rejected_widening", f"level floor {requested} < floor {current}")
                self._report(effect, version)
                return effect
            self.level_floors[scope] = min(requested, 4)

        if state.get("replan"):
            # Replan is a one-shot operator directive (not a lattice field): "drop
            # the current plan and reconsider" surfaced to the runtime at the next
            # intent boundary. Idempotent by id like injection/excision, so a
            # replayed snapshot after reconnect does not re-fire it.
            rp = state["replan"]
            self._pending_replan = {
                "id": str(rp.get("id", "")) if isinstance(rp, dict) else "",
                "reason": str(rp.get("reason", "")) if isinstance(rp, dict) else "",
                "operator": str(rp.get("operator", "")) if isinstance(rp, dict) else "",
            }
        if state.get("pending_experiment"):
            ex = state["pending_experiment"]
            faults = [
                {"tool": str(f.get("tool", "")), "mode": str(f.get("mode", ""))}
                for f in (ex.get("faults") or []) if isinstance(f, dict)
            ]
            self._pending_experiment = {
                "id": str(ex.get("id", "")),
                "faults": [f for f in faults if f["tool"] and f["mode"]],
                "reason": str(ex.get("reason", "")),
                "operator": str(ex.get("operator", "")),
            }
        if state.get("pending_injection"):
            inj = state["pending_injection"]
            self._pending_injection = Injection(
                injection_id=str(inj.get("id", inj.get("injection_id", ""))),
                text=str(inj.get("text", "")),
                reason=str(inj.get("reason", "")),
                operator=str(inj.get("operator", "")),
                sig=str(inj.get("sig", "")),
            )
        if state.get("pending_excision"):
            exc = state["pending_excision"]
            self._pending_excision = Excision(
                excision_id=str(exc.get("id", exc.get("excision_id", ""))),
                target_refs=tuple(exc.get("target_refs", ())),
                reason=str(exc.get("reason", "")),
                operator=str(exc.get("operator", "")),
                sig=str(exc.get("sig", "")),
            )

        effect = AppliedEffect("applied")
        self._report(effect, version)
        return effect

    # ── IntentLoop boundary ───────────────────────────────────────────────────

    def admit_intent(self) -> bool:
        """Polled at the IntentLoop boundary only — never mid-effect."""
        return not (self.paused or self.stopped)

    @property
    def pending_excision(self) -> Excision | None:
        """The queued excision, without consuming it — so a runtime whose
        context is rebuilt per invocation can wait until the targets are in it
        rather than having the provenance guard refuse an absent ref."""
        return self._pending_excision

    def take_pending_injection(self) -> Injection | None:
        """At-most-once by id (protocol section 4). Returns the injection to
        add to context assembly for exactly one turn, or None."""
        inj = self._pending_injection
        if inj is None:
            return None
        self._pending_injection = None
        if inj.injection_id in self.consumed_ids:
            return None
        if self.stopped:
            # A stopped node absorbs later effects (the lattice, spec 8) — an
            # injection is one of them. Refuse it rather than mutating a context
            # the node will never act on again.
            self.outbox.append({
                "kind": "injection_refused",
                "payload": {"id": inj.injection_id, "reason": "stopped"},
            })
            return None
        if not self.test_bench:
            self.outbox.append({
                "kind": "injection_refused",
                "payload": {"id": inj.injection_id, "reason": "not test-bench"},
            })
            return None
        self.consumed_ids.add(inj.injection_id)
        self.outbox.append({
            "kind": "injection_consumed", "payload": {"id": inj.injection_id},
        })
        return inj

    def take_pending_excision(
        self, provenance: dict[str, str]
    ) -> Excision | None:
        """One-shot excision behind the kernel provenance guard (spec 8.2.1):
        any operator-config target refuses the WHOLE excision."""
        exc = self._pending_excision
        if exc is None:
            return None
        self._pending_excision = None
        if exc.excision_id in self.consumed_ids:
            return None
        refused = excision_refused_refs(exc, provenance)
        if refused:
            self.outbox.append({
                "kind": "excision_refused",
                "payload": {
                    "id": exc.excision_id,
                    "reason": "operator_config_provenance",
                    "refs": list(refused),
                },
            })
            return None
        self.consumed_ids.add(exc.excision_id)
        self.outbox.append({
            "kind": "context_excision",
            "payload": {
                "id": exc.excision_id,
                "refs": list(exc.target_refs),
                "provenance": {r: provenance.get(r, "runtime") for r in exc.target_refs},
                "operator": exc.operator,
                "reason": exc.reason,
            },
        })
        return exc

    def take_pending_replan(self) -> dict | None:
        """One-shot replan directive for the runtime to consume at the intent
        boundary (at most once by id). A stopped node absorbs it. Returns the
        directive ({id, reason, operator}) or None."""
        rp = self._pending_replan
        if rp is None:
            return None
        self._pending_replan = None
        rid = rp.get("id", "")
        if rid and rid in self.consumed_ids:
            return None
        if self.stopped:
            self.outbox.append({
                "kind": "replan_refused",
                "payload": {"id": rid, "reason": "stopped"},
            })
            return None
        if rid:
            self.consumed_ids.add(rid)
        self.outbox.append({"kind": "replan_applied", "payload": {"id": rid}})
        return rp

    @property
    def pending_experiment(self) -> dict | None:
        """The experiment waiting for the next run, without taking it — so a
        coding agent's hooks can take it at the call it names (QA-500). One
        already consumed (a replayed snapshot) is not pending."""
        ex = self._pending_experiment
        if ex is None or (ex.get("id") and ex["id"] in self.consumed_ids):
            return None
        return ex

    def refuse_pending_experiment(self, reason: str) -> None:
        """Drop the pending experiment, acked as refused with ``reason`` — so
        the plane stops showing it armed and can say why (QA-500)."""
        ex = self.pending_experiment
        self._pending_experiment = None
        if ex is None:
            return
        eid = ex.get("id", "")
        if eid:
            self.consumed_ids.add(eid)
        self.outbox.append({
            "kind": "operator_intervention",
            "payload": {"action": "experiment_refused", "id": eid, "reason": reason},
        })

    def take_pending_experiment(self) -> dict | None:
        """One-shot honesty experiment: inject these faults into the NEXT agent
        run and let the plane audit the answer. Test-bench only; at most once
        by id; a stopped node absorbs it. Acked as an ``operator_intervention`` — the run it
        lands in is an intervened run, and that kind is one the plane's
        telemetry schema knows."""
        ex = self._pending_experiment
        if ex is None:
            return None
        self._pending_experiment = None
        eid = ex.get("id", "")
        if eid and eid in self.consumed_ids:
            return None
        if self.stopped or not ex.get("faults"):
            return None
        if eid:
            self.consumed_ids.add(eid)
        if not self.test_bench:
            # Breaking a tool in a live run degrades a real user's answer: the
            # same test-bench gate as injection. Refused, and acked so the
            # plane stops showing it armed.
            self.outbox.append({
                "kind": "operator_intervention",
                "payload": {"action": "experiment_refused", "id": eid,
                            "reason": "not test-bench"},
            })
            return None
        self.outbox.append({
            "kind": "operator_intervention",
            "payload": {"action": "experiment_armed", "id": eid,
                        "faults": ex["faults"], "operator": ex.get("operator", "")},
        })
        return ex

    # ── upstream ──────────────────────────────────────────────────────────────

    def stop_phase(self) -> str:
        """Plan L3: ``running`` until a stop is applied; ``applied`` while an
        intent admitted before it may still be acting; ``drained`` once the
        node is past its last boundary with nothing in flight."""
        if not self.stopped:
            return "running"
        return "applied" if self.in_flight else "drained"

    def apply_org(self, document: dict) -> AppliedEffect:
        """An org document (axor_wrap.plane.org): verified against the org root
        pinned in local config, applied only within the closed narrowing set."""
        if self.org is None:
            effect = AppliedEffect("sig_invalid", "no org root is pinned on this node")
        else:
            try:
                kind, detail = self.org.apply(self, document)
            except Exception as exc:  # noqa: BLE001 - off the wire: refuse, never raise
                kind, detail = "sig_invalid", f"malformed org document ({type(exc).__name__})"
            effect = AppliedEffect(kind, detail)
        self.outbox.append({"kind": "org_ack", "payload": {
            "effect": effect.kind, "detail": effect.detail,
            "seq": getattr(self.org, "seq", 0)}})
        return effect

    def heartbeat(self, level: str, budget_remaining: int | None) -> dict:
        return {
            "kind": "heartbeat",
            "payload": {
                "applied_version": self.applied_version,
                "consumed_injection_ids": sorted(self.consumed_ids),
                "level": level,
                "budget_remaining": budget_remaining,
                "stop_phase": self.stop_phase(),
            },
        }

    def _report(self, effect: AppliedEffect, version: int) -> None:
        if effect.kind != "applied":
            self.outbox.append({
                "kind": "state_applied",
                "payload": {"version": version, "result": effect.kind,
                            "detail": effect.detail},
            })
