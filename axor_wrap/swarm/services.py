"""The three processes of a mass swarm (control plane docs/swarm-fleet-v0.1.md §2a).

* :class:`ControllerService` — ours, in the cloud. Reconciles the signed spec
  against the hosts' heartbeats and asks for orders. It holds no key: it can
  decide, not act.
* :class:`SignerService` — the client's, next to the federation key. Signs an
  order only if it fits the operator-signed spec (core
  ``kernel.swarm.order_refusal``), fills in the lease terms itself, and
  keeps running agents' leases alive up to ``offline_grace`` when the plane
  is gone.
* :class:`HostService` — the client's machines. Starts an agent only on a
  spawn order the signer signed for this host; stops it when its lease runs
  out; applies an operator's signed command when its selector matches the
  labels the agent was spawned with.

Each is a ``step(now)`` over a :class:`~axor_wrap.swarm.relay.Relay`, so a
test drives all three against one in-memory plane, and ``run`` just loops.
"""
from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

from axor_core.federation.signing import Signer, Verifier
from axor_core.federation.swarm import (
    ORDER_TAG,
    SwarmSigner,
    SwarmTrust,
    addressed,
    signed_bytes,
)
from axor_core.kernel.swarm import lane_aggregate
from axor_core.swarm.controller import SwarmController

from axor_wrap.swarm.launcher import Launcher
from axor_wrap.swarm.relay import Relay

LocalSend = Callable[[str, dict], None]     # (host, message): the client's own network


def _say(who: str, text: str) -> None:
    print(f"[axor swarm {who}] {text}", file=sys.stderr, flush=True)


def _agent(lane: str, slot: int, attempt: int) -> str:
    return f"{lane}/{slot}#{attempt}"


# ── ours: the controller ──────────────────────────────────────────────────────

class ControllerService:
    def __init__(self, relay: Relay, trust: SwarmTrust, *, started: int,
                 host_stale: int = 90, grace: int = 60) -> None:
        self.relay, self.trust, self.grace = relay, trust, grace
        self.host_stale, self.started = host_stale, started
        self.ctl: SwarmController | None = None
        self._beats: dict[str, dict] = {}
        self._host_seen: dict[str, int] = {}
        self._inbox: list[dict] = []
        self._reported_inbox = 0
        self._reported_trips = 0

    def _take(self, msg: Mapping, now: int) -> None:
        kind = msg.get("kind")
        if kind == "spec":
            if self.ctl is None:
                try:
                    self.ctl = SwarmController(self.trust, msg["signed"], grace=self.grace)
                except ValueError as exc:
                    self._inbox.append({"kind": "spec_refused", "reason": str(exc)})
            else:
                why = self.ctl.apply_spec(msg["signed"])
                if why:
                    self._inbox.append({"kind": "spec_refused", "reason": why})
        elif kind == "heartbeats":
            host = str(msg.get("host", ""))
            self._host_seen[host] = now
            for agent, beat in (msg.get("agents") or {}).items():
                slot = agent.split("#", 1)[0]
                self._beats[slot] = {"agent": agent, **{k: beat[k] for k in
                                     ("turns", "tokens", "finished", "level") if k in beat}}
        elif kind == "gate_event":
            event = dict(msg.get("event") or {})
            if event.get("kind") != "gate_result" or event.get("verdict") != "pass":
                self._inbox.append(event)
        elif kind == "refused":
            self._inbox.append({"kind": "signer_refused", **dict(msg.get("refusal") or {})})
        elif kind == "proposal" and self.ctl is not None:
            # an agent's "more hands": its spawn labels come from the host
            # that started it, not from what it says
            why = self.ctl.agent_spawn(msg.get("labels") or {}, int(msg.get("count", 1)),
                                       reason=str(msg.get("reason", "")))
            _say("controller", why)

    def step(self, now: int, *, lane_stats: Mapping | None = None) -> list:
        for msg in self.relay.receive("controller"):
            self._take(msg, now)
        if self.ctl is None:
            return []
        for msg in self.relay.receive("commands"):
            signed = msg.get("signed") or {}
            doc = signed.get("doc") or {}
            if doc.get("command") == "lift_breaker" and doc.get("breaker") == "merge_queue":
                continue                      # the gate runner's, not the controller's
            why = (self.ctl.lift_breaker(signed) if doc.get("command") == "lift_breaker"
                   else self.ctl.command(signed))
            if why:
                self._inbox.append({"kind": "command_refused", "reason": why})
        spec = self.ctl.spec
        down = [h for h in spec.hosts()
                if now - self._host_seen.get(h, self.started) > self.host_stale]
        beats, self._beats = self._beats, {}
        where = {(s.lane, s.index): s.host for s in self.ctl.slots}   # before this tick
        decisions = self.ctl.tick(now, beats, down_hosts=down, lane_stats=lane_stats)
        orders: list[dict] = []
        for d in decisions:
            if d.kind == "slot_spawn":
                labels = self.ctl.labels(d.lane, d.slot)
                orders.append({"order": "spawn", "agent": _agent(d.lane, d.slot, d.attempt),
                               "lane": d.lane, "host": d.host,
                               "template_version": d.template_version, "labels": labels})
            else:
                agent = _agent(d.lane, d.slot, d.attempt)
                host = where.get((d.lane, d.slot))
                if host:
                    # narrowing: any party may ask a host to stop an agent
                    self.relay.send(f"host.{host}", {"kind": "stop_agent", "agent": agent,
                                                          "reason": d.reason})
                self.relay.send("signer", {"kind": "ended", "agent": agent})
        spawned = {o["agent"] for o in orders}
        for s in self.ctl.slots:
            if s.live and s.agent not in spawned:
                orders.append({"order": "lease", "agent": s.agent, "host": s.host})
        if orders:
            self.relay.send("signer", {"kind": "orders", "orders": orders})
        self._report(beats)
        return decisions

    def _report(self, beats: Mapping[str, Mapping]) -> None:
        ctl = self.ctl
        assert ctl is not None
        rows = [{"lane": k.split("/")[0], **v} for k, v in beats.items()]
        lanes, exceptions = lane_aggregate(rows)
        for s in ctl.slots:
            lanes.setdefault(s.lane, {"agents": 0, "tokens": 0, "levels": {}})
        for lane in lanes:
            lanes[lane]["slots"] = sum(1 for s in ctl.slots if s.lane == lane and s.live)
            lanes[lane]["replicas"] = next((ln.replicas for ln in ctl.spec.lanes
                                            if ln.name == lane), 0)
            lanes[lane]["tripped"] = sorted(b for ln, b in ctl.tripped if ln == lane)
        inbox = self._inbox[self._reported_inbox:] + ctl.inbox[self._reported_trips:]
        self._reported_inbox, self._reported_trips = len(self._inbox), len(ctl.inbox)
        try:
            self.relay.report({"lanes": lanes, "exceptions": exceptions, "inbox": inbox,
                               "spec_version": ctl.spec.version,
                               "slots": {s.key: {"agent": s.agent, "host": s.host,
                                                 "attempt": s.attempt, "live": s.live}
                                         for s in ctl.slots}})
        except Exception as exc:  # noqa: BLE001 - a report lost is resent next tick
            _say("controller", f"report not sent: {exc}")


# ── the client's: the signer ──────────────────────────────────────────────────

class SignerService:
    def __init__(self, relay: Relay, key: Signer, pubkey: str, trust: SwarmTrust,
                 signed_spec: Mapping, *, local_send: LocalSend | None = None) -> None:
        spec = trust.spec(signed_spec)
        if spec is None:
            raise ValueError("swarm spec: not signed by a pinned operator")
        self.relay, self.local_send = relay, local_send
        self.signer = SwarmSigner(key, pubkey, trust, spec)
        self.hosts: dict[str, str] = {}          # agent -> host
        # current main, as the gate runner last signed it (plan M13: a merge
        # only on a base equal to it)
        self.main_sha = ""
        self.main_seq = 0

    def _gate_main(self, signed: Mapping) -> None:
        doc = self.signer.trust.gate_result(signed, self.signer.spec)
        if doc is None or doc.get("type") != "main":
            _say("signer", "a 'main' announcement not signed by the spec's gate key")
            return
        seq = doc.get("seq")
        if isinstance(seq, int) and seq > self.main_seq:
            self.main_seq, self.main_sha = seq, str(doc.get("main_sha", ""))

    def _merge(self, signed: Mapping, now: int) -> None:
        doc = signed.get("doc") or {}
        if doc.get("type") != "result" or doc.get("verdict") != "pass":
            return                                   # a refusal: nothing to sign
        if doc.get("gate") not in self.signer.spec.gate_pool:
            _say("signer", f"a result from {doc.get('gate')!r}, not a gate_pool host")
            return
        order = {"order": "merge", "pr": doc.get("pr"), "base_sha": doc.get("base_sha"),
                 "head_sha": doc.get("head_sha_after_rebase"), "gate": doc.get("gate"),
                 "issued": now}
        out = self.signer.sign_order(order, now=now, main_sha=self.main_sha, gate_result=signed)
        if out is None:
            refusal = self.signer.refused[-1]
            _say("signer", refusal["reason"])
            self.relay.send("controller", {"kind": "refused", "refusal": refusal})
            return
        self.relay.send(f"gate.{doc.get('gate')}", {"kind": "signed", "signed": out})

    def _deliver(self, host: str, msg: dict, *, online: bool) -> None:
        if online:
            try:
                self.relay.send(f"host.{host}", msg)
                return
            except Exception:  # noqa: BLE001 - fall through to the local path
                pass
        if self.local_send is not None:
            self.local_send(host, msg)

    def _sign(self, order: Mapping, now: int, *, online: bool) -> None:
        kind = order.get("order")
        agent = str(order.get("agent", ""))
        host = str(order.get("host") if kind == "spawn" else self.hosts.get(agent, ""))
        # the lease terms are the signer's, never the controller's
        full = {"order": kind, "agent": agent, "host": host, "issued": now,
                "ttl": self.signer.spec.lease_ttl}
        if kind == "spawn":
            full.update(lane=order.get("lane"), template_version=order.get("template_version"),
                        labels=dict(order.get("labels") or {}))
        signed = self.signer.sign_order(full, now=now)
        if signed is None:
            refusal = self.signer.refused[-1]
            _say("signer", refusal["reason"])
            if online:
                try:
                    self.relay.send("controller", {"kind": "refused", "refusal": refusal})
                except Exception:  # noqa: BLE001 - it is in the local log either way
                    pass
            return
        if kind == "spawn":
            self.hosts[agent] = host
        self._deliver(host, {"kind": "signed", "signed": signed}, online=online)

    def step(self, now: int) -> None:
        try:
            msgs = self.relay.receive("signer")
        except Exception:  # noqa: BLE001 - the plane is unreachable
            # keep running agents' leases alive, up to offline_grace — then
            # order_refusal says no and they lose their effects
            for agent in list(self.signer.spawned):
                self._sign({"order": "lease", "agent": agent}, now, online=False)
            return
        self.signer.plane_seen(now)
        for msg in msgs:
            kind = msg.get("kind")
            if kind == "spec":
                if (msg["signed"].get("doc") or {}).get("version") == self.signer.spec.version:
                    continue                       # the one it started with
                why = self.signer.take_spec(msg["signed"])
                if why:
                    _say("signer", why)
            elif kind == "ended":
                self.signer.ended(str(msg.get("agent")))
                self.hosts.pop(str(msg.get("agent")), None)
            elif kind == "orders":
                for order in msg.get("orders") or ():
                    self._sign(order, now, online=True)
            elif kind == "gate_main":
                self._gate_main(msg.get("signed") or {})
            elif kind == "gate_result":
                self._merge(msg.get("signed") or {}, now)


# ── the client's: a host ──────────────────────────────────────────────────────

class HostService:
    def __init__(self, relay: Relay, name: str, federation: Verifier, trust: SwarmTrust,
                 launcher: Launcher) -> None:
        self.relay, self.name, self.federation = relay, name, federation
        self.trust, self.launcher = trust, launcher
        self.agents: dict[str, dict[str, Any]] = {}  # agent -> {labels, lease_until, ...}
        self.refused: list[str] = []
        self.local: list[dict] = []                  # what the signer sent directly

    def _verified(self, signed: Mapping) -> dict | None:
        doc, sig = signed.get("doc"), signed.get("sig")
        if not isinstance(doc, Mapping) or not isinstance(sig, str):
            return None
        try:
            ok = self.federation.verify(signed_bytes(ORDER_TAG, doc), bytes.fromhex(sig))
        except Exception:  # noqa: BLE001 - a malformed signature verifies nothing
            ok = False
        return dict(doc) if ok else None

    def _take(self, msg: Mapping, now: int) -> None:
        kind = msg.get("kind")
        if kind == "stop_agent":
            self._end(str(msg.get("agent")), str(msg.get("reason", "stopped")))
            return
        if kind != "signed":
            return
        order = self._verified(msg.get("signed") or {})
        if order is None or order.get("host") != self.name:
            self.refused.append("order not signed by the federation key for this host")
            return
        agent = str(order["agent"])
        until = int(order["issued"]) + int(order["ttl"])
        if order["order"] == "spawn":
            if agent in self.agents:
                return
            labels = dict(order.get("labels") or {})
            self.launcher.start(agent, labels, str(order.get("template_version")))
            self.agents[agent] = {"labels": labels, "lease_until": until, "paused": False}
        elif order["order"] == "lease" and agent in self.agents:
            # issued + ttl: a replayed old lease extends nothing
            held = self.agents[agent]
            held["lease_until"] = max(held["lease_until"], until)

    def _end(self, agent: str, reason: str) -> None:
        if agent in self.agents:
            self.launcher.stop(agent)
            self.agents[agent]["ended"] = reason

    def _command(self, signed: Mapping) -> None:
        for agent, held in self.agents.items():
            if held.get("ended"):
                continue
            cmd = addressed(self.trust, signed, held["labels"])
            if cmd is None:
                continue
            name = cmd.get("command")
            if name == "pause":
                self.launcher.pause(agent)
                held["paused"] = True
            elif name == "resume" and held["paused"]:
                self.launcher.resume(agent)
                held["paused"] = False
            elif name in ("stop", "recycle", "drain"):
                self._end(agent, str(name))
            elif name == "quarantine":
                held["quarantined"] = True

    def step(self, now: int) -> None:
        msgs: list[dict] = []
        commands: list[dict] = []
        try:
            msgs = self.relay.receive(f"host.{self.name}")
            commands = self.relay.receive("commands")
        except Exception:  # noqa: BLE001 - the plane is down: keep going on leases
            pass
        msgs, self.local = msgs + self.local, []
        for msg in msgs:
            self._take(msg, now)
        for msg in commands:
            self._command(msg.get("signed") or {})
        beats = {}
        for agent, held in self.agents.items():
            if held.get("ended"):
                continue
            if now > held["lease_until"]:
                # no lease, no effects: the agent stops here; its slot moves on
                self._end(agent, "lease_expired")
                continue
            if not self.launcher.alive(agent):
                held["ended"] = "exited"
            beats[agent] = {"finished": bool(held.get("ended")),
                            "level": "PAUSED" if held["paused"] else "NORMAL"}
        try:
            self.relay.send("controller", {"kind": "heartbeats", "host": self.name,
                                           "agents": beats})
        except Exception:  # noqa: BLE001 - the next beat carries the same
            pass

    def live(self) -> list[str]:
        return sorted(a for a, h in self.agents.items() if not h.get("ended"))


def run(step: Callable[[int], object], period: float) -> None:
    while True:
        try:
            step(int(time.time()))
        except Exception as exc:  # noqa: BLE001 - the loop outlives a bad tick
            _say("loop", f"{type(exc).__name__}: {exc}")
        time.sleep(period)


__all__ = ["ControllerService", "HostService", "SignerService", "run"]
