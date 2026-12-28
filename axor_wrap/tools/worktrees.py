"""The worktrees a tool made, known before their first agent calls a tool
(outside-tools §6.1, §6.2, §9).

Orca's plugin calls ``axor-wrap tools register-worktree <path> --tool orca``
on ``workspace.created``, bb's on ``thread.created`` with a managed worktree.
The repository's journal of outside text is opened then (its file and header
written, so the first sidecar there follows marks from its first call), and
the worktree is remembered with the tool that made it, in
``~/.axor/tools/worktrees.json``: what ``tools list`` and ``disconnect`` tell
of. Nothing here is a permission: a worktree not registered is guarded all
the same, by its sidecar.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from axor_wrap.agents import journal
from axor_wrap.tools import state

KEPT = 500


def path() -> Path:
    return state.folder() / "worktrees.json"


def load() -> list[dict[str, Any]]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = data.get("worktrees") if isinstance(data, dict) else None
    return [w for w in found if isinstance(w, dict)] if isinstance(found, list) else []


def open_journal(folder: str) -> Path | None:
    """The repository's journal, its header written when it has none; None
    outside git."""
    common = journal.common_dir(folder)
    if not common:
        return None
    file = journal.journal_path(journal.key_of(common))
    with journal._locked(file):
        if not file.exists() or file.stat().st_size == 0:
            fd = journal._open_append(file)
            try:
                os.write(fd, journal._header(common, time.time()))
            finally:
                os.close(fd)
    return file


def register(folder: str | Path, tool: str, *, now: float | None = None) -> dict[str, Any]:
    """Remember ``folder`` as a worktree ``tool`` made; what was kept. Raises
    ValueError for a folder that is not in a git repository."""
    real = os.path.realpath(os.fspath(folder))
    if not os.path.isdir(real):
        raise ValueError(f"{real} is not a folder")
    common = journal.common_dir(real)
    if not common:
        raise ValueError(f"{real} is not in a git repository")
    file = open_journal(real)
    entry = {"path": real, "tool": tool, "repo": common, "key": journal.key_of(common),
             "journal": str(file), "ts": time.time() if now is None else now}

    # under the state's lock: Orca makes many worktrees at once
    with state._locked():
        kept = [w for w in load() if w.get("path") != real and os.path.isdir(str(w.get("path", "")))]
        kept.append(entry)
        tmp = path().with_name(f".worktrees-{os.getpid()}")
        tmp.write_text(json.dumps({"worktrees": kept[-KEPT:]}, indent=1), encoding="utf-8")
        os.replace(tmp, path())
    return entry


def of_tool(tool: str) -> list[dict[str, Any]]:
    return [w for w in load() if w.get("tool") == tool and os.path.isdir(str(w.get("path", "")))]
