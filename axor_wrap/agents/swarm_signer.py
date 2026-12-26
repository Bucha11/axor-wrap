"""The client's swarm signer (plan M13).

The hosted controller decides (``axor_core.kernel.controller``) but holds no
key. Every effect it wants is an order that this signer signs, on the client,
only if the order fits the spec an operator signed and the narrowing commands
signed since. The signer checks this itself and never relies on the
controller to have done so:

* **Spawn:**
  - the order's lane and variant are in force;
  - the slot's previous attempt is fenced;
  - the spawn stays within ``replicas``, with every attempt that may still run
    counted: a fence is the plane's word, and does not prove that the agent
    stopped. A fenced attempt counts until the lease signed for it is over,
    unless the new one takes its place in the same slot of the same host,
    which ends the old one first. Such a spawn is not refused: it waits;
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
loses no narrowing, no live attempt and no order sequence. What it cannot
stand on again locks it (``locked``): with an org ceiling that does not hold,
or a state it cannot read, it signs nothing until a newer ceiling holds or a
person resets it (``reset``). Every decision, signed or refused, is logged. A bare KMS would sign anything, so the signer
always fronts it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private

log = logging.getLogger("axor.signer")
_NOT_RUNNING = frozenset({"stop", "pause", "drain"})
LEASE_MAX = 900
LEASE_SLACK = 60          # a host ends an agent this soon after its lease: its pass, its clock, the kill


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
    until: float = 0.0        # the end of the last lease signed for it: it may run until then


class _Later(Exception):  # noqa: N818 - no failure: the order waits
    """An order that will hold once agents that may still run have ended."""

    def __init__(self, why: str, until: float) -> None:
        super().__init__(why)
        self.until = until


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
                 lease_max: int = LEASE_MAX, offline_grace: int = 1800,
                 clock: Callable[[], float] = time.time, log_path: Path | None = None,
                 state_path: Path | None = None, own_ceiling: dict | None = None) -> None:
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
        self.own_ceiling = own_ceiling         # the org's, from this laptop's own keys: held without the plane
        self._lock = threading.RLock()
        # what is in force: the spec and its commands (_raw) under the org
        # ceiling (O2), which applies last
        self.effective: Any = None
        self._raw: Any = None
        self._ceiling: Any = None
        self._ceiling_env: dict | None = None
        self.attempts: dict[str, _Attempt] = {}
        # fenced attempts whose slot went on at another host, and may still run
        self._ending: list[tuple[str, _Attempt]] = []
        self._waits: dict[str, tuple] = {}           # said once: the spawn each slot waits with
        self.plane_seen_at = clock()
        self._seq = 0
        self._spec_env: dict | None = None
        self._spawned: dict[str, tuple[tuple, dict]] = {}
        self._commands: list[dict] = []
        self._broken = False           # its state could not be read
        self._why = ""                 # why what it kept does not stand
        self._quiet_until = 0.0        # after a reset: agents it forgot may still run
        self.decisions: list[dict] = []
        self._restore()
        self._own()

    # ── what the operator signed ─────────────────────────────────────────────

    def take_spec(self, envelope: Any) -> str | None:  # noqa: ANN401
        """Take a signed spec version. Returns None when taken, else why not.
        A version newer than the one in force widens, so it is taken only on
        fresh word naming it (O1 heads); an older one never, and none while the
        signer is locked. The version applied before a restart stands again on
        its chain alone (``_stand``)."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _fo_verify

        with self._lock:
            if self.locked:
                return self._refuse("spec", self.locked)
            now = int(self.clock())
            got = self._read_spec(envelope, now)
            if isinstance(got, str):
                return self._refuse("spec", got)
            doc, body, root, spec = got
            if self.effective is not None and spec.seq <= self.effective.spec.seq:
                return self._refuse("spec", "not newer than the version in force")
            _ns, fresh, fchain = self.trust._namespace_freshness(str(body["namespace"]))
            org_f, org_chain = self.trust._org_freshness()
            refused = ko.may_widen(root, doc, fresh, fchain, org_f, org_chain,
                                   self.trust.state["crl"], now, _fo_verify)
            if refused is not None:
                return self._refuse("spec", f"not current: {refused.reason}")
            self._set(sw.effective(spec))
            self._spec_env = envelope
            self._commands = []
            self._why = ""
            self._record("spec", True, {"seq": spec.seq})
            self._save()
            return None

    def _read_spec(self, envelope: Any, now: int) -> Any:  # noqa: ANN401
        """``(doc, body, root, spec)``, or why it is not this swarm's."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _within

        got = self._verified(envelope, now)
        if isinstance(got, str):
            return got
        doc, body, root, _auth = got
        seq = body.get("seq")
        if body.get("kind") != "spec" or body.get("swarm") != self.swarm:
            return "not this swarm's spec"
        if not isinstance(seq, int) or isinstance(seq, bool):
            return "a spec names its seq"
        if not _within(str(body.get("namespace", "")), self.spec_namespace):
            return "outside the swarm's namespace"
        spec = sw.parse_signed_spec(body, seq)
        return spec.reason if isinstance(spec, ko.Refusal) else (doc, body, root, spec)

    def take_command(self, envelope: Any) -> str | None:  # noqa: ANN401
        """Take a signed narrowing command (O3 closed set, M5): one from the
        swarm's own namespace, or the org's brake. An ops agent's key (M13b,
        ``service:ops_delegate``) signs only narrowing commands, within the
        selector its certificate constrains it to, while it is in date; one
        taken before a restart stands again as it was signed."""
        with self._lock:
            if self.effective is None:
                return self._refuse("command", self.locked or "no spec in force")
            out = self._narrowed(self._raw, envelope)
            if isinstance(out, str):
                return self._refuse("command", out)
            self._set(out)
            self._commands.append(envelope)
            self._record("command", True, {"action": envelope["doc"]["body"].get("action")})
            self._save()
            return None

    def _narrowed(self, raw: Any, envelope: Any, *, as_signed: bool = False) -> Any:  # noqa: ANN401
        """What is in force with the command on it, or why it does not hold."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents.signed import _within

        got = self._verified(envelope, int(self.clock()), as_signed=as_signed)
        if isinstance(got, str):
            return got
        body = got[1]
        if body.get("kind") != "command":
            return "not a command"
        ns = str(body.get("namespace", ""))
        if not (_within(ns, self.spec_namespace) or _within(ns, "org")):
            return "outside the swarm's namespace"
        # a constrained signer (its scope, checked against its chain's
        # constraints) commands only what its scope selects
        scope = body.get("scope") or {}
        selector = body.get("selector")
        if isinstance(scope, dict) and isinstance(selector, dict):
            if scope.get("swarm", self.swarm) != self.swarm:
                return "its signer is bound to another swarm"
            for k, v in scope.items():
                if k in sw.SELECTOR_KEYS and selector.get(k) != v:
                    return f"outside its signer's {k}"
            if set(scope) & sw.SELECTOR_KEYS and body.get("action") == "halt_merge_train":
                return ("the merge train is the whole swarm's: "
                        "a signer bound to a selector cannot halt it")
        out = sw.apply_command(raw, body)
        return out.reason if isinstance(out, ko.Refusal) else out

    def _set(self, raw: Any) -> None:  # noqa: ANN401
        from axor_core.kernel import swarm as sw

        self._raw = raw
        self.effective = sw.cap(raw, self._ceiling)

    def take_ceiling(self, envelope: Any) -> str | None:  # noqa: ANN401
        """Take the org ceiling (O2), signed by an ``org_admin``: a newer one
        only. It applies at once over the spec and its commands; a lower one
        narrows what runs, a higher one gives back no more than the spec. One
        the admin signed and this version cannot read may be lower: it locks."""
        from axor_core.kernel import org as ko

        with self._lock:
            if self._broken:
                return self._refuse("ceiling", self.locked)
            got = self._read_ceiling(envelope)
            if isinstance(got, str):
                return self._refuse("ceiling", got)
            seq, ceiling = got
            if seq <= self.ceiling_seq:
                return self._refuse("ceiling", "not newer than the ceiling in force")
            self._ceiling_env = envelope
            if isinstance(ceiling, ko.Refusal):
                self._ceiling, self._why = None, ceiling.reason
                self._save()
                return self._refuse("ceiling", ceiling.reason)
            self._ceiling = ceiling
            self._record("ceiling", True, {"seq": seq})
            self._stand()                  # what waited for a ceiling that holds
            self._save()
            return None

    def _read_ceiling(self, envelope: Any, *, as_signed: bool = False) -> Any:  # noqa: ANN401
        """``(seq, the ceiling or a Refusal: it cannot be read)`` of one an
        ``org_admin`` signed, or why it is none."""
        from axor_core.kernel import swarm as sw

        got = self._verified(envelope, int(self.clock()), as_signed=as_signed)
        if isinstance(got, str):
            return got
        body, auth = got[1], got[3]
        seq = body.get("seq")
        if body.get("kind") != "org_ceiling" or not isinstance(seq, int) \
                or isinstance(seq, bool):
            return "not an org ceiling with its seq"
        if auth.role != "org_admin":
            return "an org ceiling is an org_admin's"
        return seq, sw.parse_ceiling(body.get("ceiling"))

    @property
    def ceiling_seq(self) -> int:
        """Of the ceiling it runs under, or waits with (0: none)."""
        return (self._ceiling_env or {}).get("doc", {}).get("body", {}).get("seq", 0)

    # ── locked ───────────────────────────────────────────────────────────────

    @property
    def locked(self) -> str:
        """Why it signs nothing ("": it signs). It follows from what is kept,
        so a restart does not lift it."""
        way = f"`axor-wrap swarm reset-signer {self.swarm}` on its computer"
        if self._broken:
            return f"locked: the signer's state cannot be read; {way} starts it anew"
        if self._ceiling_env is not None and self._ceiling is None:
            return (f"locked: the org ceiling {self.ceiling_seq} does not hold ({self._why}); "
                    f"a newer one, or {way}, lifts it")
        return ""

    def stand_again(self) -> None:
        """Locked, or its spec did not stand: tried again on what is kept, for
        the org's word may have come since, or a person has reset it."""
        with self._lock:
            if self.locked or (self._spec_env is not None and self._raw is None):
                was = self._why
                if self.state_path is not None:
                    self._restore()
                else:
                    self._stand()
                self._own()
                if self._why != was:
                    log.warning("axor signer of %s: %s", self.swarm, self.locked or self._why or "signs again")

    def _own(self) -> None:
        if not self._broken and self.own_ceiling and self.own_ceiling["doc"]["body"]["seq"] > self.ceiling_seq:
            self.take_ceiling(self.own_ceiling)

    def _stand(self) -> None:
        """Put in force what is kept, verified again: the ceiling first, for no
        spec runs without the one it had; then the spec and its commands."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        self._why = ""
        if self._ceiling_env is not None and self._ceiling is None:
            got = self._read_ceiling(self._ceiling_env, as_signed=True)
            if isinstance(got, str) or isinstance(got[1], ko.Refusal):
                self._why = got if isinstance(got, str) else got[1].reason
                return
            self._ceiling = got[1]
        if self._raw is None and self._spec_env is not None:
            got = self._read_spec(self._spec_env, int(self.clock()))
            if isinstance(got, str):
                self._why = f"the spec it ran does not hold: {got}"
                return
            raw = sw.effective(got[3])
            stands = []
            for env in self._commands:
                out = self._narrowed(raw, env, as_signed=True)
                if isinstance(out, str):               # void since its key was compromised
                    self._refuse("command", out)
                    continue
                raw = out
                stands.append(env)
            self._raw, self._commands = raw, stands
        if self._raw is not None:
            self._set(self._raw)

    def plane_seen(self) -> None:
        """The plane answered: its word is current."""
        with self._lock:   # kept with the next save: a restart only waits longer
            self.plane_seen_at = self.clock()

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
        """``{"signed": envelope}`` or ``{"refused": why}``; or ``{"wait": why,
        "until": time}``: not yet, and the same order is asked again."""
        with self._lock:
            kind = order.get("kind") if isinstance(order, dict) else None
            if self.locked:
                why = self._refuse(str(kind), self.locked, order if isinstance(order, dict) else None)
                # with no state it says nothing of the slot: "none live" would not be true
                return {"refused": why} if self._broken else \
                    self._holds({"refused": why}, order.get("slot") if isinstance(order, dict) else None)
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
            before = {k: _Attempt(**asdict(v)) for k, v in self.attempts.items()}, list(self._ending)
            try:
                checked = check(order)
                if isinstance(checked, str):
                    raise ValueError(checked)
                envelope = self._sign_body(str(kind), checked)
            except _Later as exc:             # raised before anything is taken
                asked = (order.get("attempt"), order.get("host"))
                if self._waits.get(str(slot)) != asked:
                    self._waits[str(slot)] = asked
                    self._refuse(str(kind), str(exc), order)
                return {"wait": str(exc), "until": exc.until}
            except (TypeError, ValueError, KeyError) as exc:
                self.attempts, self._ending = before            # nothing taken by a refused order
                return self._refused(str(kind), str(exc), order, slot)
            except Exception as exc:  # noqa: BLE001 - a signing failure takes nothing
                self.attempts, self._ending = before
                return self._refused(str(kind), f"could not sign: {exc}", order, slot)
            if kind == "spawn_order":
                c = checked
                self._spawned[c["slot"]] = ((c["attempt"], c["host"], c["lane"],
                                             c["variant"]), envelope)
                self._waits.pop(c["slot"], None)
                self.attempts[c["slot"]].until = envelope["doc"]["body"]["not_after"]
            elif kind == "lease_order":
                a = self.attempts[checked["slot"]]
                a.until = max(a.until, checked["until"])
            self._record(str(kind), True, checked)
            self._save()
            return {"signed": envelope}

    def _refused(self, kind: str, why: str, order: dict, slot: Any) -> dict:  # noqa: ANN401
        """A refusal, with what this signer holds for the slot: the plane
        follows it (the last attempt signed, and whether it is live)."""
        return self._holds({"refused": self._refuse(kind, why, order)}, slot)

    def _holds(self, out: dict, slot: Any) -> dict:  # noqa: ANN401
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
        if self.clock() < self._quiet_until:
            return "reset: agents it signed before may still run until their leases end"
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
        room = state.replicas[variant] - live
        if room < 1:
            return f"beyond replicas ({state.replicas[variant]}) for {lane}/{variant}"
        now = self.clock()
        ending = [(s, a) for s, a in (*self._ending, *((s, a) for s, a in self.attempts.items() if not a.live))
                  if a.until + LEASE_SLACK > now and (s, a.host) != (slot, host)]
        ends = sorted(a.until for _, a in ending if (a.lane, a.variant) == (lane, variant))
        if len(ends) >= room:
            until = ends[len(ends) - room] + LEASE_SLACK
            raise _Later(f"beyond replicas ({state.replicas[variant]}) for {lane}/{variant}, counting agents "
                         f"that were fenced and may run until their leases end, in {int(until - now) + 1} s",
                         until)
        self._ending = [(s, a) for s, a in ending if s == slot or a is not self.attempts.get(s)]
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
        got = self._verified(order.get("gate"), int(self.clock()))
        if isinstance(got, str):
            return f"the gate result does not hold: {got}"
        body, got = got[1], got[3]
        if body.get("kind") != "gate_result":
            return "not a gate result"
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
        if not main:
            return "where the main branch is now cannot be read: no merges"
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
        if self.state_path is None or self._broken:      # what cannot be read is a person's to look at
            return
        write_private(self.state_path, {
            "spec": self._spec_env, "commands": self._commands, "ceiling": self._ceiling_env,
            # "until" on its own: an axor-wrap from before it still reads the rest
            "attempts": {k: {f: x for f, x in asdict(v).items() if f != "until"}
                         for k, v in self.attempts.items()},
            "until": {k: v.until for k, v in self.attempts.items()},
            "ending": [[k, asdict(v)] for k, v in self._ending],
            "spawned": {k: [list(v[0]), v[1]] for k, v in self._spawned.items()},
            "seq": self._seq, "plane_seen_at": self.plane_seen_at,
            "quiet_until": self._quiet_until})

    def _restore(self) -> None:
        """What this signer held before a restart: the ceiling, the spec and the
        commands are verified again, never trusted from the file. The attempts,
        the order sequence and the plane's last word are taken as kept."""
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            body = json.loads(self.state_path.read_text(encoding="utf-8"))
            seq, seen, quiet = int(body["seq"]), float(body["plane_seen_at"]), float(body.get("quiet_until") or 0.0)
            # kept by an axor-wrap from before leases were: at most a whole one from now
            until, last = body.get("until") or {}, self.clock() + self.lease_max
            attempts = {str(k): _Attempt(**v, until=float(until.get(k, last)))
                        for k, v in body["attempts"].items()}
            ending = [(str(k), _Attempt(**v)) for k, v in body.get("ending") or []]
            spawned = {str(k): (tuple(v[0]), v[1]) for k, v in body["spawned"].items()}
            commands = list(body["commands"])
            ceiling, spec = body["ceiling"], body["spec"]
            if not all(x is None or isinstance(x["doc"]["body"], dict) for x in (ceiling, spec)):
                raise ValueError("a kept document is none")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            if not self._broken:
                log.error("the signer's state %s could not be read, it signs nothing: %r", self.state_path, exc)
            self._broken = True
            return
        self._broken = False
        self._seq, self.plane_seen_at, self._quiet_until = seq, seen, quiet
        self.attempts, self._ending, self._spawned = attempts, ending, spawned
        self._ceiling_env, self._spec_env, self._commands = ceiling, spec, commands
        self._ceiling = self._raw = self.effective = None
        self._stand()

    @staticmethod
    def reset(state_path: Path, now: float) -> Path | None:
        """A person's word: what was kept is put aside (returned: where), and
        the signer starts anew. Until the last lease it may have signed is
        over it starts no agent: it no longer knows which ones run."""
        aside = None
        if state_path.exists():
            aside = state_path.with_name(f"{state_path.stem}.{int(now)}.aside")
            state_path.rename(aside)
        write_private(state_path, {
            "spec": None, "commands": [], "ceiling": None, "attempts": {}, "spawned": {},
            # past every number it can have used: an order's name is never given twice
            "seq": int(now), "plane_seen_at": now, "quiet_until": now + LEASE_MAX})
        return aside

    def _verified(self, envelope: Any, now: int, *, as_signed: bool = False) -> Any:  # noqa: ANN401
        """``(doc, body, root, authority)`` of a signed ``{doc, chain}`` under
        the org root, or why it does not hold."""
        from axor_core.kernel import org as ko

        from axor_wrap.agents.signed import _fo_verify

        try:
            doc, chain = envelope["doc"], envelope["chain"]
            body = doc["body"]
        except (TypeError, KeyError):
            return "not a signed document"
        root = self.trust.root(now)
        if isinstance(root, ko.Refusal):
            return f"no root: {root.reason}"
        got = ko.chain_valid(root, chain, doc, now, self.trust.state["crl"], _fo_verify,
                             as_signed=as_signed)
        return got.reason if isinstance(got, ko.Refusal) else (doc, body, root, got)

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
