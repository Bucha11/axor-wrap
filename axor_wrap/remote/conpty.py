"""``axor-wrap session`` on Windows: the agent on a ConPTY pseudo console.

What axor_wrap.remote.session does with a pty, a unix socket and one select
loop, done the Windows way:

* the agent runs on a pseudo console through pywinpty, which brings its own
  ConPTY (the one Windows Terminal ships) and the fixes it has;
* the host's channel is a 127.0.0.1 port: the session's path
  (``AXOR_SESSION``) names a file with the port and a random token that only
  this user may read, and a caller without the token is hung up on — as the
  sidecar does (axor_wrap.agents.sidecar.dial is the other end);
* the console this runs in is put in VT mode both ways (raw input, so Ctrl+C
  reaches the agent as a key; escape sequences out) and given back as it
  was; its size is looked at every ``TICK_S`` (there is no SIGWINCH);
* threads read the pseudo console, the keyboard and the host's connections:
  on Windows there is nothing to select() on but sockets.

The protocol, the two rules (local input wins; never in the way) and the
screen are the session's own.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import secrets
import socket
import threading
import time
from collections.abc import Sequence
from typing import Any

from axor_wrap.remote.session import Screen, Session
from axor_wrap.windows import protect

TICK_S = 0.25
MAX_LINE = 1024 * 1024
# console modes (wincon.h)
_PROCESSED_INPUT, _LINE_INPUT, _ECHO_INPUT = 0x0001, 0x0002, 0x0004
_VT_INPUT = 0x0200
_PROCESSED_OUTPUT, _VT_PROCESSING = 0x0001, 0x0004
_UTF8 = 65001


def _size(fd: int) -> tuple[int, int] | None:
    try:
        size = os.get_terminal_size(fd)
    except OSError:
        return None
    return (size.columns or 120), (size.lines or 40)


class _Console:
    """The console this process runs in, set for a terminal inside it until
    :meth:`restore`. Nothing where stdin / stdout are not a console."""

    def __init__(self, stdin: int, stdout: int) -> None:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._k32 = k32
        self._saved: list[tuple[int, int]] = []
        self._cp: tuple[int, int] | None = None
        for fd, clear, add in ((stdin, _PROCESSED_INPUT | _LINE_INPUT | _ECHO_INPUT, _VT_INPUT),
                               (stdout, 0, _PROCESSED_OUTPUT | _VT_PROCESSING)):
            try:
                handle = msvcrt.get_osfhandle(fd)
            except OSError:
                continue
            mode = wintypes.DWORD()
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                self._saved.append((handle, mode.value))
                k32.SetConsoleMode(handle, (mode.value & ~clear) | add)
        if self._saved:
            self._cp = (k32.GetConsoleCP(), k32.GetConsoleOutputCP())
            k32.SetConsoleCP(_UTF8)
            k32.SetConsoleOutputCP(_UTF8)

    def restore(self) -> None:
        for handle, mode in self._saved:
            self._k32.SetConsoleMode(handle, mode)
        if self._cp is not None:
            self._k32.SetConsoleCP(self._cp[0])
            self._k32.SetConsoleOutputCP(self._cp[1])


class ConsoleSession(Session):
    """:class:`Session` with a pseudo console for the pty and a token-gated
    127.0.0.1 port for the unix socket."""

    def __init__(self, argv: Sequence[str], env: dict[str, str] | None = None, *,
                 stdin: int | None = None, stdout: int | None = None,
                 sock_path: str | None = None) -> None:
        super().__init__(argv, env, stdin=stdin, stdout=stdout, sock_path=sock_path)
        self._mu = threading.RLock()    # the reader threads and the loop share the state
        self._token = ""
        self.proc: Any = None

    # ── the child ────────────────────────────────────────────────────────────
    def _spawn(self) -> None:
        from winpty import PtyProcess

        cols, rows = _size(self.stdout) or (120, 40)
        self.screen = Screen(cols, rows)
        self.proc = PtyProcess.spawn(self.argv, env=self.env, dimensions=(rows, cols))
        self.pid = self.proc.pid

    def _resize(self, *_: object) -> None:
        size = _size(self.stdout)
        if size is None or size == (self.screen.cols, self.screen.rows):
            return
        cols, rows = size
        with contextlib.suppress(Exception):     # the agent just ended: nothing to resize
            self.proc.setwinsize(rows, cols)
        self.screen.resize(cols, rows)

    def _write_child(self, data: bytes) -> None:
        with contextlib.suppress(EOFError):      # the agent just ended
            self.proc.write(data.decode("utf-8", errors="replace"))

    def _finish(self) -> int:
        return int(self.proc.wait() or 0)

    # ── the host's channel ───────────────────────────────────────────────────
    def listen(self) -> socket.socket:
        """A 127.0.0.1 port, and at ``sock_path`` the file :func:`dial` reads
        it from (whole or not at all, readable by this user alone). Raises
        OSError when it cannot be made — the caller then runs the agent
        plainly."""
        listener = socket.create_server(("127.0.0.1", 0))
        token = secrets.token_hex(32)
        tmp = f"{self.sock_path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"port": listener.getsockname()[1], "token": token,
                           "pid": os.getpid()}, f)
            protect(tmp)
            os.replace(tmp, self.sock_path)
        except OSError:
            listener.close()
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        self._token = token
        return listener

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return              # closed: the session is over
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        """One connection: the token first, then one JSON request per line."""
        with conn:
            conn.settimeout(5)
            buf, trusted = b"", False
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                if len(buf) > MAX_LINE:
                    return
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    if not trusted:
                        if not secrets.compare_digest(line.strip(), self._token.encode()):
                            return          # not this user: hung up on
                        trusted = True
                        continue
                    try:
                        with self._mu:
                            reply = self.answer(json.loads(line))
                    except (ValueError, AttributeError):
                        reply = {"ok": False, "error": "not a JSON object"}
                    try:
                        conn.sendall((json.dumps(reply) + "\n").encode())
                    except OSError:
                        return

    # ── the readers ──────────────────────────────────────────────────────────
    def _read_child(self, events: queue.Queue[tuple[str, bytes]]) -> None:
        while True:
            try:
                text = self.proc.read(65536)
            except (EOFError, OSError):
                break
            if text:
                events.put(("child", text.encode("utf-8")))
        events.put(("child", b""))

    def _read_local(self, events: queue.Queue[tuple[str, bytes]]) -> None:
        # a console's own reader (ReadConsoleW, as UTF-8): os.read would get
        # the console's code page
        try:
            source = open(self.stdin, "rb", buffering=0, closefd=False)  # noqa: SIM115
        except OSError:
            return
        console = type(source).__name__ == "_WindowsConsoleIO"
        with source:
            while True:
                try:
                    data = source.read(65536)
                except OSError:
                    return
                if not data:
                    if not console:
                        return          # the end of a pipe
                    data = b"\x1a"      # Ctrl+Z, which the console reader calls an end
                events.put(("local", data))

    # ── the loop ─────────────────────────────────────────────────────────────
    def run(self, listener: socket.socket | None = None) -> int:
        listener = listener or self.listen()
        self._spawn()
        events: queue.Queue[tuple[str, bytes]] = queue.Queue()
        console = _Console(self.stdin, self.stdout)
        for target, arg in ((self._read_child, events), (self._accept, listener),
                            (self._read_local, events)):
            threading.Thread(target=target, args=(arg,), daemon=True).start()
        try:
            while True:
                try:
                    what, data = events.get(timeout=TICK_S)
                except queue.Empty:
                    what, data = "", b""
                with self._mu:
                    if what == "child":
                        if not data:
                            return self._finish()
                        self._track_paste_mode(data)
                        self.screen.feed(data)
                        with contextlib.suppress(OSError):
                            os.write(self.stdout, data)
                    elif what == "local":
                        self.last_local = time.monotonic()
                        self._write_child(data)
                    self._resize()
                    self._flush_pending()
        finally:
            console.restore()
            listener.close()
            with contextlib.suppress(OSError):
                os.unlink(self.sock_path)
            with contextlib.suppress(Exception):
                self.proc.close(force=True)
