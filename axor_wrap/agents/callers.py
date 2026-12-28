"""Which agent session a process belongs to (outside-tools §3.1).

The work API must know whether a call comes from an agent, and which one,
without taking the caller's word for it: an agent that read a page can say
anything, and clear its environment too. So the hook records the agent CLI's
process id with the sidecar at the session's start (:func:`record`, through
``Sidecar.register_pid``), and the daemon reads the peer's process id off the
socket (:func:`peer_pid`) and walks its parents (:func:`agent_session_of`).
A process with a registered agent among its parents is that agent's session.

The records live under ``~/.axor/agents``, which the agents' sandboxes cannot
reach; each holds the process's start time, so a pid the system gave to a
later process names nobody.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS

MAX_DEPTH = 64                   # parents walked from a caller to its agent


def records_dir() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir() / "agents"


# ── processes ────────────────────────────────────────────────────────────────

def _proc_linux(pid: int) -> tuple[int, str, str] | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            stat = fh.read()
    except OSError:
        return None
    name = stat[stat.find("(") + 1:stat.rfind(")")]
    rest = stat.rpartition(")")[2].split()
    try:
        return int(rest[1]), rest[19], name
    except (IndexError, ValueError):
        return None


def _proc_ps(pid: int) -> tuple[int, str, str] | None:
    """macOS and other Unix without /proc: ``ps``. ``lstart`` is five words."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-o", "lstart=", "-o", "comm=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    words = out.stdout.split()
    if out.returncode != 0 or len(words) < 7:
        return None
    try:
        return int(words[0]), " ".join(words[1:6]), os.path.basename(" ".join(words[6:]))
    except ValueError:
        return None


def _proc_windows(pid: int, table: dict | None = None) -> tuple[int, str, str] | None:
    from axor_wrap import windows

    try:
        k32 = windows._kernel32()
        procs = table if table is not None else windows._processes(k32)
        start = windows._started(k32, pid)
    except (OSError, AttributeError, ValueError):
        return None
    if pid not in procs or start is None:
        return None
    parent, image = procs[pid]
    return int(parent), str(start), str(image)


def process(pid: int) -> tuple[int, str, str] | None:
    """``(parent pid, start, name)`` of a running process; None when it does
    not run or cannot be looked at. ``start`` tells it from a later process
    given the same pid."""
    if pid <= 0:
        return None
    if IS_WINDOWS:
        return _proc_windows(pid)
    if os.path.isdir("/proc/self"):
        return _proc_linux(pid)
    return _proc_ps(pid)


def parents(pid: int) -> list[tuple[int, str, str]]:
    """``pid`` and its parents, nearest first: ``(pid, start, name)``. Stops
    where a parent started after its child (its pid went to a later process)."""
    chain: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    table = None
    if IS_WINDOWS:
        from axor_wrap import windows

        with contextlib.suppress(OSError, AttributeError, ValueError):
            table = windows._processes(windows._kernel32())
    while pid > 0 and pid not in seen and len(chain) < MAX_DEPTH:
        seen.add(pid)
        info = _proc_windows(pid, table) if IS_WINDOWS else process(pid)
        if info is None:
            break
        parent, start, name = info
        if chain and IS_WINDOWS and int(start) > int(chain[-1][1]):
            break            # Windows keeps a dead parent's pid in its children
        chain.append((pid, start, name))
        pid = parent
    return chain


def _not_agent(name: str) -> bool:
    from axor_wrap.windows import _NOT_AGENT

    stem = name.lower().rsplit("/", 1)[-1].removesuffix(".exe")
    return stem in _NOT_AGENT or stem.startswith("python")


def agent_cli_pid(start: int | None = None) -> int:
    """The agent CLI this hook runs under: the nearest parent that is not a
    shell, Python or a launcher (the CLI runs its hook through a shell, and
    ``axor-wrap`` may be a launcher of its own). 0 when there is none."""
    first = os.getppid() if start is None else start
    for pid, _start, name in parents(first):
        if not _not_agent(name):
            return pid
    return 0


# ── the records ──────────────────────────────────────────────────────────────

def _path(pid: int) -> Path:
    return records_dir() / f"{pid}.json"


def record(pid: int, agent: str, session_id: str, root: str, cwd: str = "",
           launcher: str = "") -> bool:
    """Process ``pid`` is the agent CLI of ``agent``'s session ``session_id``,
    governed by the sidecar of ``root``. The first record of a running process
    stays: another session cannot take an agent's process over."""
    info = process(pid)
    if info is None or not agent or not session_id:
        return False
    start = info[1]
    folder = records_dir()
    path = _path(pid)
    with contextlib.suppress(OSError, ValueError):
        old = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(old, dict) and old.get("start") == start:
            return old.get("agent") == agent and old.get("session_id") == session_id
    body = {"pid": pid, "start": start, "agent": agent, "session_id": session_id,
            "root": root, "cwd": cwd or root, "launcher": launcher, "ts": time.time()}
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = folder / f".{pid}.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(body, fh)
        os.replace(tmp, path)
    except OSError:
        return False
    _prune(folder)
    return True


def forget(pid: int, agent: str, session_id: str) -> None:
    """The session ended: its process is nobody's any more."""
    path = _path(pid)
    with contextlib.suppress(OSError, ValueError):
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("agent") == agent and old.get("session_id") == session_id:
            path.unlink()


def _prune(folder: Path, every: int = 50) -> None:
    """Records of processes that ended, now and then."""
    names = list(folder.glob("*.json"))
    if len(names) < every:
        return
    for path in names:
        with contextlib.suppress(OSError, ValueError):
            if _live(json.loads(path.read_text(encoding="utf-8"))) is None:
                path.unlink()


def _live(rec: Any) -> dict | None:  # noqa: ANN401 - a parsed record
    if not isinstance(rec, dict):
        return None
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    info = process(pid)
    return rec if info is not None and info[1] == rec.get("start") else None


def _ask_sidecar(root: str, agent: str, session_id: str) -> dict | None:
    from axor_wrap.agents import client
    from axor_wrap.agents.sidecar import socket_path

    try:
        said = client._request(socket_path(root), {"op": "session", "agent": agent,
                                                   "session_id": session_id}, 5.0)
    except (OSError, ValueError):
        return None
    return said if isinstance(said, dict) else None


def agent_session_of(pid: int) -> dict | None:
    """The agent session process ``pid`` belongs to: itself or the nearest of
    its parents that a hook registered as an agent CLI. None when no agent is
    among them.

    ``{"session": "<agent>:<session id>", "agent", "session_id", "root" (the
    workspace its sidecar serves), "cwd", "pid" (the agent's), "launcher",
    "outside" (whether it read outside text), "asked" (whether its sidecar
    answered)}``. A sidecar that does not answer, or does not know the
    session, makes ``outside`` true: what cannot be asked is not clean."""
    for each, start, _name in parents(pid):
        try:
            rec = json.loads(_path(each).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("start") != start:
            continue
        agent, session_id = str(rec.get("agent") or ""), str(rec.get("session_id") or "")
        root = str(rec.get("root") or "")
        said = _ask_sidecar(root, agent, session_id) if root else None
        known = bool(said and said.get("known"))
        return {"session": f"{agent}:{session_id}", "agent": agent, "session_id": session_id,
                "root": root, "cwd": str(rec.get("cwd") or root), "pid": each,
                "launcher": str(rec.get("launcher") or ""),
                "outside": bool(said.get("outside")) if known and said else True,
                "asked": known}
    return None


# ── who is on the other end of a socket ─────────────────────────────────────

_LOCAL_PEERPID = 0x002           # macOS <sys/un.h>
_SOL_LOCAL = 0


def peer_pid(sock: socket.socket | int) -> int | None:
    """The process id of the peer of a Unix socket (``SO_PEERCRED`` on Linux,
    ``LOCAL_PEERPID`` on macOS), or the client of a Windows named pipe, given
    its handle (``GetNamedPipeClientProcessId``). None when the system cannot
    say."""
    if IS_WINDOWS:
        return _pipe_client_pid(sock if isinstance(sock, int) else sock.fileno())
    if isinstance(sock, int):
        sock = socket.socket(fileno=os.dup(sock))
        try:
            return peer_pid(sock)
        finally:
            sock.close()
    try:
        if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
            raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid = struct.unpack("3i", raw)[0]
        elif sys.platform == "darwin":
            raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, struct.calcsize("i"))
            pid = struct.unpack("i", raw)[0]
        else:
            return None
    except (OSError, struct.error):
        return None
    return pid if pid > 0 else None


def _pipe_client_pid(handle: int) -> int | None:
    import ctypes
    from ctypes import wintypes

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        call = k32.GetNamedPipeClientProcessId
        call.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
        call.restype = wintypes.BOOL
        pid = wintypes.ULONG()
        if not call(wintypes.HANDLE(handle), ctypes.byref(pid)):
            return None
    except (OSError, AttributeError):
        return None
    return int(pid.value) or None
