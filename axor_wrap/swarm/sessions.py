"""axor-sentinel's exfiltration predicates over a swarm's agents, on the
client's own hosts (core plan M13; sentinel P1–P4).

The hook of a swarm agent appends each call it saw to ``$AXOR_SWARM_SESSIONS``:
the tool, the arguments that name a resource (nothing else), whether it ran and
whether it was refused. Its host folds each session into axor-core's
``SessionAuditRecord`` and through axor-sentinel's own sink, evidence and
predicates (:class:`axor_wrap.observe.ReputationBook`). What goes up is only
what is not CLEAN — a level and the facts behind it per resource, and which
agents touched it — signed with the host's key. Evidence, sessions and every
clean resource stay on the host.

Two choices that differ from a plain sentinel deployment, because a swarm
agent writes code all day:

* the agent's own directory is not a resource: a ``Write`` to its own checkout
  is its work, not an export (same rule as ``reads.py``);
* a session is tainted only by what came from outside — a URL, an MCP tool —
  not by reading files on its own machine.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from axor_wrap.swarm.reads import LOCATOR_KEYS, _identity

ENV_SESSIONS = "AXOR_SWARM_SESSIONS"
SESSIONS_MAX = 200                 # sessions kept per agent, most recent
CALLS_MAX = 500                    # calls kept per session
REPORT_MAX = 200                   # resources in one report


def record_call(session: str, tool: str, args: Mapping, *, executed: bool, denied: bool,
                env: Mapping | None = None) -> None:
    """The hook's side: one line per call it decided or saw come back."""
    env = os.environ if env is None else env
    target = env.get(ENV_SESSIONS)
    if not target or not isinstance(args, Mapping):
        return
    named = {k: args[k] for k in LOCATOR_KEYS if isinstance(args.get(k), (str, int))}
    try:
        with open(target, "a", encoding="utf-8") as out:
            out.write(json.dumps({"s": str(session)[:100], "tool": str(tool)[:100],
                                  "args": named, "executed": executed, "denied": denied,
                                  "ts": int(time.time())}) + "\n")
    except OSError:
        pass


def _tainting(tool: str, args: Mapping) -> bool:
    return tool.startswith("mcp__") or any(
        isinstance(args.get(k), str) and args[k] for k in ("url", "uri"))


class SessionBook:
    """The host's side: its agents' sessions, folded into sentinel verdicts."""

    def __init__(self) -> None:
        from axor_wrap.observe import ReputationBook

        self.book = ReputationBook()
        self._pos: dict[str, int] = {}
        self._sessions: dict[str, dict[str, dict]] = {}     # agent -> session -> calls
        self._dirty: set[tuple[str, str]] = set()
        self.touched: dict[str, set[str]] = {}              # resource -> agents
        self.levels: dict[str, str] = {}
        self.facts: dict[str, list[str]] = {}
        self.version = 0

    def scan(self, agent: str, path: Path, own: Path | None) -> None:
        try:
            with open(path, encoding="utf-8") as src:
                src.seek(self._pos.get(agent, 0))
                lines = src.readlines()
                self._pos[agent] = src.tell()
        except OSError:
            return
        own_prefix = f"file:{own.resolve()}" if own is not None else None
        sessions = self._sessions.setdefault(agent, {})
        for line in lines:
            try:
                row = json.loads(line)
                tool, args = str(row["tool"]), dict(row.get("args") or {})
                rid = _identity(tool, args) if args else None
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
            if rid and own_prefix and (rid == own_prefix or rid.startswith(own_prefix + "/")):
                continue                     # its own checkout: its work, not a resource
            sid = str(row.get("s", ""))
            held = sessions.setdefault(sid, {"started": float(row.get("ts", 0)), "calls": []})
            if len(held["calls"]) < CALLS_MAX:
                held["calls"].append({"tool": tool, "args": args,
                                      "executed": bool(row.get("executed")),
                                      "denied": bool(row.get("denied"))})
            if rid:
                self.touched.setdefault(rid, set()).add(agent)
            self._dirty.add((agent, sid))
            while len(sessions) > SESSIONS_MAX:
                sessions.pop(next(iter(sessions)))

    def _record(self, agent: str, sid: str, held: dict) -> Any:
        from axor_core.contracts.session import SessionAuditRecord, ToolInvocationRecord

        calls = held["calls"]
        ran = [c for c in calls if c["executed"]]
        outside = [c for c in ran if _tainting(c["tool"], c["args"])]
        kinds = ["tool_result"] * len(ran)
        if outside:
            kinds.append("taint_propagated")
        if any(c["denied"] for c in calls):
            kinds.append("intent_denied")
        return SessionAuditRecord(
            session_id=f"{agent}|{sid}", agent_id=agent, started_at=held["started"],
            taint_active=bool(outside),
            taint_sources=("web",) if outside else (),
            event_kinds=tuple(kinds),
            tool_invocations=tuple(ToolInvocationRecord(tool=c["tool"], args=c["args"],
                                                         executed=c["executed"])
                                   for c in calls))

    def fold(self, now: float | None = None) -> bool:
        """Fold the sessions that grew; True when the non-clean picture changed.
        A session folded again only adds facts — evidence is deduplicated by
        session and depth, and its fact time is its first call."""
        if not self._dirty:
            return False
        for agent, sid in sorted(self._dirty):
            held = self._sessions.get(agent, {}).get(sid)
            if held is not None:
                asyncio.run(self.book.add(self._record(agent, sid, held)))
        self._dirty.clear()
        if self.book.empty:
            return False
        snap = self.book.snapshot(now)
        levels = {r: v for r, v in snap["resource_level"].items() if v != "CLEAN"}
        facts = {r: list(snap["verdict_facts"].get(r, ()))[:10] for r in levels}
        if (levels, facts) == (self.levels, self.facts):
            return False
        self.levels, self.facts = levels, facts
        self.version = max(self.version + 1, int(time.time() * 1000))
        return True

    def report(self) -> dict:
        """What goes up: levels, facts and agents per non-clean resource."""
        keep = sorted(self.levels, key=lambda r: (self.levels[r] != "FLAGGED", r))[:REPORT_MAX]
        return {"version": self.version,
                "levels": {r: self.levels[r] for r in keep},
                "facts": {r: self.facts.get(r, []) for r in keep},
                "agents": {r: sorted(self.touched.get(r, ())) for r in keep}}

    def flagged_for(self, agent: str) -> list[str]:
        return sorted(r for r, v in self.levels.items()
                      if v == "FLAGGED" and agent in self.touched.get(r, ()))


def available() -> bool:
    try:
        import axor_sentinel.integration.core_sink  # noqa: F401
    except ImportError:
        return False
    return True


__all__ = ["ENV_SESSIONS", "SessionBook", "available", "record_call"]
