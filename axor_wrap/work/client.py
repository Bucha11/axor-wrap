"""The caller's half of the work API: one JSON line out, one back, over the
daemon's socket (``~/.axor/work.sock``; a named pipe on Windows). Every
request carries the caller's tool; which agent is calling, the daemon finds
out by itself (work.api)."""
from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import socket
import time
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS

ENV_SOCKET = "AXOR_WORK_SOCKET"       # another place for it: tests, a second daemon
MAX_LINE = 4 << 20
OFF = ("the axor daemon is not running on this computer: start it with `axor-wrap daemon`, "
       "or install it as a service with `axor-wrap connect`")


def socket_path() -> str:
    if explicit := os.environ.get(ENV_SOCKET):
        return explicit
    if IS_WINDOWS:
        user = re.sub(r"[^A-Za-z0-9_.-]", "_", getpass.getuser()) or "user"
        return rf"\\.\pipe\axor-work-{user}"
    return str(Path.home() / ".axor" / "work.sock")


def call(op: str, tool: str, timeout: float = 60.0, **body: Any) -> dict:  # noqa: ANN401
    """The daemon's answer: ``{"ok": true, ...}`` or ``{"ok": false, "error":
    {code, message}}``, ``off`` when nothing answers."""
    line = (json.dumps({"op": op, "tool": tool, **body}, ensure_ascii=False) + "\n").encode()
    try:
        raw = _pipe(line, timeout) if IS_WINDOWS else _socket(line, timeout)
    except (FileNotFoundError, ConnectionRefusedError):
        return {"ok": False, "error": {"code": "off", "message": OFF}}
    except (OSError, TimeoutError) as exc:
        return {"ok": False, "error": {"code": "off", "message": f"{OFF} ({exc})"}}
    try:
        got = json.loads(raw)
    except ValueError:
        return {"ok": False, "error": {"code": "off", "message": "the daemon gave no answer: see ~/.axor/daemon.log"}}
    return got if isinstance(got, dict) else {"ok": False, "error": {"code": "bad_request", "message": "no answer"}}


def _socket(line: bytes, timeout: float) -> bytes:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        conn.connect(socket_path())
        conn.sendall(line)
        return _line(conn.recv)
    finally:
        conn.close()


def _pipe(line: bytes, timeout: float) -> bytes:
    """The named pipe, opened as a file; all of its instances busy: tried again."""
    until = time.monotonic() + min(timeout, 10.0)
    while True:
        try:
            pipe = open(socket_path(), "r+b", buffering=0)  # noqa: SIM115 - closed below
            break
        except OSError as exc:
            if getattr(exc, "winerror", 0) != 231 or time.monotonic() > until:      # ERROR_PIPE_BUSY
                raise
            time.sleep(0.05)
    with contextlib.closing(pipe):
        pipe.write(line)
        return _line(lambda n: pipe.read(n) or b"")


def _line(read: Any) -> bytes:  # noqa: ANN401
    got = bytearray()
    while not got.endswith(b"\n"):
        part = read(65536)
        if not part:
            break
        got += part
        if len(got) > MAX_LINE:
            raise OSError("the answer is too long")
    return bytes(got)
