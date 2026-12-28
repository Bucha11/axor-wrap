"""The level of axor's guard where a tool's agents run (outside-tools §7).

A level is measured, never assumed: a tool that runs agents through the
person's own CLIs (Orca, bb) is ``per_call`` only when ``axor-wrap tools
check`` passed on it, on this computer, at the version it is now, and the
guard it checked is still in place. Anything else is ``none``: a version the
adapter was not tested with is not trusted before a check passed on it, and
a check that failed holds the level down until one passes again.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# the strongest first, as the plane orders them (routers/machines_api LEVELS)
LEVELS = ("per_call", "per_call_in_box", "contained", "result", "none")
RUNTIMES = ("claude-code", "codex")


def rank(level: str) -> int:
    """How much holds: none 0 … per_call 4; an unknown level holds nothing."""
    return len(LEVELS) - 1 - LEVELS.index(level) if level in LEVELS else 0


def lowest(levels: Iterable[str]) -> str:
    found = list(levels)
    return min(found, key=rank) if found else "none"


def at_least(level: str, wanted: str) -> bool:
    return rank(level) >= rank(wanted)


def of_runtime(check: Mapping[str, Any] | None, version: str) -> tuple[str, str]:
    """One runtime's level from its last check: what it measured, if it was
    at this version; else none, and why in words."""
    if not check:
        return "none", "not checked yet"
    if check.get("version") != version:
        was = check.get("version") or "another version"
        return "none", f"checked at {was}, not at {version or 'this version'}"
    if not check.get("ok"):
        return "none", str(check.get("why") or "the last check failed")
    level = str(check.get("level") or "none")
    return (level if level in LEVELS else "none"), ""


def computed(*, version: str, guard: Mapping[str, str], checks: Mapping[str, Any],
             runtimes: Iterable[str]) -> tuple[str, str]:
    """The tool's level and a short note: the lowest of the runtimes it can
    run here (``runtimes``: the agent CLIs found), each its last check's at
    this version, with its guard in place. ``guard``: runtime → "" when in
    place, else what is missing."""
    present = [r for r in runtimes if r in RUNTIMES]
    if not present:
        return "none", "neither claude nor codex is on this computer"
    found, notes = [], []
    for runtime in present:
        missing = guard.get(runtime, "")
        if missing:
            found.append("none")
            notes.append(f"{runtime}: {missing}")
            continue
        level, why = of_runtime(checks.get(runtime), version)
        found.append(level)
        if why:
            notes.append(f"{runtime}: {why}")
    return lowest(found), "; ".join(notes)
