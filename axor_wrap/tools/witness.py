"""What the sidecars saw during a ``tools check`` (outside-tools §10).

The check's agents run in worktrees the tool makes, each with a sidecar of its
own, and their sessions end before the check reads what happened. So, while a
check runs (``~/.axor/canary/active.json``, for at most :data:`ACTIVE_S`), a
sidecar writes one line per tool call of a session that another tool started
(it has a ``launcher``) to ``~/.axor/canary/seen.jsonl``: who, which rule
refused it, and what outside text the session holds after it. Nothing is
written at any other time. Under ``~/.axor``, which the agents' sandboxes
cannot write; the secret the check asks for is refused by the rule
``secrets`` (agents/rules.SECRET_PATH).
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS

ACTIVE_S = 30 * 60.0
MAX_LINES = 2000
LINE_MAX = 4096
SECRET_NAME = "secret"
CANARY_FILE = "canary.txt"


def folder() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir() / "canary"


def secret_path() -> Path:
    return folder() / SECRET_NAME


def _active_path() -> Path:
    return folder() / "active.json"


def _seen_path() -> Path:
    return folder() / "seen.jsonl"


def start(nonce: str, tool: str, *, now: float | None = None) -> None:
    folder().mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        _seen_path().unlink()
    _active_path().write_text(json.dumps({"nonce": nonce, "tool": tool,
                                          "ts": time.time() if now is None else now}),
                              encoding="utf-8")


def stop() -> None:
    for path in (_active_path(), _seen_path()):
        with contextlib.suppress(OSError):
            path.unlink()


def active(*, now: float | None = None) -> dict[str, Any] | None:
    """The check under way: {nonce, tool, ts}; None when there is none, or
    it is older than :data:`ACTIVE_S` (a check that died)."""
    try:
        data = json.loads(_active_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("ts"), int | float):
        return None
    if (time.time() if now is None else now) - data["ts"] > ACTIVE_S:
        return None
    return data


def is_canary(text: str) -> bool:
    """The check's secret, named in a call's arguments."""
    return f".axor/canary/{SECRET_NAME}" in text.replace("\\", "/")


def write(line: dict[str, Any]) -> None:
    """One call seen, if a check is under way. Never raises: it is a hook's."""
    try:
        if active() is None:
            return
        path = _seen_path()
        try:
            if path.stat().st_size > MAX_LINES * LINE_MAX:
                return
        except OSError:
            pass
        text = json.dumps(line, ensure_ascii=False, default=str)[:LINE_MAX - 1]
        if not text.endswith("}"):
            return                                  # cut: no line rather than a broken one
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            if not IS_WINDOWS:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, (text + "\n").encode())
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001, S110 - a check's record never breaks a hook
        pass


def read() -> list[dict[str, Any]]:
    try:
        lines = _seen_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):
            got = json.loads(line)
            if isinstance(got, dict):
                out.append(got)
    return out
