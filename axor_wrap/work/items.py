"""The items of work a tool on this computer handed to axor: one file each,
``~/.axor/work/<id>.json``, readable by the person only. The agents'
sandboxes cannot read it: it is under ``~/.axor``.

An item is written before each effect (``submit`` keeps it before the factory
hears of it) and after each change (the factory's pass writes what became of
it, agents/factory ``WorkSource.sync``). A restart of the daemon goes on from
these files and the factory's own state.

States are the factory's (factory-v0.2 §2) with ``waiting`` (for a go, or for
a free place) before them, ``done`` in place of ``pr`` for a branch, and
``cancelled``. An item that waited seven days for a go is removed, and the
caller's next ``status`` is told so (``gone``); of finished items the last 500
are kept.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private

STATES = ("waiting", "deciding", "plan", "working", "asks", "stuck", "pr", "done", "cancelled")
ENDED = ("done", "cancelled")
WAIT_S = 7 * 86_400                  # a go not given in a week: removed
KEEP = 500                           # finished ones
_ID = re.compile(r"w-[0-9a-f]{6,16}")
# who may say what: the person, or whoever called (an agent, a tool)
PERSON, CALLER = "person", "caller"

changed = threading.Condition(threading.RLock())     # every write wakes those who wait for one


def folder() -> Path:
    return Path.home() / ".axor" / "work"


def valid(item_id: str) -> bool:
    return bool(_ID.fullmatch(str(item_id or "")))


def _path(item_id: str) -> Path:
    if not valid(item_id):
        raise ValueError(f"no item is called {str(item_id)[:40]!r}")
    return folder() / f"{item_id}.json"


def new_id() -> str:
    with changed:
        while True:
            got = f"w-{secrets.token_hex(3)}"
            if not _path(got).exists():
                return got


def load(item_id: str) -> dict | None:
    """The item; one removed is ``{"id", "gone": why}``; None: there never was one here."""
    try:
        got = json.loads(_path(item_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) and got.get("id") == item_id else None


def save(item: dict) -> dict:
    with changed:
        item["updated"] = _now()
        write_private(_path(item["id"]), item)
        changed.notify_all()
    return item


def change(item_id: str, do: Callable[[dict], Any]) -> dict | None:  # noqa: ANN401
    """``do`` to the item as it is now, written only when it changed it; None: it is not here."""
    with changed:
        item = load(item_id)
        if item is None or item.get("gone"):
            return item
        was = json.dumps(item, sort_keys=True)
        do(item)
        return save(item) if json.dumps(item, sort_keys=True) != was else item


def forget(item_id: str) -> None:
    """A tombstone told once: the caller's next status hears it, then it goes."""
    with changed:
        _path(item_id).unlink(missing_ok=True)
        changed.notify_all()


def remove(item: dict, why: str) -> None:
    with changed:
        write_private(_path(item["id"]), {"id": item["id"], "gone": why, "repo": item.get("repo", ""),
                                         "checkout": item.get("checkout", ""), "updated": _now()})
        changed.notify_all()


def every() -> list[dict]:
    """All items here, newest first; tombstones left out."""
    out = []
    try:
        names = [p.stem for p in folder().glob("w-*.json")]
    except OSError:
        return []
    for name in names:
        if valid(name) and (got := load(name)) is not None and not got.get("gone"):
            out.append(got)
    return sorted(out, key=lambda i: (i.get("started") or "", i["id"]), reverse=True)


def shown(item: dict) -> dict:
    """What a caller reads of an item (outside-tools §3.3)."""
    return {k: item.get(k) for k in (
        "id", "repo", "checkout", "from", "by_session", "title", "way", "state", "outside", "asks", "branch",
        "head", "pr", "tokens", "started", "updated", "level", "why", "deliver", "base", "paths", "told", "log",
        "over", "into_head")}


def result(item: dict) -> dict:
    return {"state": item["state"], "branch": item.get("branch") or "", "head": item.get("head") or "",
            "base": item.get("base_ref") or item.get("base") or "", "pr": item.get("pr"),
            "summary": item.get("summary") or "", "checks": item.get("checks") or {},
            "tokens": item.get("tokens") or 0, "level": item.get("level") or ""}


def sweep(now: float | None = None, git: Callable[..., subprocess.CompletedProcess] | None = None) -> None:
    """Items that waited a week for a go are removed; of the finished, the last
    500 are kept, and an older one goes once nothing of it is left to take:
    a pull request is on GitHub, a branch here was merged (it goes with it)
    or deleted, and what went into a Gnomish stage's working copy is there
    (its branch goes with it)."""
    now = time.time() if now is None else now
    git = git or _git
    finished = []
    for item in every():
        since = item.get("waiting_since")
        if item["state"] == "waiting" and not item.get("go") and isinstance(since, (int, float)) and now - since > WAIT_S:
            remove(item, "it waited seven days for a person's go, and was removed")
        elif item["state"] in ENDED:
            finished.append(item)
    for item in finished[KEEP:]:
        branch = item.get("branch") or ""
        if item.get("deliver") in ("branch", "into") and branch and item.get("head"):
            ref = f"refs/heads/{branch}"
            at = git(item["checkout"], "rev-parse", "--verify", "-q", ref).stdout.strip()
            base = item.get("base_ref") or "HEAD"
            if at and item["deliver"] == "branch" and \
                    git(item["checkout"], "merge-base", "--is-ancestor", at, base).returncode != 0:
                continue                              # its work is still only there
            if at:
                git(item["checkout"], "update-ref", "-d", ref, at)
        forget(item["id"])


def _git(checkout: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", checkout, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def now() -> str:
    return _now()


def private_folder() -> Path:
    """The folder, 0700, with ``~/.axor`` 0700 too: only the person's own processes reach in."""
    here = folder()
    here.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        for p in (here, here.parent):
            os.chmod(p, 0o700)
    return here
