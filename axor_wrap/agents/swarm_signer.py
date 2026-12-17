"""The client's swarm signer (plan M13).

The hosted controller decides (``axor_core.kernel.controller``) but holds no
key. Every effect it wants is an order that this signer signs, on the client,
only if the order fits the spec an operator signed and the narrowing commands
signed since. The signer checks this itself and never relies on the
controller to have done so:

* **Spawn:**
  - the order's lane and variant are in force;
  - the slot's previous attempt is fenced;
  - the spawn stays within ``replicas``;
  - the host is a known host in one of the spec's pools, never a gate host;
  - the template is the spec's;
  - no stop, pause or drain holds the spawn labels.
* **Lease:** only for a live attempt this signer spawned, for no longer than
  ``lease_max``. Never while a stop holds the attempt. Never beyond the lane's
  replicas, taken in slot order, as the controller keeps them.
* **Merge:**
  - only on a gate result signed by a ``service:gate`` certificate constrained
    to this repository;
  - for the same head;
  - with ``base_sha`` equal to current main;
  - never while the merge train is halted.
* **When the plane is unreachable,** running agents keep their leases until
  ``offline_grace``, and no new spawn or merge is signed.

The signer signs only the fields it checked, in the types it checked. It
writes the spawn labels itself (M4). It keeps its state on disk, so a restart
loses no narrowing, no live attempt and no order sequence. Every decision,
signed or refused, is logged. A bare KMS would sign anything, so the signer
always fronts it.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("axor.signer")
_NOT_RUNNING = frozenset({"stop", "pause", "drain"})


@dataclass(frozen=True)
class HostInfo:
    pool: str
    gate: bool = False


@dataclass
class _Attempt:
    lane: str
    variant: str
    host: str
    attempt: int
    live: bool = True


def _str(order: dict, key: str) -> str:
    value = order.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} is text")
    return value


def _whole(order: dict, key: str) -> int:
    value = order.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{key} is a whole number")
    return value


class SwarmSigner:
    def __init__(self, trust: Any, swarm: str, spec_namespace: str, *,  # noqa: ANN401
                 signer_sk: str, signer_chain: list, repo: str,
                 hosts: dict[str, HostInfo], main_sha: Callable[[], str],
                 lease_max: int = 900, offline_grace: int = 1800,
                 clock: Callable[[], float] = time.time, log_path: Path | None = None,
                 state_path: Path | None = None) -> None:
        self.trust = trust
        self.swarm = swarm
        self.spec_namespace = spec_namespace
        self._sk = signer_sk
        self._chain = list(signer_chain)
        self.repo = repo
        self.hosts = dict(hosts)
        self.main_sha = main_sha
        self.lease_max = lease_max
        self.offline_grace = offline_grace
        self.clock = clock
        self.log_path = log_path
        self.state_path = state_path
        self._lock = threading.RLock()
        # what is in force: the spec and its commands (_raw) under the org
        # ceiling (O2), which applies last
        self.effective: Any = None
        self._raw: Any = None
        self._ceiling: Any = None
        self._ceiling_env: dict | None = None
        self.attempts: dict[str, _Attempt] = {}
        self.plane_seen_at = clock()
        self._seq = 0
        self._spec_env: dict | None = None
        self._spawned: dict[str, tuple[tuple, dict]] = {}
        self._commands: list[dict] = []
        self.decisions: list[dict] = []
        self._restore()

    # ── what the operator signed ─────────────────────────────────────────────

    def take_spec(self, envelope: Any, *, restoring: bool = False) -> str | None:  # noqa: ANN401
        """Take a signed spec version. Returns None when taken, else why not.
        A version newer than the one in force widens, so it is taken only on
        fresh word naming it (O1 heads); an older one never. The version
        applied before a restart stands again on its chain alone."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _fo_verify, _within

        with self._lock:
            now = int(self.clock())
            try:
                doc, chain = envelope["doc"], envelope["chain"]
                body = doc["body"]
            except (TypeError, KeyError):
                return self._refuse("spec", "not a signed document")
            seq = body.get("seq")
            if body.get("kind") != "spec" or body.get("swarm") != self.swarm:
                return self._refuse("spec", "not this swarm's spec")
            if not isinstance(seq, int) or isinstance(seq, bool):
                return self._refuse("spec", "a spec names its seq")
            if not _within(str(body.get("namespace", "")), self.spec_namespace):
                return self._refuse("spec", "outside the swarm's namespace")
            root = self.trust.root(now)
            if isinstance(root, ko.Refusal):
                return self._refuse("spec", f"no root: {root.reason}")
            crl = self.trust.state["crl"]
            got = ko.chain_valid(root, chain, doc, now, crl, _fo_verify)
            if isinstance(got, ko.Refusal):
                return self._refuse("spec", got.reason)
            if self.effective is not None and seq <= self.effective.spec.seq:
                return self._refuse("spec", "not newer than the version in force")
            if not restoring:
                _ns, fresh, fchain = self.trust._namespace_freshness(str(body["namespace"]))
                org_f, org_chain = self.trust._org_freshness()
                refused = ko.may_widen(root, doc, fresh, fchain, org_f, org_chain, crl, now,
                                       _fo_verify)
                if refused is not None:
                    return self._refuse("spec", f"not current: {refused.reason}")
            spec = sw.parse_spec({k: v for k, v in body.items() if k in sw._SPEC_KEYS}, seq)
            if isinstance(spec, ko.Refusal):
                return self._refuse("spec", spec.reason)
            self._set(sw.effective(spec))
            self._spec_env = envelope
            self._commands = []
            self._record("spec", True, {"seq": seq})
            self._save()
            return None

    def take_command(self, envelope: Any, *, restoring: bool = False) -> str | None:  # noqa: ANN401
        """Take a signed narrowing command (O3 closed set, M5): one from the
        swarm's own namespace, or the org's brake. An ops agent's key (M13b,
        ``service:ops_delegate``) signs only narrowing commands, within the
        selector its certificate constrains it to, while it is in date; one
        taken before a restart stands again as it was signed."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _fo_verify, _within

        with self._lock:
            if self.effective is None:
                return self._refuse("command", "no spec in force")
            now = int(self.clock())
            try:
                doc, chain = envelope["doc"], envelope["chain"]
                body = doc["body"]
            except (TypeError, KeyError):
                return self._refuse("command", "not a signed document")
            if body.get("kind") != "command":
                return self._refuse("command", "not a command")
            ns = str(body.get("namespace", ""))
            if not (_within(ns, self.spec_namespace) or _within(ns, "org")):
                return self._refuse("command", "outside the swarm's namespace")
            root = self.trust.root(now)
            if isinstance(root, ko.Refusal):
                return self._refuse("command", f"no root: {root.reason}")
            got = ko.chain_valid(root, chain, doc, now, self.trust.state["crl"], _fo_verify,
                                 as_signed=restoring)
            if isinstance(got, ko.Refusal):
                return self._refuse("command", got.reason)
            # a constrained signer (its scope, checked against its chain's
            # constraints) commands only what its scope selects
            scope = body.get("scope") or {}
            selector = body.get("selector")
            if isinstance(scope, dict) and isinstance(selector, dict):
                if scope.get("swarm", self.swarm) != self.swarm:
                    return self._refuse("command", "its signer is bound to another swarm")
                for k, v in scope.items():
                    if k in sw.SELECTOR_KEYS and selector.get(k) != v:
                        return self._refuse("command", f"outside its signer's {k}")
                if set(scope) & sw.SELECTOR_KEYS and body.get("action") == "halt_merge_train":
                    return self._refuse("command", "the merge train is the whole swarm's: "
                                        "a signer bound to a selector cannot halt it")
            out = sw.apply_command(self._raw, body)
            if isinstance(out, ko.Refusal):
                return self._refuse("command", out.reason)
            self._set(out)
            self._commands.append(envelope)
            self._record("command", True, {"action": body.get("action")})
            self._save()
            return None

    def _set(self, raw: Any) -> None:  # noqa: ANN401
        from axor_core.kernel import swarm as sw

        self._raw = raw
        self.effective = sw.cap(raw, self._ceiling)

    def take_ceiling(self, envelope: Any, *, restoring: bool = False) -> str | None:  # noqa: ANN401
        """Take the org ceiling (O2), signed by an ``org_admin``: a newer one
        only. It applies at once over the spec and its commands; a lower one
        narrows what runs, a higher one gives back no more than the spec."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _fo_verify

        with self._lock:
            now = int(self.clock())
            try:
                doc, chain = envelope["doc"], envelope["chain"]
                body = doc["body"]
            except (TypeError, KeyError):
                return self._refuse("ceiling", "not a signed document")
            seq = body.get("seq")
            if body.get("kind") != "org_ceiling" or not isinstance(seq, int) \
                    or isinstance(seq, bool):
                return self._refuse("ceiling", "not an org ceiling with its seq")
            held = (self._ceiling_env or {}).get("doc", {}).get("body", {}).get("seq", 0)
            if seq <= held:
                return self._refuse("ceiling", "not newer than the ceiling in force")
            root = self.trust.root(now)
            if isinstance(root, ko.Refusal):
                return self._refuse("ceiling", f"no root: {root.reason}")
            got = ko.chain_valid(root, chain, doc, now, self.trust.state["crl"], _fo_verify,
                                 as_signed=restoring)
            if isinstance(got, ko.Refusal):
                return self._refuse("ceiling", got.reason)
            if got.role != "org_admin":
                return self._refuse("ceiling", "an org ceiling is an org_admin's")
            ceiling = sw.parse_ceiling(body.get("ceiling"))
            if isinstance(ceiling, ko.Refusal):
                return self._refuse("ceiling", ceiling.reason)
            self._ceiling, self._ceiling_env = ceiling, envelope
            if self._raw is not None:
                self._set(self._raw)
            self._record("ceiling", True, {"seq": seq})
            if not restoring:              # the spec and commands are not back yet
                self._save()
            return None

    def plane_seen(self) -> None:
        """The plane answered: its word is current."""
        with self._lock:
            self.plane_seen_at = self.clock()
            self._save()

    def fenced(self, slot: str, attempt: int) -> None:
        """The controller fenced an attempt: no lease for it from now on."""
        with self._lock:
            a = self.attempts.get(slot)
            if a is not None and a.attempt == attempt and a.live:
                a.live = False
                self._record("fence", True, {"slot": slot, "attempt": attempt})
                self._save()

    # ── orders ───────────────────────────────────────────────────────────────

    def sign(self, order: dict) -> dict:
        """``{"signed": envelope}`` or ``{"refused": why}``."""
        with self._lock:
            kind = order.get("kind") if isinstance(order, dict) else None
            check = {"spawn_order": self._spawn, "lease_order": self._lease,
                     "merge_order": self._merge}.get(str(kind))
            if check is None:
                return {"refused": self._refuse(str(kind), f"no such order {kind!r}")}
            slot = order.get("slot") if kind in ("spawn_order", "lease_order") else None
            again = self._spawned.get(str(slot)) if kind == "spawn_order" else None
            held = self.attempts.get(str(slot)) if slot is not None else None
            if again is not None and held is not None and held.live and \
                    again[0] == (order.get("attempt"), order.get("host"), order.get("lane"),
                                 order.get("variant")):
                # the same spawn asked again (its answer was lost): the same
                # signature, never a second attempt
                return {"signed": again[1]}
            before = {k: _Attempt(**asdict(v)) for k, v in self.attempts.items()}
            try:
                checked = check(order)
                if isinstance(checked, str):
                    raise ValueError(checked)
                envelope = self._sign_body(str(kind), checked)
            except (TypeError, ValueError, KeyError) as exc:
                self.attempts = before            # nothing taken by a refused order
                return self._refused(str(kind), str(exc), order, slot)
            except Exception as exc:  # noqa: BLE001 - a signing failure takes nothing
                self.attempts = before
                return self._refused(str(kind), f"could not sign: {exc}", order, slot)
            if kind == "spawn_order":
                c = checked
                self._spawned[c["slot"]] = ((c["attempt"], c["host"], c["lane"],
                                             c["variant"]), envelope)
            self._record(str(kind), True, checked)
            self._save()
            return {"signed": envelope}

    def _refused(self, kind: str, why: str, order: dict, slot: Any) -> dict:  # noqa: ANN401
        """A refusal, with what this signer holds for the slot: the plane
        follows it (the last attempt signed, and whether it is live)."""
        out: dict = {"refused": self._refuse(kind, why, order)}
        if isinstance(slot, str):
            a = self.attempts.get(slot)
            out["held"] = {"attempt": a.attempt if a else 0, "live": bool(a and a.live)}
        return out

    def _offline(self) -> bool:
        return self.clock() - self.plane_seen_at > self.offline_grace

    def _stale(self) -> bool:
        # no new effects once the plane has been silent past a lease's span:
        # its word on the spec may have moved
        return self.clock() - self.plane_seen_at > self.lease_max

    def _labels(self, slot: str, lane: str, variant: str, host: str, attempt: int) -> dict:
        t = self.effective.spec.template
        return {"lane": lane, "variant": variant, "slot": slot, "host": host,
                "template": f"{t['id']}@{t['version']}", "cohort": "",
                "attempt": str(attempt),
                **self.effective.spec.variants.get(variant, {})}

    def _spawn(self, order: dict) -> dict | str:
        from axor_core.kernel import swarm as sw

        if self.effective is None:
            return "no spec in force"
        if self._stale():
            return "the plane is unreachable: no new spawns"
        slot, lane, variant = _str(order, "slot"), _str(order, "lane"), _str(order, "variant")
        host, attempt = _str(order, "host"), _whole(order, "attempt")
        state = self.effective.lanes.get(lane)
        if state is None or variant not in state.replicas:
            return f"no lane {lane!r} variant {variant!r} in the spec"
        info = self.hosts.get(host)
        if info is None:
            return f"host {host!r} is not one this signer knows"
        if info.gate:
            return "a gate host runs no agents"
        if info.pool not in self.effective.spec.pools:
            return f"host {host!r} is outside the spec's pools"
        template = self.effective.spec.template
        if order.get("template") != f"{template['id']}@{template['version']}":
            return "not the spec's template"
        labels = self._labels(slot, lane, variant, host, attempt)
        held_by = sw.holds(self.effective, labels) & _NOT_RUNNING
        if held_by:
            return f"held: {sorted(held_by)}"
        held = self.attempts.get(slot)
        if held is not None:
            if (held.lane, held.variant) != (lane, variant):
                return "the slot belongs to another lane"
            if held.live:
                return f"the slot's attempt {held.attempt} is live: fence it first"
            if attempt != held.attempt + 1:
                return f"the slot's next attempt is {held.attempt + 1}"
        elif attempt != 1:
            return "a new slot starts at attempt 1"
        live = sum(1 for a in self.attempts.values()
                   if a.live and (a.lane, a.variant) == (lane, variant))
        if live + 1 > state.replicas[variant]:
            return f"beyond replicas ({state.replicas[variant]}) for {lane}/{variant}"
        self.attempts[slot] = _Attempt(lane, variant, host, attempt)
        egress = list(self.effective.spec.egress)
        return {"slot": slot, "lane": lane, "variant": variant, "attempt": attempt,
                "host": host, "template": order["template"], "labels": labels,
                # the hosts the spec lets its agents reach beyond the forge (PG2)
                **({"egress": egress} if egress else {})}

    def _lease(self, order: dict) -> dict | str:
        from axor_core.kernel import swarm as sw

        slot, attempt, until = _str(order, "slot"), _whole(order, "attempt"), order.get("until")
        if not isinstance(until, (int, float)) or isinstance(until, bool):
            return "until is a time"
        until = int(until)
        a = self.attempts.get(slot)
        if a is None or a.attempt != attempt or not a.live:
            return "no live attempt this signer spawned"
        if until > self.clock() + self.lease_max:
            return f"a lease is at most {self.lease_max}s"
        if self._offline():
            return "the plane is unreachable past offline_grace: leases end"
        if until > self.plane_seen_at + self.offline_grace:
            return "a lease does not outlast offline_grace from the plane's last word"
        if self.effective is None:
            return "no spec in force"
        state = self.effective.lanes.get(a.lane)
        if state is None or a.variant not in state.replicas:
            return "its lane is not in the spec in force"
        if "stop" in sw.holds(self.effective, self._labels(slot, a.lane, a.variant, a.host,
                                                           a.attempt)):
            return "stopped"
        # beyond replicas (a scale_down): the slots past the count, in slot
        # order, as the controller keeps the first ones
        peers = sorted(s for s, x in self.attempts.items()
                       if x.live and (x.lane, x.variant) == (a.lane, a.variant))
        if peers.index(slot) >= state.replicas[a.variant]:
            return f"beyond replicas ({state.replicas[a.variant]})"
        return {"slot": slot, "attempt": attempt, "until": until, "host": a.host,
                "lane": a.lane}

    def _merge(self, order: dict) -> dict | str:
        from axor_core.kernel import org as ko

        from axor_wrap.agents.signed import _fo_verify

        if self.effective is None:
            return "no spec in force"
        if self.effective.merge_halted:
            return "the merge train is halted"
        if self._stale():
            return "the plane is unreachable: no merges"
        if order.get("repo") != self.repo:
            return "another repository"
        head, base, slot = _str(order, "head_sha"), _str(order, "base_sha"), _str(order, "slot")
        owner = self.attempts.get(slot)
        if owner is None:
            return "no slot this signer spawned"
        gate = order.get("gate") or {}
        try:
            doc, chain = gate["doc"], gate["chain"]
            body = doc["body"]
        except (TypeError, KeyError):
            return "no signed gate result"
        if body.get("kind") != "gate_result":
            return "not a gate result"
        now = int(self.clock())
        root = self.trust.root(now)
        if isinstance(root, ko.Refusal):
            return f"no root: {root.reason}"
        got = ko.chain_valid(root, chain, doc, now, self.trust.state["crl"], _fo_verify)
        if isinstance(got, ko.Refusal):
            return f"the gate result does not hold: {got.reason}"
        if got.role != "service:gate" or got.constraints.get("repo") != self.repo:
            return "not signed by this repository's gate"
        if body.get("verdict") != "pass":
            return "the gate did not pass it"
        if body.get("head_sha") != head:
            return "the gate judged another head"
        if body.get("lane") != owner.lane:
            # the gate scores a PR by its lane (M8b): the slot's, from its spawn
            return "the gate judged it for another lane than its slot's"
        main = self.main_sha()
        if body.get("base_sha") != main or base != main:
            return "judged against a base that is no longer main"
        return {"repo": self.repo, "head_sha": head, "base_sha": base, "slot": slot,
                "gate_doc": str(body.get("doc_id", ""))}

    # ── signing, state and the log ───────────────────────────────────────────

    def _sign_body(self, kind: str, checked: dict) -> dict:
        from axor_core.federation import org as fo

        now = int(self.clock())
        self._seq += 1
        org = self._chain[0]["body"]["org"] if self._chain else ""
        body = {**checked, "kind": kind, "org": org, "swarm": self.swarm,
                "doc_id": f"{kind}/{self._seq}", "seq": self._seq, "issued_at": now,
                "not_after": now + self.lease_max, "namespace": self.spec_namespace}
        return {"doc": fo.sign(body, self._sk), "chain": self._chain}

    def _save(self) -> None:
        if self.state_path is None:
            return
        body = json.dumps({"spec": self._spec_env, "commands": self._commands,
                           "ceiling": self._ceiling_env,
                           "attempts": {k: asdict(v) for k, v in self.attempts.items()},
                           "spawned": {k: [list(v[0]), v[1]] for k, v in self._spawned.items()},
                           "seq": self._seq, "plane_seen_at": self.plane_seen_at})
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".signer-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, self.state_path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    def _restore(self) -> None:
        """What this signer held before a restart: the spec and the commands
        are verified again, never trusted from the file. The attempts, the
        order sequence and the plane's last word are taken as kept."""
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            body = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.exception("the signer's state could not be read: it signs nothing new")
            return
        self._seq = int(body.get("seq") or 0)
        self.plane_seen_at = float(body.get("plane_seen_at") or 0.0)
        self.attempts = {str(k): _Attempt(**v) for k, v in
                         dict(body.get("attempts") or {}).items()}
        self._spawned = {str(k): (tuple(v[0]), v[1]) for k, v in
                         dict(body.get("spawned") or {}).items()}
        commands = list(body.get("commands") or [])
        if body.get("ceiling"):
            self.take_ceiling(body["ceiling"], restoring=True)
        if body.get("spec") and self.take_spec(body["spec"], restoring=True) is None:
            for env in commands:
                self.take_command(env, restoring=True)

    def _refuse(self, kind: str, why: str, order: dict | None = None) -> str:
        self._record(kind, False, order or {}, why)
        log.warning("axor signer refused a %s: %s", kind, why)
        return why

    def _record(self, kind: str, ok: bool, detail: dict, why: str = "") -> None:
        entry = {"ts": self.clock(), "kind": kind, "ok": ok, "why": why,
                 "detail": {k: v for k, v in detail.items() if k != "gate"}}
        self.decisions.append(entry)
        del self.decisions[:-10_000]
        if self.log_path is not None:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, default=str) + "\n")
            except OSError:
                log.exception("the signer's log could not be written")
