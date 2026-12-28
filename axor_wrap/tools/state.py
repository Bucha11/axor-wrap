"""What this computer knows of the person's tools: what ``tools connect`` did
to each (so ``disconnect`` undoes exactly that), and the last check of each
runtime there (so the level is measured, not assumed).

One file, ``~/.axor/tools/state.json``, 0600, under ``~/.axor``, which the
agents' sandboxes cannot write: an agent that read a page cannot raise its
tool's level by writing a passed check here. Written whole or not at all,
under a lock: the daemon's re-check and a ``tools check`` in a terminal may
finish at once.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS, protect

_LOCK = threading.Lock()


def folder() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir() / "tools"


def path() -> Path:
    return folder() / "state.json"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    folder().mkdir(parents=True, exist_ok=True, mode=0o700)
    with _LOCK:
        if IS_WINDOWS:
            yield
            return
        import fcntl

        fd = os.open(folder() / ".state.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def load() -> dict[str, Any]:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def tool(name: str) -> dict[str, Any]:
    entry = load().get(name)
    return entry if isinstance(entry, dict) else {}


def _save(data: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=folder())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        protect(tmp)
        os.replace(tmp, path())
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def change(name: str, edit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """``edit`` the tool's entry in place, under the lock; the entry after."""
    with _locked():
        data = load()
        entry = data.get(name) if isinstance(data.get(name), dict) else {}
        edit(entry)
        if entry:
            data[name] = entry
        else:
            data.pop(name, None)
        _save(data)
        return entry


def record_check(name: str, runtime: str, *, ok: bool, level: str, version: str, why: str,
                 ts: float) -> None:
    def edit(entry: dict[str, Any]) -> None:
        entry.setdefault("checks", {})[runtime] = {
            "ok": ok, "level": level, "version": version, "why": why[:300], "ts": ts}

    change(name, edit)
