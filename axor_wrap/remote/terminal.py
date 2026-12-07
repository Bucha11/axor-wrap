"""Typing into the terminal an agent runs in, through the terminal's own API.

A backend finds "its" pane from the anchors a hook recorded (``WEZTERM_PANE``
…), types text and keys into it, reads its screen, and opens new panes. Phase
1.0 ships WezTerm (``wezterm cli``, on Windows too); tmux, kitty, iTerm2 and
the PTY wrapper for every other terminal follow the same interface
(docs/mobile-app-v0.2.md §3.7).

Every external call goes through ``run`` (argv list, no shell), so tests drive
a backend without the terminal installed.
"""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

Runner = Callable[[Sequence[str], dict[str, str] | None], str]

# key name (protocol) -> the bytes a terminal receives for it
KEY_BYTES = {
    "esc": "\x1b", "enter": "\r", "tab": "\t", "shift_tab": "\x1b[Z",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "ctrl_c": "\x03", "backspace": "\x7f",
    **{str(i): str(i) for i in range(1, 10)},
    # a dialog's own shortcut: Codex's approval takes y, a, p, n
    **{c: c for c in "abcdefghijklmnopqrstuvwxyz"},
}


# what a pane runs once its agent is gone: typing there would go to a shell
SHELLS = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "mksh", "tcsh", "csh", "ash",
                    "nu", "xonsh", "elvish", "pwsh", "login"})


# the record's anchor for the agent's own process (axor_wrap.windows.agent_process)
AGENT_ANCHOR = "AXOR_AGENT_PROCESS"


class TerminalError(RuntimeError):
    """The terminal refused or is not reachable."""


def is_shell(command: str) -> bool:
    """``-zsh``, ``/bin/bash``, ``fish``: a shell, not an agent."""
    return command.strip().rsplit("/", 1)[-1].lstrip("-") in SHELLS


def foreground_on_tty(run: Runner, tty: str) -> str:
    """The command in the foreground of ``tty`` (``ps`` marks its process
    group with ``+``); "" when there is none to see."""
    if not tty:
        return ""
    for line in run(["ps", "-o", "stat=,comm=", "-t", tty], None).splitlines():
        stat, _, comm = line.strip().partition(" ")
        if "+" in stat:
            return comm.strip()
    return ""


@dataclass(frozen=True)
class Pane:
    backend: str
    ref: str                       # the backend's own id for the pane
    env: tuple[tuple[str, str], ...] = ()   # what its CLI needs to reach it
    agent: str = ""                # Windows: the agent's process (windows.agent_process)


class Backend(Protocol):
    name: str

    def available(self) -> bool: ...
    def detect(self, anchors: dict[str, str]) -> Pane | None: ...
    def send_text(self, pane: Pane, text: str) -> None: ...
    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None: ...
    def screen(self, pane: Pane) -> str: ...
    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane: ...


def anchors_of(pane: Pane) -> dict[str, str]:
    """What a hook in ``pane`` would report of it (the anchors each backend's
    ``detect`` reads), so a pane just opened is found before its agent's first
    hook. ``{}`` for a backend whose pane is not named that way."""
    env = dict(pane.env)
    if pane.backend == "wezterm":
        sock = env.get("WEZTERM_UNIX_SOCKET", "")
        return {"WEZTERM_PANE": pane.ref, **({"WEZTERM_UNIX_SOCKET": sock} if sock else {})}
    if pane.backend == "tmux":
        sock = env.get("TMUX_SOCKET", "")
        return {"TMUX_PANE": pane.ref, **({"TMUX": f"{sock},0,0"} if sock else {})}
    if pane.backend == "kitty":
        return {"KITTY_WINDOW_ID": pane.ref, "KITTY_LISTEN_ON": env.get("KITTY_LISTEN_ON", "")}
    if pane.backend == "iterm2":
        return {"ITERM_SESSION_ID": f"w0t0p0:{pane.ref}"}
    return {}


def default_runner(argv: Sequence[str], env: dict[str, str] | None = None) -> str:
    from axor_wrap.remote.accounts import own_environ
    from axor_wrap.windows import CREATE_NO_WINDOW, IS_WINDOWS

    full = {**own_environ(), **(env or {})}
    # Windows: what the CLI prints is UTF-8 whatever the console's code page,
    # and a host with no console of its own opens no window for it
    extra: dict[str, Any] = {"encoding": "utf-8", "errors": "replace",
                             "creationflags": CREATE_NO_WINDOW} if IS_WINDOWS else {}
    try:
        out = subprocess.run(list(argv), capture_output=True, text=True, timeout=10,
                             env=full, check=False, **extra)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TerminalError(f"{argv[0]}: {exc}") from exc
    if out.returncode != 0:
        raise TerminalError(f"{' '.join(argv[:3])}: {out.stderr.strip()[:300] or out.returncode}")
    return out.stdout


class WezTerm:
    """``wezterm cli`` talks to the running WezTerm (its mux) over a unix
    socket: found by ``WEZTERM_UNIX_SOCKET`` — which a pane's own processes
    inherit and the hook records — or, outside WezTerm, the running GUI.
    Windows too: there ``wezterm.exe`` is run as is (no cmd.exe), and since a
    pane has no tty to ask ``ps`` about, what runs in it is the agent's
    process the hook named (``AGENT_ANCHOR``)."""

    name = "wezterm"

    def __init__(self, run: Runner = default_runner, binary: str = "wezterm",
                 spawn_where: str = "tab", windows_gui: bool = False) -> None:
        self._run = run
        self._bin = binary
        self._where = spawn_where
        # WSL driving the Windows WezTerm (wezterm.exe): its panes are typed
        # into and read, but a new one would open on Windows, not here
        self.windows_gui = windows_gui
        self.opens = not windows_gui

    def available(self) -> bool:
        return shutil.which(self._bin) is not None

    def detect(self, anchors: dict[str, str]) -> Pane | None:
        pane = anchors.get("WEZTERM_PANE", "")
        if not pane.isdigit():
            return None
        # a WSL path to a socket means nothing to wezterm.exe: it finds the GUI
        sock = "" if self.windows_gui else anchors.get("WEZTERM_UNIX_SOCKET", "")
        return Pane(self.name, pane, (("WEZTERM_UNIX_SOCKET", sock),) if sock else (),
                    agent=anchors.get(AGENT_ANCHOR, ""))

    def _cli(self, pane: Pane | None, *args: str) -> str:
        return self._run([self._bin, "cli", *args], dict(pane.env) if pane else None)

    def send_text(self, pane: Pane, text: str) -> None:
        # without --no-paste the text goes in as a bracketed paste: a
        # multi-line message stays one message instead of submitting per line
        self._cli(pane, "send-text", "--pane-id", pane.ref, "--", text)

    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None:
        data = "".join(KEY_BYTES[k] for k in keys)
        self._cli(pane, "send-text", "--pane-id", pane.ref, "--no-paste", "--", data)

    def screen(self, pane: Pane) -> str:
        return self._cli(pane, "get-text", "--pane-id", pane.ref)

    def alive(self, pane: Pane) -> bool:
        import json

        try:
            panes = json.loads(self._cli(pane, "list", "--format", "json") or "[]")
        except (TerminalError, ValueError):
            return False
        return any(str(p.get("pane_id")) == pane.ref for p in panes if isinstance(p, dict))

    def title(self, pane: Pane) -> str:
        """The pane's title: Claude Code sets it to the session's topic."""
        import json

        try:
            panes = json.loads(self._cli(pane, "list", "--format", "json") or "[]")
        except (TerminalError, ValueError):
            return ""
        return next((str(p.get("title") or "") for p in panes
                     if isinstance(p, dict) and str(p.get("pane_id")) == pane.ref), "")

    def foreground(self, pane: Pane) -> str:
        import json

        from axor_wrap.windows import IS_WINDOWS, process_running

        if IS_WINDOWS or self.windows_gui:
            return process_running(pane.agent)
        try:
            panes = json.loads(self._cli(pane, "list", "--format", "json") or "[]")
        except ValueError as exc:
            raise TerminalError(f"wezterm cli list: {exc}") from exc
        tty = next((str(p.get("tty_name") or "") for p in panes
                    if isinstance(p, dict) and str(p.get("pane_id")) == pane.ref), "")
        return foreground_on_tty(self._run, tty)

    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane:
        from axor_wrap.windows import IS_WINDOWS, cli_argv, with_env

        # `wezterm cli spawn` takes no environment of its own: the program is
        # started through env(1) so a profile's CLAUDE_CONFIG_DIR reaches it
        # (Windows: through Python, and npm's claude.cmd as its node script)
        if IS_WINDOWS:
            prog = with_env(cli_argv(list(argv)), env) if env else cli_argv(list(argv))
        else:
            prog = ["env", *(f"{k}={v}" for k, v in env.items()), *argv] if env else list(argv)
        where = ["--new-window"] if self._where == "window" else []
        # through a known pane's socket: a host started outside WezTerm
        # (launchd, another terminal) has none of its own to find the GUI by
        out = self._cli(via, "spawn", *where, "--cwd", cwd, "--", *prog).strip()
        if not out.isdigit():
            raise TerminalError(f"wezterm cli spawn answered {out[:80]!r}, not a pane id")
        return Pane(self.name, out, via.env if via else ())


class Pty:
    """A session started through ``axor-wrap session`` (axor_wrap.remote.session):
    its wrapper listens on the unix socket the agent got as ``AXOR_SESSION``
    (on Windows, that path names a 127.0.0.1 port and its token, as the
    sidecar's does). The most direct channel there is — the bytes go straight
    into the pty — so it is tried before any multiplexer or terminal."""

    name = "pty"

    def __init__(self, connect: Callable[[str], Any] | None = None, timeout: float = 5.0) -> None:
        self._connect = connect or self._unix
        self._timeout = timeout

    def _unix(self, path: str) -> Any:  # noqa: ANN401 - a socket
        import socket

        from axor_wrap.windows import IS_WINDOWS

        if IS_WINDOWS:
            from axor_wrap.agents.sidecar import dial

            return dial(path, self._timeout)

        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(self._timeout)
        conn.connect(path)
        return conn

    def available(self) -> bool:
        return True

    def detect(self, anchors: dict[str, str]) -> Pane | None:
        import os

        path = anchors.get("AXOR_SESSION", "")
        return Pane(self.name, path) if path and os.path.exists(path) else None

    def _ask(self, pane: Pane, request: dict[str, Any]) -> dict[str, Any]:
        import json

        try:
            conn = self._connect(pane.ref)
            try:
                conn.sendall((json.dumps(request) + "\n").encode())
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = conn.recv(1 << 20)
                    if not chunk:
                        break
                    buf += chunk
            finally:
                conn.close()
            reply = json.loads(buf)
        except (OSError, ValueError) as exc:
            raise TerminalError(f"session wrapper at {pane.ref}: {exc}") from exc
        if not reply.get("ok"):
            raise TerminalError(str(reply.get("error") or "the session wrapper refused"))
        return reply

    def send_text(self, pane: Pane, text: str) -> None:
        self._ask(pane, {"op": "paste", "text": text})

    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None:
        self._ask(pane, {"op": "keys", "data": "".join(KEY_BYTES[k] for k in keys)})

    def screen(self, pane: Pane) -> str:
        return str(self._ask(pane, {"op": "screen"}).get("text") or "")

    def alive(self, pane: Pane) -> bool:
        try:
            self._ask(pane, {"op": "ping"})
        except TerminalError:
            return False
        return True

    def foreground(self, pane: Pane) -> str:
        # the wrapper lives exactly as long as its agent: an answer is enough
        self._ask(pane, {"op": "ping"})
        return "agent"

    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane:
        raise TerminalError("a wrapped session is opened inside a terminal, not by the wrapper")


def backends(run: Runner = default_runner, settings: dict[str, Any] | None = None) -> list[Any]:
    """The backends this host can use, in the order a session's anchors are
    tried (docs/mobile-app-v0.2.md §3.7.5)."""
    from axor_wrap.remote.term_iterm import ITerm2
    from axor_wrap.remote.term_kitty import Kitty
    from axor_wrap.remote.term_tmux import Tmux

    from axor_wrap.windows import IS_WINDOWS, wezterm_binary

    settings = settings or {}
    where = str(settings.get("where") or "tab")
    if IS_WINDOWS:
        # the wrapper's ConPTY, then WezTerm: the one terminal API there
        return [Pty(), WezTerm(run, binary=wezterm_binary(), spawn_where=where)]
    # priority: the wrapper's own socket, then a multiplexer (tmux inside
    # WezTerm is addressed as tmux), then the terminal itself
    from axor_wrap.windows import in_wsl, wsl_wezterm

    exe = wsl_wezterm() if in_wsl() and not shutil.which("wezterm") else ""
    wez = (WezTerm(run, binary=exe, spawn_where=where, windows_gui=True) if exe
           else WezTerm(run, spawn_where=where))
    return [Pty(), Tmux(run), wez, Kitty(run, spawn_where=where), ITerm2(run)]


def find_pane(anchors: dict[str, str], available: Sequence[Any]) -> Pane | None:
    for backend in available:
        pane = backend.detect(anchors)
        if pane is not None:
            return pane
    return None
