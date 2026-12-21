"""``axor-wrap session claude-code|codex|qwen-code [args…]`` — an agent in a terminal the
owner's phone can type into, whatever terminal it is.

The agent runs in a pseudo-terminal this process owns. The local terminal
sees it byte for byte as if run directly: input, output, resize, exit code.
Alongside, a unix socket private to the user (``~/.axor/host/pty/*.sock``)
lets ``axor-wrap host`` type into the agent and read its screen. On Windows
the agent runs on a ConPTY pseudo console and the socket is a 127.0.0.1 port
behind a per-user token (axor_wrap.remote.conpty). The agent
(and so its hooks) gets ``AXOR_SESSION=<socket>``, which is how the host
matches the hook's session to this terminal.

Level B of docs/mobile-app-v0.2.md §3.7: works in any terminal — Ghostty,
Alacritty, Terminal.app, an IDE's — at the cost of starting the agent through
this wrapper (or the shim that does it for you).

Two rules keep the person at the keyboard first:

* **Local input wins.** Remote input that arrives while someone typed here in
  the last ``LOCAL_QUIET_S`` seconds waits until they pause.
* **The wrapper never stands between them and their agent.** Anything that
  fails on the remote side — the socket, a client — is dropped; the session
  goes on as a plain terminal.

Socket protocol: one JSON object per line, one answer per line.

    {"op": "paste", "text": "…"}   bracketed paste when the app asked for it
    {"op": "keys", "data": "…"}    raw bytes (escape sequences) as a string
    {"op": "screen"}               → {"ok": true, "text": "…"}
    {"op": "ping"}                 → {"ok": true, "pid": …}
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import struct
import sys
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS, cli_argv, protect, runtime_dir, user_tag

ENV_SESSION = "AXOR_SESSION"
LOCAL_QUIET_S = 1.5
SCREEN_KEEP = 256 * 1024          # raw output kept for the screen when pyte is absent
AGENT_BINARIES = {"claude-code": "claude", "codex": "codex", "qwen-code": "qwen"}
PASTE_ON, PASTE_OFF = b"\x1b[?2004h", b"\x1b[?2004l"
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]"
                   r"|\x1b[=>78DEHMNOc]|[\x00-\x08\x0b-\x1f\x7f]")


def pty_dir() -> Path:
    """Short, private, per user — where the sidecar's sockets live too. A unix
    socket path has a hard limit (104 bytes on macOS, 108 on Linux); under a
    long home directory ~/.axor/host/pty overran it and the wrapper died."""
    explicit = os.environ.get("AXOR_PTY_DIR")
    if explicit:
        return Path(explicit)
    base = runtime_dir()
    return Path(base) / f"axor-{user_tag()}" / "pty"


MAX_SOCK = 100                    # under every platform's sun_path limit


def shim_dir() -> Path:
    return Path.home() / ".axor" / "bin"


def real_binary(name: str, path: str | None = None) -> str | None:
    """The agent's own binary on PATH, skipping our shim directory — the shim
    is named like the agent and would otherwise run itself forever."""
    shim = os.path.realpath(shim_dir())
    dirs = [d for d in (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep)
            if d and os.path.realpath(d) != shim]
    return shutil.which(name, path=os.pathsep.join(dirs))


class Screen:
    """What the pane shows. A real VT screen with pyte (``axor-wrap[remote]``),
    else the tail of the output with control sequences stripped — rough with
    full-screen apps, but never wrong about what text was printed."""

    def __init__(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        self._raw: deque[bytes] = deque()
        self._raw_len = 0
        try:
            import pyte

            self._screen: Any = pyte.Screen(cols, rows)
            self._stream: Any = pyte.ByteStream(self._screen)
        except ImportError:
            self._screen = self._stream = None

    def feed(self, data: bytes) -> None:
        if self._stream is not None:
            with contextlib.suppress(Exception):   # a sequence pyte chokes on: skip it
                self._stream.feed(data)
            return
        self._raw.append(data)
        self._raw_len += len(data)
        while self._raw_len > SCREEN_KEEP and len(self._raw) > 1:
            self._raw_len -= len(self._raw.popleft())

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        if self._screen is not None:
            self._screen.resize(rows, cols)

    def text(self) -> str:
        if self._screen is not None:
            return "\n".join(line.rstrip() for line in self._screen.display).rstrip("\n")
        raw = b"".join(self._raw).decode("utf-8", errors="replace")
        clean = _ANSI.sub("", raw.replace("\r\n", "\n")).replace("\r", "\n")
        lines = [ln.rstrip() for ln in clean.split("\n")]
        return "\n".join(lines[-self.rows:]).strip("\n")


def _winsize(fd: int) -> tuple[int, int]:
    import fcntl
    import termios

    try:
        rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        return 120, 40
    return (cols or 120), (rows or 40)


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    import fcntl
    import termios

    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _own_folder(path: Path) -> None:
    """Raise unless ``path`` is a real folder of this user's: under /tmp
    another user could have made it first, or left a link there. (Windows
    has no uid; the temp folder there is the user's own, and :func:`protect`
    closes the folder to anyone else.)"""
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or (not IS_WINDOWS and st.st_uid != os.getuid()):
        raise PermissionError(errno.EPERM, f"not a folder of this user's: {path}")


class Session:
    """The running wrapper: a child on a pty, the local terminal, the socket."""

    def __init__(self, argv: Sequence[str], env: dict[str, str] | None = None, *,
                 stdin: int | None = None, stdout: int | None = None,
                 sock_path: str | None = None) -> None:
        self.argv = list(argv)
        self.stdin = sys.stdin.fileno() if stdin is None else stdin
        self.stdout = sys.stdout.fileno() if stdout is None else stdout
        if sock_path is None:
            folder = pty_dir()
            for d in (folder.parent, folder):
                d.mkdir(parents=True, exist_ok=True, mode=0o700)
                _own_folder(d)
                os.chmod(d, 0o700)
                protect(d)
            sock_path = str(folder / f"{secrets.token_hex(4)}.sock")
        self.sock_path = sock_path
        self.env = {**(env if env is not None else os.environ), ENV_SESSION: self.sock_path}
        self.paste_mode = False
        self.last_local = 0.0
        self.pending: list[bytes] = []
        self.clients: dict[socket.socket, bytes] = {}
        self.master = -1
        self.pid = -1

    # ── the child ────────────────────────────────────────────────────────────
    def _spawn(self) -> None:
        import pty

        cols, rows = _winsize(self.stdin) if os.isatty(self.stdin) else (120, 40)
        self.screen = Screen(cols, rows)
        pid, master = pty.fork()
        if pid == 0:   # the child: become the agent
            try:
                os.execvpe(self.argv[0], self.argv, self.env)
            except OSError as exc:
                os.write(2, f"axor-wrap session: {self.argv[0]}: {exc}\n".encode())
            os._exit(127)
        self.pid, self.master = pid, master
        _set_winsize(master, cols, rows)

    def _resize(self, *_: object) -> None:
        if os.isatty(self.stdin):
            cols, rows = _winsize(self.stdin)
            _set_winsize(self.master, cols, rows)
            self.screen.resize(cols, rows)
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGWINCH)

    # ── remote input ─────────────────────────────────────────────────────────
    def _write_child(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            try:
                n = os.write(self.master, view)
            except InterruptedError:
                continue
            view = view[n:]

    def _remote(self, data: bytes) -> None:
        if self.pending or time.monotonic() - self.last_local < LOCAL_QUIET_S:
            self.pending.append(data)       # someone is typing here: after they pause
        else:
            self._write_child(data)

    def _flush_pending(self) -> None:
        if self.pending and time.monotonic() - self.last_local >= LOCAL_QUIET_S:
            data, self.pending = b"".join(self.pending), []
            self._write_child(data)

    def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if op == "ping":
            return {"ok": True, "pid": self.pid}
        if op == "screen":
            return {"ok": True, "text": self.screen.text(), "cols": self.screen.cols,
                    "rows": self.screen.rows}
        if op == "paste":
            text = str(request.get("text") or "").encode()
            self._remote(b"\x1b[200~" + text + b"\x1b[201~" if self.paste_mode else text)
            return {"ok": True, "queued": bool(self.pending)}
        if op == "keys":
            self._remote(str(request.get("data") or "").encode())
            return {"ok": True, "queued": bool(self.pending)}
        return {"ok": False, "error": f"unknown op {op!r}"}

    def _client_readable(self, conn: socket.socket, sel: selectors.BaseSelector) -> None:
        try:
            chunk = conn.recv(65536)
        except OSError:
            chunk = b""
        if not chunk:
            self._drop(conn, sel)
            return
        buf = self.clients.get(conn, b"") + chunk
        if len(buf) > 1024 * 1024:
            self._drop(conn, sel)
            return
        *lines, rest = buf.split(b"\n")
        self.clients[conn] = rest
        for line in lines:
            try:
                reply = self.answer(json.loads(line))
            except (ValueError, AttributeError):
                reply = {"ok": False, "error": "not a JSON object"}
            try:
                conn.sendall((json.dumps(reply) + "\n").encode())
            except OSError:
                self._drop(conn, sel)
                return

    def _drop(self, conn: socket.socket, sel: selectors.BaseSelector) -> None:
        with contextlib.suppress(KeyError, ValueError):
            sel.unregister(conn)
        self.clients.pop(conn, None)
        conn.close()

    def _track_paste_mode(self, data: bytes) -> None:
        on, off = data.rfind(PASTE_ON), data.rfind(PASTE_OFF)
        if on > off:
            self.paste_mode = True
        elif off > on:
            self.paste_mode = False

    # ── the loop ─────────────────────────────────────────────────────────────
    def listen(self) -> socket.socket:
        """The socket the host types through. Raises OSError when it cannot be
        made — the caller then runs the agent plainly (main)."""
        if len(os.fsencode(self.sock_path)) > MAX_SOCK:
            raise OSError(errno.ENAMETOOLONG, f"socket path too long: {self.sock_path}")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            listener.bind(self.sock_path)
        except OSError:
            listener.close()
            raise
        finally:
            os.umask(old_umask)
        listener.listen(4)
        listener.setblocking(False)
        return listener

    def run(self, listener: socket.socket | None = None) -> int:
        listener = listener or self.listen()
        self._spawn()
        sel = selectors.DefaultSelector()
        sel.register(self.master, selectors.EVENT_READ, "child")
        sel.register(listener, selectors.EVENT_READ, "listener")
        local_tty = os.isatty(self.stdin)
        saved = None
        if local_tty:
            import termios
            import tty

            saved = termios.tcgetattr(self.stdin)
            tty.setraw(self.stdin)
            signal.signal(signal.SIGWINCH, self._resize)
        with contextlib.suppress(ValueError, OSError):
            sel.register(self.stdin, selectors.EVENT_READ, "local")
        try:
            while True:
                timeout = 0.25 if self.pending else None
                for key, _ in sel.select(timeout):
                    what = key.data
                    if what == "child":
                        try:
                            data = os.read(self.master, 65536)
                        except OSError as exc:
                            if exc.errno in (errno.EIO, errno.EBADF):
                                return self._finish()
                            raise
                        if not data:
                            return self._finish()
                        self._track_paste_mode(data)
                        self.screen.feed(data)
                        with contextlib.suppress(OSError):
                            os.write(self.stdout, data)
                    elif what == "local":
                        try:
                            data = os.read(self.stdin, 65536)
                        except OSError:
                            data = b""
                        if not data:
                            sel.unregister(self.stdin)
                            continue
                        self.last_local = time.monotonic()
                        self._write_child(data)
                    elif what == "listener":
                        with contextlib.suppress(OSError):
                            conn, _ = listener.accept()
                            conn.setblocking(True)
                            conn.settimeout(5)
                            self.clients[conn] = b""
                            sel.register(conn, selectors.EVENT_READ, "client")
                    else:
                        self._client_readable(key.fileobj, sel)  # type: ignore[arg-type]
                self._flush_pending()
        finally:
            if saved is not None:
                import termios

                termios.tcsetattr(self.stdin, termios.TCSADRAIN, saved)
            for conn in list(self.clients):
                conn.close()
            listener.close()
            with contextlib.suppress(OSError):
                os.unlink(self.sock_path)
            with contextlib.suppress(OSError):
                os.close(self.master)

    def _finish(self) -> int:
        _, status = os.waitpid(self.pid, 0)
        return os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") \
            else (status >> 8)


def _plainly(argv: list[str]) -> int:
    """The agent with no wrapper: this process becomes it. Windows has no
    such exec (``os.execv`` there starts it and returns to the shell at
    once): it is run, and its exit code passed on — Ctrl+C is the agent's
    alone (it reaches every process on the console, and this one would
    otherwise end it)."""
    if IS_WINDOWS:
        import signal
        import subprocess

        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            return subprocess.call(argv)
        finally:
            signal.signal(signal.SIGINT, previous)
    os.execv(argv[0], argv)


def _unseal() -> bool:
    """Open a provider key that came sealed (axor_wrap.remote.providers) into
    this process's environment, which the agent inherits; False, said, when
    it does not open."""
    from axor_wrap import issued
    from axor_wrap.remote.providers import unseal_environ

    try:
        unseal_environ(os.environ)
    except (issued.IssuedError, RuntimeError, OSError, ImportError) as exc:
        print(f"axor-wrap: the provider account's key did not open here: {exc}", file=sys.stderr)
        return False
    return True


def _governed(agent: str, binary: str, args: Sequence[str]) -> list[str]:
    """The agent's command line, its hooks kept on whatever the folder's own
    settings say (axor_wrap.agents.hooks_on); what goes in the environment is
    put in this process's, which the agent inherits."""
    from axor_wrap.agents.hooks_on import kept

    program = cli_argv([binary])
    args, extra = kept(agent, args, os.environ, program=program)
    os.environ.update(extra)
    return [*program, *args]


def provider_exec(agent: str, args: Sequence[str]) -> int:
    """``axor-wrap provider-exec``: open the key, then become the agent."""
    binary_name = AGENT_BINARIES.get(agent, agent)
    binary = real_binary(binary_name)
    if binary is None:
        print(f"axor-wrap provider-exec: {binary_name} is not on PATH", file=sys.stderr)
        return 127
    if not _unseal():
        return 1
    return _plainly(_governed(agent, binary, args))


def main(agent: str, args: Sequence[str]) -> int:
    if not _unseal():
        return 1
    binary_name = AGENT_BINARIES.get(agent, agent)
    binary = real_binary(binary_name)
    if binary is None:
        print(f"axor-wrap session: {binary_name} is not on PATH", file=sys.stderr)
        return 127
    # Windows: npm's claude.cmd run as the node script it wraps (no cmd.exe)
    argv = _governed(agent, binary, args)
    if os.environ.get(ENV_SESSION):
        # already inside a wrapper (a nested shell, the shim twice): no second one
        return _plainly(argv)
    try:
        if IS_WINDOWS:
            from axor_wrap.remote.conpty import ConsoleSession

            session: Session = ConsoleSession(argv)
        else:
            session = Session(argv)
        listener = session.listen()
    except OSError as exc:
        # never stand between the person and their agent: run it plainly
        print(f"axor-wrap session: no remote control for this session ({exc})",
              file=sys.stderr)
        return _plainly(argv)
    code = session.run(listener)
    return code if code >= 0 else 128 - code
