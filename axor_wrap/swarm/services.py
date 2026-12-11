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

import hashlib
import json
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from axor_core.federation.signing import Signer, Verifier
from axor_core.federation.swarm import (
    GATE_TAG,
    HOST_TAG,
    ORDER_TAG,
    SwarmSigner,
    SwarmTrust,
    addressed,
    host_doc,
    sign,
    signed_bytes,
)
from axor_core.kernel.swarm import (
    apply_command,
    cohort_compare,
    gate_tally,
    labels_match,
    lane_aggregate,
    probe_sample,
)
from axor_core.swarm.controller import SwarmController

from axor_wrap.swarm.launcher import Launcher
from axor_wrap.swarm.runtime import Refused
from axor_wrap.swarm.reads import ReadBook, write_snapshot
from axor_wrap.swarm.sessions import SessionBook
from axor_wrap.swarm.relay import Relay

LocalSend = Callable[[str, dict], None]     # (host, message): the client's own network


def _say(who: str, text: str) -> None:
    print(f"[axor swarm {who}] {text}", file=sys.stderr, flush=True)


def _agent(lane: str, slot: int, attempt: int) -> str:
    return f"{lane}/{slot}#{attempt}"


# ── ours: the controller ──────────────────────────────────────────────────────

EVENTS_MAX = 20_000      # gate events kept for breakers and cohorts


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
        # what the gate reported, for the lane breakers (M9) and cohorts (M12)
        self._events: list[dict] = []
        self._main: dict[str, dict] = {}                # gate -> its last signed main
        self._sources: dict = {}                        # the gate's P5 levels, last sent
        self._exfil: dict[str, dict] = {}               # host -> its signed P1–P4 levels
        self._peers: dict[str, dict] = {}               # gate -> hosts' heat at its edge
        self._tokens: dict[str, list] = {}   # agent -> [lane, template, tokens]
        self._lane_merges: dict[str, int] = {}
        self._lane_stats: dict[str, dict] = {}
        # spend (M9/M13): each host reads its agents' transcripts and reports
        # cumulative cents per agent; the controller keeps the deltas for the last hour
        self._usd: dict[str, int] = {}                  # agent -> cents so far
        self._usd_ledger: list[tuple[int, int]] = []    # (when, cents added)
        self._budget_out = False
        self.budget_hold = 30           # seconds a host keeps its agents paused, renewed
        self._levels: dict[str, str] = {}               # agent -> level last reported
        # M5: who a stop reached — an agent's host confirms it ended; an agent
        # whose host says nothing stays unknown (never assumed stopped)
        self._stopping: dict[str, str] = {}             # agent -> its host
        self._stopped: set[str] = set()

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
        elif kind == "spawn_refused":
            self._inbox.append({"kind": "spawn_refused",
                                **{k: msg.get(k) for k in ("agent", "lane", "host", "reason")}})
        elif kind == "heartbeats":
            host = str(msg.get("host", ""))
            self._host_seen[host] = now
            beating = msg.get("agents") or {}
            for agent in [a for a, h in self._stopping.items() if h == host]:
                # its host beats without it, or says it finished: it ended
                if agent not in beating or (beating[agent] or {}).get("finished"):
                    del self._stopping[agent]
                    self._stopped.add(agent)
            for agent, beat in (msg.get("agents") or {}).items():
                slot = agent.split("#", 1)[0]
                if agent in self._tokens and isinstance(beat.get("tokens"), int):
                    self._tokens[agent][2] = beat["tokens"]
                cents = beat.get("usd_cents")
                if isinstance(cents, int) and not isinstance(cents, bool) \
                        and cents > self._usd.get(agent, 0):
                    self._usd_ledger.append((now, cents - self._usd.get(agent, 0)))
                    self._usd[agent] = cents
                self._beats[slot] = {"agent": agent, **{k: beat[k] for k in
                                     ("turns", "tokens", "finished", "level") if k in beat}}
        elif kind == "gate_event":
            event = dict(msg.get("event") or {})
            if event.get("kind") in ("gate_result", "merged", "revert_proposal", "probe_result"):
                self._events.append({**event, "ts": now})
                self._events = self._events[-EVENTS_MAX:]
            if event.get("kind") == "merged" and self.ctl is not None:
                self._probe_after_merge(event)
            if event.get("kind") == "probe_result" and event.get("stale") \
                    and self.ctl is not None:
                # M6: a stale picture is not repaired, the slot gets a fresh agent
                held = next((sl for sl in self.ctl.slots if sl.key == event.get("slot")), None)
                if held is not None and held.live and held.agent == event.get("agent"):
                    self.ctl.recycle_slot(held.key, "stale picture on a probe")
            if event.get("kind") == "peer_reputation":
                self._peers[str(event.get("gate"))] = {
                    "hosts": dict(event.get("hosts") or {}),
                    "unverified": dict(event.get("unverified") or {}), "ts": now}
            elif event.get("kind") == "source_reputation":
                before = self._sources.get("levels") or {}
                self._sources = {**event, "ts": now}
                for rid, level in (event.get("levels") or {}).items():
                    if level == "FLAGGED" and before.get(rid) != "FLAGGED":
                        self._inbox.append({"kind": "source_flagged", "resource": rid,
                                            "facts": (event.get("facts") or {}).get(rid, [])})
            elif event.get("kind") == "main":
                self._main[str(event.get("gate"))] = {**event, "ts": now}
                if event.get("invariants_failed"):
                    self._inbox.append({**event, "kind": "main_broken"})
            elif event.get("kind") in ("merged", "probe_result"):
                pass                                   # counted, not an inbox entry
            elif event.get("backpressure"):
                pass                                   # an agent over its open-PR limit
            elif event.get("kind") != "gate_result" or event.get("verdict") != "pass":
                self._inbox.append(event)
        elif kind == "exfil" and self.ctl is not None:
            self._take_exfil(msg.get("signed") or {})
        elif kind == "review_needed" and self.ctl is not None:
            self._assign_reviewers(msg)
        elif kind == "refused":
            self._inbox.append({"kind": "signer_refused", **dict(msg.get("refusal") or {})})
        elif kind == "proposal" and self.ctl is not None:
            # an agent's "more hands": its spawn labels come from the host
            # that started it, not from what it says
            why = self.ctl.agent_spawn(msg.get("labels") or {}, int(msg.get("count", 1)),
                                       reason=str(msg.get("reason", "")))
            _say("controller", why)

    def _probe_after_merge(self, event: Mapping) -> None:
        """M10: after a merge, its author and reviewers, and every N lane
        merges k agents of the lane chosen by hash. The gate asks and grades;
        the controller only says whom."""
        ctl = self.ctl
        assert ctl is not None
        lane = str(event.get("lane") or "")
        self._lane_merges[lane] = merges = self._lane_merges.get(lane, 0) + 1
        live = {s.agent: s for s in ctl.slots if s.live and s.agent}
        lane_agents = sorted(a for a, s in live.items() if s.lane == lane)
        wanted = [str(event.get("agent")), *map(str, event.get("reviewers") or ()),
                  *probe_sample(ctl.spec, lane, merges, lane_agents)]
        targets, seen = [], set()
        for agent in wanted:
            s = live.get(agent)
            if s is None or agent in seen:
                continue
            seen.add(agent)
            labels = ctl.labels(s.lane, s.index)
            targets.append({"agent": agent, "host": s.host, "lane": s.lane, "slot": s.key,
                            "template": labels.get("template")})
        if targets and event.get("gate"):
            self.relay.send(f"gate.{event['gate']}", {"kind": "probe_targets", "targets": targets})

    def _assign_reviewers(self, msg: Mapping) -> None:
        """Reviewers by hash among live agents that may review this PR: not
        its author's slot, from another lane where the lane says so."""
        ctl = self.ctl
        assert ctl is not None
        author = dict(msg.get("author") or {})
        lane = ctl.spec.lane(str(author.get("lane")))
        pr = str(msg.get("pr"))
        eligible = [s for s in ctl.slots if s.live and s.key != author.get("slot")
                    and not (lane and lane.review == "other_lane" and s.lane == lane.name)]
        eligible.sort(key=lambda s: hashlib.sha256(f"{pr}|{s.agent}".encode()).hexdigest())
        needed = int(msg.get("needed") or 1)
        for s in eligible[:needed]:
            self.relay.send(f"host.{s.host}", {"kind": "review_request", "agent": s.agent,
                                                "pr": pr, "branch": msg.get("branch"),
                                                "head_sha": msg.get("head_sha"),
                                                "author": author})
        if len(eligible) < needed:
            self._inbox.append({"kind": "review_short", "pr": pr,
                                "reason": f"{needed} reviews needed, {len(eligible)} agents may review"})

    def _take_exfil(self, signed: Mapping) -> None:
        """A host's sentinel P1–P4 levels over its agents, signed with the key
        the spec pins for it. Newest version per host; joined across hosts."""
        doc = host_doc(self.trust, signed, self.ctl.spec)
        if doc is None or doc.get("type") != "exfil" or not isinstance(doc.get("version"), int):
            self._inbox.append({"kind": "exfil_refused",
                                "reason": "exfil report not signed by its host's pinned key"})
            return
        host = str(doc["host"])
        if doc["version"] <= int((self._exfil.get(host) or {}).get("version", 0)):
            return
        before = self.exfil()["levels"]
        self._exfil[host] = doc
        after = self.exfil()
        for rid, level in after["levels"].items():
            if level == "FLAGGED" and before.get(rid) != "FLAGGED":
                self._inbox.append({"kind": "exfil_flagged", "resource": rid,
                                    "facts": after["facts"].get(rid, []),
                                    "agents": after["agents"].get(rid, [])})

    def exfil(self) -> dict:
        rank = {"WATCH": 1, "FLAGGED": 2}
        levels: dict[str, str] = {}
        facts: dict[str, list] = {}
        agents: dict[str, list] = {}
        for host in sorted(self._exfil):
            doc = self._exfil[host]
            for rid, level in (doc.get("levels") or {}).items():
                if level not in rank:
                    continue
                if rank[level] > rank.get(levels.get(rid, ""), 0):
                    levels[rid] = level
                facts.setdefault(rid, []).extend(
                    f"{host}: {f}" for f in (doc.get("facts") or {}).get(rid, []))
                agents[rid] = sorted({*agents.get(rid, []),
                                      *map(str, (doc.get("agents") or {}).get(rid, []))})
        return {"levels": levels, "facts": facts, "agents": agents}

    def step(self, now: int, *, lane_stats: Mapping | None = None) -> list:
        for msg in self.relay.receive("controller"):
            self._take(msg, now)
        if self.ctl is None:
            return []
        for msg in self.relay.receive("commands"):
            signed = msg.get("signed") or {}
            doc = signed.get("doc") or {}
            if doc.get("command") == "attest_source" or (
                    doc.get("command") == "lift_breaker" and doc.get("breaker") in (
                        "merge_queue", "deck_divergence_pct")):
                continue                      # the gate runner's, not the controller's
            why = (self.ctl.lift_breaker(signed) if doc.get("command") == "lift_breaker"
                   else self.ctl.command(signed))
            if why:
                self._inbox.append({"kind": "command_refused", "reason": why})
            elif doc.get("command") == "stop":
                spec, sel = self.ctl.spec, dict(doc.get("selector") or {})
                self._stopping.update({sl.agent: str(sl.host) for sl in self.ctl.slots
                                       if sl.live and sl.agent
                                       and labels_match(sel, sl.labels(spec))})
        spec = self.ctl.spec
        down = [h for h in spec.hosts()
                if now - self._host_seen.get(h, self.started) > self.host_stale]
        beats, self._beats = self._beats, {}
        where = {(s.lane, s.index): s.host for s in self.ctl.slots}   # before this tick
        held = {(s.lane, s.index): s.agent for s in self.ctl.slots if s.agent}
        if lane_stats is None:
            lane_stats = gate_tally(self._events, now=now, started=self.started,
                                    lanes=[ln.name for ln in spec.lanes])
        self._lane_stats = dict(lane_stats)
        last_hour, total = self._spend(now)
        decisions = self.ctl.tick(now, beats, down_hosts=down, lane_stats=lane_stats,
                                  spent_last_hour=last_hour, spent_total=total)
        orders: list[dict] = []
        for d in decisions:
            if d.kind == "slot_spawn":
                old = held.get((d.lane, d.slot))
                if old and old != _agent(d.lane, d.slot, d.attempt):
                    # the attempt it replaces finished on its own (no fence or
                    # recycle carried it): the signer must stop counting it
                    self.relay.send("signer", {"kind": "ended", "agent": old})
                labels = self.ctl.labels(d.lane, d.slot)
                self._tokens[_agent(d.lane, d.slot, d.attempt)] = [d.lane,
                                                                    str(labels.get("template")), 0]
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

    def _spend(self, now: int) -> tuple[int, int]:
        """(cents in the last hour, cents in all) — and one inbox entry when
        the budget runs out: the reconcile loop then spawns nothing."""
        assert self.ctl is not None
        self._usd_ledger = [(t, c) for t, c in self._usd_ledger if t > now - 3600]
        last_hour = sum(c for _, c in self._usd_ledger)
        total = sum(self._usd.values())
        spec, ov = self.ctl.spec, self.ctl.overrides
        per_hour = ov.usd_per_hour if ov.usd_per_hour is not None else spec.usd_per_hour
        out = total >= spec.usd_total or last_hour >= per_hour
        if out and not self._budget_out:
            self._inbox.append({"kind": "budget", "spent_total": total,
                                "usd_total": spec.usd_total, "spent_last_hour": last_hour,
                                "usd_per_hour": per_hour,
                                "action": "no new spawns, and every agent paused until spend "
                                          "falls under the limits"})
        if out:
            # every host pauses its agents a while; renewed each tick, so it
            # lapses by itself once spend falls (or a host misses one)
            for host in spec.hosts():
                try:
                    self.relay.send(f"host.{host}", {"kind": "budget_hold",
                                                     "seconds": self.budget_hold})
                except Exception:  # noqa: BLE001 - the next tick sends it again
                    pass
        self._budget_out = out
        return last_hour, total

    def _report(self, beats: Mapping[str, Mapping]) -> None:
        ctl = self.ctl
        assert ctl is not None
        rows = [{"lane": k.split("/")[0], **v} for k, v in beats.items()]
        lanes, exceptions = lane_aggregate(rows)
        # an exception is news once: when an agent's level changes, not every tick
        news = []
        for e in exceptions:
            agent, level = str(e.get("agent", "")), str(e.get("level", ""))
            if self._levels.get(agent) != level:
                news.append({"kind": "level", **e})
        now_off = {str(e.get("agent", "")) for e in exceptions}
        for row in rows:                       # beating again as NORMAL: say so once
            agent = str(row.get("agent", ""))
            if agent in self._levels and agent not in now_off and not row.get("finished"):
                news.append({"kind": "level", "lane": row.get("lane"), "agent": agent,
                             "finished": False, "level": "NORMAL"})
        self._levels = {str(e.get("agent", "")): str(e.get("level", "")) for e in exceptions}
        exceptions = news
        for s in ctl.slots:
            lanes.setdefault(s.lane, {"agents": 0, "tokens": 0, "levels": {}})
        for lane in lanes:
            lanes[lane]["slots"] = sum(1 for s in ctl.slots if s.lane == lane and s.live)
            lanes[lane]["replicas"] = next((ln.replicas for ln in ctl.spec.lanes
                                            if ln.name == lane), 0)
            lanes[lane]["tripped"] = sorted(b for ln, b in ctl.tripped if ln == lane)
            probe = {"lane": lane, "slot": "", "host": "", "template": "", "cohort": ""}
            lanes[lane]["quarantined"] = ctl.overrides.flagged("quarantine", probe)
            lanes[lane]["paused"] = ctl.overrides.flagged("pause", probe)
            # M10: probe cost, apart from the lane's work
            asked = [e for e in self._events
                     if e.get("kind") == "probe_result" and e.get("lane") == lane]
            lanes[lane]["probes"] = {
                "asked": len(asked), "unanswered": sum(1 for e in asked if e.get("unanswered")),
                "questions": sum(int(e.get("asked") or 0) for e in asked)}
            stale = (self._lane_stats.get(lane) or {}).get("stale_picture_pct")
            if stale is not None:
                lanes[lane]["stale_picture_pct"] = stale
        inbox = self._inbox[self._reported_inbox:] + ctl.inbox[self._reported_trips:]
        self._reported_inbox, self._reported_trips = len(self._inbox), len(ctl.inbox)
        try:
            spent: dict[str, dict[str, int]] = {}
            for lane, template, tokens in self._tokens.values():
                per = spent.setdefault(lane, {})
                per[template] = per.get(template, 0) + tokens
            self.relay.report({"lanes": lanes, "exceptions": exceptions, "inbox": inbox,
                               "cohorts": cohort_compare(self._events, spent),
                               "main": self._main,
                               "sources": {k: self._sources.get(k) for k in
                                           ("levels", "facts", "traced", "ts")}
                               if self._sources else {},
                               "exfil": self.exfil() if self._exfil else {},
                               "peers": self._peers,
                               "spec_version": ctl.spec.version,
                               "commands": {"stop": {
                                   "confirmed": sorted(self._stopped),
                                   "unknown": sorted(self._stopping)}},
                               "spend": {"usd_cents_total": sum(self._usd.values()),
                                         "usd_cents_last_hour": sum(
                                             c for _, c in self._usd_ledger),
                                         "budget_out": self._budget_out},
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

    def _command(self, signed: Mapping) -> None:
        """The operator's narrowing commands bind the signer too: a halted
        queue, lowered replicas or a lowered spend rate refuse orders here,
        whatever the controller or the gate did with them."""
        cmd = self.signer.trust.command(signed)
        if cmd is None:
            return
        name, sig = cmd.get("command"), self.signer
        if name == "lift_breaker" and cmd.get("breaker") == "merge_queue":
            sig.overrides = replace(sig.overrides, merge_queue_halted=False)
        elif name in ("halt_merge_queue", "scale_down", "throttle"):
            sig.overrides, why = apply_command(sig.spec, sig.overrides, cmd)
            if why:
                _say("signer", why)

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
            for cmd in self.relay.receive("commands"):   # before the orders they may refuse
                self._command(cmd.get("signed") or {})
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

_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SHA_HEX = re.compile(r"^[0-9a-f]{7,64}$")


def _progress(work: Path) -> tuple[int, int]:
    """(newest mtime, total size) of the files an agent writes as it works."""
    newest = total = 0
    for path in (*work.glob("*"), *work.glob("outbox/*")):
        try:
            st = path.stat()
        except OSError:
            continue
        if path.is_file():
            newest, total = max(newest, st.st_mtime_ns), total + st.st_size
    return newest, total


class HostService:
    def __init__(self, relay: Relay, name: str, federation: Verifier, trust: SwarmTrust,
                 launcher: Launcher, *, key: Signer | None = None, pubkey: str = "",
                 gates: tuple[str, ...] = (), gate_key: str = "",
                 reads: ReadBook | None = None, sessions: SessionBook | None = None,
                 exfil_every: int = 10, idle_limit: int = 900,
                 spend: Callable[[str], int | None] | None = None,
                 tokens: Callable[[str], int | None] | None = None) -> None:
        self.relay, self.name, self.federation = relay, name, federation
        # an agent alive but writing nothing for this long is hung: stopped (0: off)
        self.idle_limit = idle_limit
        # cents each agent spent, read from its transcript (axor_wrap.swarm.spend)
        self.spend = spend
        self.tokens = tokens                 # and the tokens its calls used
        # while the swarm's budget is out its agents are paused (kept, not
        # stopped): the controller renews the hold each tick, so it lapses
        self.hold_until = 0
        self.trust, self.launcher = trust, launcher
        # this host's key (pinned in the spec's host_keys): it signs what its
        # agents announce — a PR, a review — with the labels it spawned them with
        self.key, self.pubkey, self.gates = key, pubkey, tuple(gates)
        self.gate_key = gate_key                      # verifies the gate's probes
        self.reads = reads                            # what each agent read (hashed out)
        self.agents: dict[str, dict[str, Any]] = {}  # agent -> {labels, lease_until, ...}
        self.refused: list[str] = []
        self.local: list[dict] = []                  # what the signer sent directly
        self.reputation: dict = {}                   # the newest P5 levels the gate signed
        # sentinel P1–P4 over its agents' sessions: only the non-clean levels go up
        self.sessions, self.exfil_every, self._steps = sessions, exfil_every, 0

    def _verified(self, signed: Mapping) -> dict | None:
        doc, sig = signed.get("doc"), signed.get("sig")
        if not isinstance(doc, Mapping) or not isinstance(sig, str):
            return None
        try:
            ok = self.federation.verify(signed_bytes(ORDER_TAG, doc), bytes.fromhex(sig))
        except Exception:  # noqa: BLE001 - a malformed signature verifies nothing
            ok = False
        return dict(doc) if ok else None

    def _announce(self, agent: str, doc: dict) -> None:
        if self.key is None:
            return
        held = self.agents[agent]
        full = {**doc, "host": self.name, "agent": agent, "labels": held["labels"]}
        signed = sign(self.key, HOST_TAG, full, self.pubkey)
        for gate in self.gates:
            self.relay.send(f"gate.{gate}", {"kind": doc["type"], "signed": signed})

    def _outbox(self, agent: str) -> None:
        """What the agent asks its host to announce: ``outbox/pr-*.json``
        ``{pr, branch, head_sha}`` and ``outbox/review-*.json`` ``{pr,
        head_sha, verdict}``. The agent chooses the content; the host adds
        who it is."""
        if self.key is None:
            return                               # nothing to sign announcements with
        work = self.launcher.workdir(agent)
        box = work / "outbox" if work is not None else None
        if box is None or not box.is_dir():
            return
        sent = box / "sent"
        for path in sorted(box.glob("*.json")):
            try:
                body = json.loads(path.read_text()[:20_000])
            except (OSError, ValueError):
                body = None
            sent.mkdir(exist_ok=True)
            path.replace(sent / path.name)
            if not isinstance(body, dict):
                continue
            if path.name.startswith("probe-"):
                self._probe_answer(agent, body)
                continue
            pr, head = str(body.get("pr", "")), str(body.get("head_sha", ""))
            if not _NAME.match(pr) or not _SHA_HEX.match(head):
                continue
            if path.name.startswith("pr-") and _NAME.match(str(body.get("branch", "")).replace("/", "_")):
                if self.agents[agent].get("quarantined"):
                    continue                     # no new PRs from a quarantined agent
                doc = {"type": "pr", "pr": pr, "branch": str(body["branch"]), "head_sha": head}
                flagged = self._flagged_reads(agent)
                if flagged:
                    doc["flagged_reads"] = flagged
                self._announce(agent, doc)
            elif path.name.startswith("review-") and body.get("verdict") in ("approve",
                                                                             "request_changes"):
                self._announce(agent, {"type": "review", "pr": pr, "head_sha": head,
                                       "verdict": body["verdict"]})

    def _flagged_reads(self, agent: str) -> list[str]:
        """What this agent read that the gate's P5 levels call FLAGGED — the
        gate then wants a review of its PR, whatever the spec says."""
        levels = self.reputation.get("levels") or {}
        out = set() if self.reads is None else {
            r for r in self.reads.resources(agent) if levels.get(r) == "FLAGGED"}
        if self.sessions is not None:
            out.update(self.sessions.flagged_for(agent))     # P1–P4 on this host
        return sorted(out)[:20]

    def _reputation(self, msg: Mapping) -> None:
        doc = self._gate_doc(msg, "reputation")
        if doc is None or not isinstance(doc.get("version"), int) \
                or doc["version"] <= int(self.reputation.get("version", 0)):
            return
        self.reputation = doc

    def _share_reputation(self, agent: str, held: dict) -> None:
        """The levels, as a sentinel snapshot in the agent's own directory
        (``AXOR_SWARM_REPUTATION``): its hook warns beside what it reads."""
        version = int(self.reputation.get("version", 0))
        if not version or held.get("reputation", 0) >= version:
            return
        work = self.launcher.workdir(agent)
        if work is None:
            return
        try:
            write_snapshot(work / "reputation", self.reputation)
        except Exception:  # noqa: BLE001 - the next step tries again; never in the way
            return
        held["reputation"] = version

    def _probe_answer(self, agent: str, body: Mapping) -> None:
        pid, answers = str(body.get("probe", "")), body.get("answers")
        if not _NAME.match(pid) or not isinstance(answers, Mapping):
            return
        clean = {str(k)[:20]: str(v)[:300] for k, v in list(answers.items())[:20]}
        doc: dict = {"type": "probe_answer", "probe": pid, "answers": clean}
        if self.reads is not None:
            doc["reads"] = self.reads.hashes(agent)
        self._announce(agent, doc)

    def _gate_doc(self, msg: Mapping, kind: str) -> dict | None:
        """A document the gate signed (its key pinned in the spec), or None."""
        signed = msg.get("signed") or {}
        doc, sig = signed.get("doc"), signed.get("sig")
        if not (self.gate_key and isinstance(doc, Mapping) and isinstance(sig, str)
                and str(signed.get("pubkey", "")).lower() == self.gate_key.lower()):
            return None
        try:
            ok = self.trust.verifier_for(self.gate_key).verify(
                signed_bytes(GATE_TAG, doc), bytes.fromhex(sig))
        except Exception:  # noqa: BLE001 - a malformed signature verifies nothing
            ok = False
        return dict(doc) if ok and doc.get("type") == kind else None

    def _reveal(self, msg: Mapping) -> None:
        """The gate suspects resources by hash: name them — only on its signed
        request, only for one of this host's agents, only what it already saw."""
        doc = self._gate_doc(msg, "reveal")
        agent = str((doc or {}).get("agent"))
        if doc is None or self.reads is None or agent not in self.agents \
                or doc.get("host") != self.name:
            return
        hashes = [str(h) for h in (doc.get("hashes") or ())][:20]
        self._announce(agent, {"type": "reveal", "trace": str(doc.get("trace", ""))[:64],
                               "resources": self.reads.reveal(hashes)})

    def _probe(self, msg: Mapping) -> None:
        """A probe the gate signed (its key pinned in the spec): the questions
        go to the agent's inbox; its answers come back through the outbox."""
        doc = self._gate_doc(msg, "probe")
        if doc is None:
            return
        agent, pid = str(doc.get("agent")), str(doc.get("probe", ""))
        held = self.agents.get(agent)
        work = self.launcher.workdir(agent) if held and not held.get("ended") else None
        if work is None or not _NAME.match(pid):
            return
        inbox = work / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"probe-{pid}.json").write_text(json.dumps({
            "probe": pid, "main_sha": doc.get("main_sha"), "questions": doc.get("questions"),
            "answer_to": f"outbox/probe-{pid}.json",
            "format": {"probe": pid, "answers": {"q1": "..."}}}))

    def _review_request(self, msg: Mapping) -> None:
        agent = str(msg.get("agent"))
        held = self.agents.get(agent)
        work = self.launcher.workdir(agent) if held and not held.get("ended") else None
        pr = str(msg.get("pr", ""))
        if work is None or not _NAME.match(pr):
            return
        inbox = work / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"review-{pr}.json").write_text(json.dumps({
            "pr": pr, "branch": msg.get("branch"), "head_sha": msg.get("head_sha"),
            "author_lane": (msg.get("author") or {}).get("lane")}))

    def _take(self, msg: Mapping, now: int) -> None:
        kind = msg.get("kind")
        if kind == "review_request":
            self._review_request(msg)
            return
        if kind == "probe":
            self._probe(msg)
            return
        if kind == "reveal_request":
            self._reveal(msg)
            return
        if kind == "reputation":
            self._reputation(msg)
            return
        if kind == "budget_hold":
            # narrowing, like stop_agent: anyone may ask that nothing be spent
            seconds = min(max(int(msg.get("seconds") or 0), 0), 600)
            self.hold_until = max(self.hold_until, now + seconds)
            return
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
            try:
                self.launcher.start(agent, labels, str(order.get("template_version")))
            except Refused as exc:
                # nothing runs; the slot stays held (no respawn churn) and says
                # why, until the operator fixes the host and recycles the lane
                self.agents[agent] = {"labels": labels, "lease_until": until, "paused": False,
                                      "refused": str(exc)}
                _say(f"host {self.name}", f"{agent} not started: {exc}")
                try:
                    self.relay.send("controller", {"kind": "spawn_refused", "agent": agent,
                                                   "lane": labels.get("lane"), "host": self.name,
                                                   "reason": str(exc)[:500]})
                except Exception:  # noqa: BLE001 - its REFUSED level says it too
                    pass
                return
            self.agents[agent] = {"labels": labels, "lease_until": until, "paused": False}
        elif order["order"] == "lease" and agent in self.agents:
            # issued + ttl: a replayed old lease extends nothing
            held = self.agents[agent]
            held["lease_until"] = max(held["lease_until"], until)

    def _idle(self, held: dict, work: Path, now: int) -> bool:
        """Whether the agent wrote nothing in its work dir (its hook's reads and
        sessions, its log, its outbox) for longer than ``idle_limit``. A live
        process says nothing about progress; a paused one is not idle."""
        if not self.idle_limit:
            return False
        mark = _progress(work)
        if held["paused"] or held.get("held") or mark != held.get("progress"):
            held["progress"], held["progress_at"] = mark, now
            return False
        return now - held.get("progress_at", now) > self.idle_limit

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
            elif name == "resume" and cmd.get("lift") == "quarantine":
                # lifts the quarantine only, as the kernel's apply_command: a
                # pause stays until a plain resume
                held["quarantined"] = False
            elif name == "resume" and held["paused"]:
                if not held.get("held"):          # the budget's hold outlasts it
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
        self._hold(now)
        beats = {}
        for agent, held in self.agents.items():
            if held.get("ended"):
                continue
            if now > held["lease_until"]:
                # no lease, no effects: the agent stops here; its slot moves on
                self._end(agent, "lease_expired")
                continue
            if held.get("refused"):
                beats[agent] = {"finished": False, "level": "REFUSED"}
                continue
            work = self.launcher.workdir(agent)
            if work is not None and self.reads is not None:
                self.reads.scan(agent, work / "reads.jsonl", work)
            if work is not None and self.sessions is not None:
                self.sessions.scan(agent, work / "sessions.jsonl", work)
            self._share_reputation(agent, held)
            self._outbox(agent)
            if work is not None and self._idle(held, work, now):
                self._end(agent, "idle")
            elif not self.launcher.alive(agent):
                held["ended"] = "exited"
            beats[agent] = {"finished": bool(held.get("ended")),
                            "level": "PAUSED" if held["paused"] or held.get("held")
                            else "NORMAL"}
            cents = self.spend(agent) if self.spend is not None else None
            if cents is not None:
                beats[agent]["usd_cents"] = cents
            used = self.tokens(agent) if self.tokens is not None else None
            if used is not None:
                beats[agent]["tokens"] = used
        self._steps += 1
        if self.sessions is not None and self._steps % self.exfil_every == 0:
            self._exfil()
        try:
            self.relay.send("controller", {"kind": "heartbeats", "host": self.name,
                                           "agents": beats})
        except Exception:  # noqa: BLE001 - the next beat carries the same
            pass

    def _hold(self, now: int) -> None:
        """Pause every agent while the budget is out; resume the ones it
        paused once the hold lapses (an operator's own pause stays)."""
        out = now < self.hold_until
        for agent, held in self.agents.items():
            if held.get("ended") or held.get("refused"):
                continue
            if out and not held.get("held"):
                if not held["paused"]:
                    self.launcher.pause(agent)
                held["held"] = True
            elif not out and held.get("held"):
                held["held"] = False
                if not held["paused"]:
                    self.launcher.resume(agent)

    def _exfil(self) -> None:
        """Fold its agents' sessions; when the non-clean picture changed, sign
        it and send it to the controller — nothing else leaves the host."""
        if not self.sessions.fold() or self.key is None:
            return
        doc = {"type": "exfil", "host": self.name, **self.sessions.report()}
        try:
            self.relay.send("controller", {"kind": "exfil",
                                           "signed": sign(self.key, HOST_TAG, doc, self.pubkey)})
        except Exception:  # noqa: BLE001 - the next change is sent whole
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
