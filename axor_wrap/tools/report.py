"""What this computer says of the person's tools: ``tools list`` and the
heartbeat's ``tools`` (outside-tools §7, §10, §12.1), and the daemon's check
again when a tool's version changed (at most once a day).

A tool's CLI is asked its version at most every :data:`DETECT_S`: a
heartbeat goes every 20 seconds, and Orca's CLI is not a quick one.
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from axor_wrap.tools import adapter as adapters
from axor_wrap.tools import detect, guard, state

DETECT_S = 600.0
RECHECK_S = 24 * 3600.0
MAX_TOOLS = 20
NOTE_MAX = 300

_cache: dict[str, Any] = {"at": 0.0, "found": [], "path": None}
_lock = threading.Lock()


def found_tools(*, now: float | None = None, env: Mapping[str, str] | None = None) -> list[detect.Found]:
    """The tools here, asked again after :data:`DETECT_S` or when PATH changed."""
    now = time.time() if now is None else now
    path = (env or os.environ).get("PATH")
    with _lock:
        if now - _cache["at"] < DETECT_S and _cache["path"] == path:
            return list(_cache["found"])
    found = detect.all_found(env)
    with _lock:
        _cache.update(at=now, found=found, path=path)
    return list(found)


def forget() -> None:
    """The next look asks the tools again (after a connect, a check)."""
    with _lock:
        _cache["at"] = 0.0


def entry(found: detect.Found, *, runtimes: list[str] | None = None) -> dict[str, Any]:
    """One tool as the heartbeat says it."""
    if found.name in ENGINES:
        return engine_entry(found)
    kept = state.tool(found.name)
    one = adapters.adapter(found.name)
    if one is not None:
        level, note = one.level(found, runtimes)
        connected = one.connected()
    else:                                       # a tool this axor-wrap has no adapter for
        level, note, connected = "none", f"this axor-wrap cannot check {detect.WORDS[found.name]}", []
    note = "; ".join(x for x in (found.note, note) if x)
    checks = [c.get("ts") for c in (kept.get("checks") or {}).values() if isinstance(c, dict)]
    checked = max((t for t in checks if isinstance(t, int | float)), default=None)
    return {"name": found.name, "version": found.version, "tested": found.tested, "level": level,
            "checked_ts": checked, "connected": connected,
            **({"note": note[:NOTE_MAX]} if note else {})}


# the most each engine can hold, as its check measures it (axor_wrap.tools.engine)
ENGINES = {"gnomish": "per_call_in_box", "legion": "result"}


def engine_entry(found: detect.Found) -> dict[str, Any]:
    """Gnomish or Legion: the level engine.measured() gives, from the check
    `tools check gnomish|legion` kept in engines.json. Not checked at this
    version is none, as for Orca and bb."""
    from axor_wrap.tools import engine

    last = engine.checked(found.name)
    at = engine.checked(found.name, found.version) if found.version else None
    if at is None:
        level = "none"
        why = "not checked yet" if last is None else \
            f"checked at {last.get('version') or '?'}, not at {found.version or 'this version'}"
    else:
        level = engine.measured(found.name, ENGINES[found.name], found.version)
        why = "" if at.get("ok") else str(at.get("why") or "its last check failed")
    untested = "" if found.tested or at is not None else \
        f"{found.version or 'this version'} is not a version axor was tested with: it runs once a check passes on it"
    note = "; ".join(x for x in (found.note, untested, why) if x)
    ts = (last or {}).get("ts")
    # connected as an engine by `tools connect` (or the console); before that, a passed check said it
    marked = state.tool(found.name).get("engine")
    connected = bool(marked) if isinstance(marked, bool) else bool(at is not None and at.get("ok"))
    return {"name": found.name, "version": found.version, "tested": found.tested, "level": level,
            "checked_ts": ts if isinstance(ts, int | float) else None,
            "connected": ["engine"] if connected else [],
            **({"note": note[:NOTE_MAX]} if note else {})}


def tools(*, now: float | None = None) -> list[dict[str, Any]]:
    """The heartbeat's ``tools``; never raises (a heartbeat says what it can)."""
    try:
        found = found_tools(now=now)
        runtimes = guard.runtimes_here()
        out = []
        for one in found[:MAX_TOOLS]:
            try:
                out.append(entry(one, runtimes=runtimes))
            except Exception as exc:  # noqa: BLE001 - one tool's trouble is said, not fatal
                out.append({"name": one.name, "version": one.version, "tested": one.tested,
                            "level": "none", "checked_ts": None, "connected": [],
                            "note": f"not measured: {type(exc).__name__}: {exc}"[:NOTE_MAX]})
        return out
    except Exception:  # noqa: BLE001
        return []


# ── the daemon's check again ─────────────────────────────────────────────────
def due(now: float | None = None) -> list[tuple[str, str]]:
    """(tool, version) to check again: a connected tool whose version is not
    the one its last checks were at, not checked again by the daemon in the
    last day."""
    now = time.time() if now is None else now
    out = []
    for found in found_tools(now=now):
        if adapters.adapter(found.name) is None or not found.version:
            continue
        kept = state.tool(found.name)
        checks = [c for c in (kept.get("checks") or {}).values() if isinstance(c, dict)]
        if not checks or not (kept.get("entry") or kept.get("guard") or kept.get("acp")):
            continue                     # never checked, or never connected: the person's to start
        if all(c.get("version") == found.version for c in checks):
            continue
        if now - float(kept.get("auto_ts") or 0) < RECHECK_S:
            continue
        out.append((found.name, found.version))
    return out


def recheck(*, now: float | None = None,
            run: Callable[[str], dict] | None = None, say: Callable[[str], None] = print) -> list[str]:
    """Checks every tool :func:`due` names; the ones checked."""
    done = []
    for tool, version in due(now):
        state.change(tool, lambda e: e.update(auto_ts=time.time() if now is None else now))
        say(f"tools: {tool} is at {version} now — checking it again")
        try:
            outcomes = (run or (lambda t: adapters.check_tool(t, None, say=say)))(tool)
        except Exception as exc:  # noqa: BLE001 - the daemon keeps going
            say(f"tools: the check of {tool} did not run: {exc}")
            continue
        for runtime, outcome in (outcomes or {}).items():
            say(f"tools: {tool} · {runtime}: level {outcome.level}" + (f" ({outcome.why})" if outcome.why else ""))
        done.append(tool)
        forget()
    return done


def run(stop: threading.Event, *, every: float = 3600.0) -> None:
    """The daemon's thread: looks once an hour whether a check is due."""
    while not stop.wait(every):
        try:
            recheck()
        except Exception as exc:  # noqa: BLE001
            print(f"tools: {exc}", flush=True)
