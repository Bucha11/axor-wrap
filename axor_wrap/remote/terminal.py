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

import contextlib
import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

Runner = Callable[[Sequence[str], dict[str, str] | None], str]

# key name (protocol) -> the bytes a terminal receives for it
KEY_BYTES = {
    "esc": "\x1b", "enter": "\r", "tab": "\t", "shift_tab": "\x1b[Z",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "ctrl_c": "\x03", "backspace": "\x7f",
    # reading up a full-screen agent (Claude Code on the alternate screen: no scrollback)
    "page_up": "\x1b[5~", "page_down": "\x1b[6~",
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


# a session's `unreachable`: WSL cannot run Windows programs (wezterm.exe)
# and the Windows daemon does not answer for it — `wsl --shutdown` mends it
INTEROP = "wsl_interop"
INTEROP_RETRY_S = 60.0
# `wezterm cli` with no WezTerm running: what it prints, and what Axor says
_WEZTERM_DOWN_SIGNS = ("failed to connect to", "no running wezterm")
WEZTERM_DOWN = "WezTerm is not running on this computer"
SPAWN_WAIT_S = 25
# what a Windows program run from WSL says (or does) when interop is broken
_INTEROP_SIGNS = ("UtilAcceptVsock", "WSL ERROR", "timed out", "Exec format error")


def interop_broken(error: str) -> bool:
    return any(sign in error for sign in _INTEROP_SIGNS)


def _unanswered() -> type[Exception]:
    from axor_wrap.remote.wsl_bridge import Unanswered

    return Unanswered


def _bridge_op(args: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """``wezterm cli`` arguments (as WezTerm builds them) as a bridge op."""
    if args[0] == "list":
        return "list", {}
    pane = args[args.index("--pane-id") + 1]
    if args[0] == "get-text":
        return "get-text", {"pane": pane}
    if args[0] == "send-text":
        return "send-text", {"pane": pane, "text": args[-1], "paste": "--no-paste" not in args}
    raise TerminalError(f"wezterm cli {args[0]} is not done for WSL")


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
    wezterm = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().startswith("wezterm")
    if wezterm and list(argv[1:2]) == ["cli"] and "--no-auto-start" not in argv:
        # a socket whose WezTerm is gone (it was restarted) makes `wezterm cli`
        # start a mux server of its own, which keeps our pipes open: the call
        # then never returns, the timeout neither (Windows), and the host stops
        # answering. Without the server, it fails at once
        argv = [argv[0], "cli", "--no-auto-start", *argv[2:]]
    if IS_WINDOWS and not full.get("WEZTERM_UNIX_SOCKET") and wezterm:
        from axor_wrap.windows import wezterm_socket

        sock = wezterm_socket()           # outside a pane, wezterm.exe cannot find it itself
        if sock:
            full["WEZTERM_UNIX_SOCKET"] = sock
    # Windows: what the CLI prints is UTF-8 whatever the console's code page,
    # and a host with no console of its own opens no window for it
    extra: dict[str, Any] = {"encoding": "utf-8", "errors": "replace",
                             "creationflags": CREATE_NO_WINDOW} if IS_WINDOWS else {}
    # a new tab waits longer: a busy WezTerm took over 10 s to open one, and the
    # session was not started (under the WSL bridge's 30 s for a request taken)
    spawn = wezterm and "spawn" in argv[2:4]
    try:
        out = subprocess.run(list(argv), capture_output=True, text=True,
                             timeout=SPAWN_WAIT_S if spawn else 10, env=full, check=False, **extra)
    except subprocess.TimeoutExpired as exc:
        if wezterm:
            raise TerminalError(f"WezTerm did not answer in {exc.timeout:g} s — try again") from exc
        raise TerminalError(f"{argv[0]}: {exc}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise TerminalError(f"{argv[0]}: {exc}") from exc
    if out.returncode != 0:
        if wezterm and any(s in out.stderr.lower() for s in _WEZTERM_DOWN_SIGNS):
            raise TerminalError(f"{WEZTERM_DOWN} — open it, then try again")
        raise TerminalError(f"{' '.join(argv[:3])}: {out.stderr.strip()[:300] or out.returncode}")
    return out.stdout


def wezterm_down(exc: BaseException) -> bool:
    """A ``wezterm cli`` call that failed because no WezTerm runs."""
    return str(exc).startswith(WEZTERM_DOWN)


class WezTerm:
    """``wezterm cli`` talks to the running WezTerm (its mux) over a unix
    socket: found by ``WEZTERM_UNIX_SOCKET`` — which a pane's own processes
    inherit and the hook records — or, outside WezTerm, the running GUI.
    Windows too: there ``wezterm.exe`` is run as is (no cmd.exe), and since a
    pane has no tty to ask ``ps`` about, what runs in it is the agent's
    process the hook named (``AGENT_ANCHOR``)."""

    name = "wezterm"

    def __init__(self, run: Runner = default_runner, binary: str = "wezterm",
                 spawn_where: str = "tab", windows_gui: bool = False,
                 bridge: Any = None) -> None:  # noqa: ANN401 - a wsl_bridge.Client
        self._run = run
        self._bin = binary
        self._where = spawn_where
        # WSL driving the Windows WezTerm: through the Windows daemon
        # (axor_wrap.remote.wsl_bridge) while it answers, else wezterm.exe
        # itself — WSL interop, which can break until `wsl --shutdown`
        self.windows_gui = windows_gui
        self.bridge = bridge
        # why its panes cannot be reached now ("" when they can, or when it is
        # not for want of a channel): INTEROP
        self.unreachable = ""
        self._exe_down_until = 0.0
        # the panes as this round listed them, by the WezTerm asked (new_round)
        self._listed: dict[tuple[tuple[str, str], ...], list[dict[str, Any]]] = {}

    def new_round(self) -> None:
        """The next look at the panes is a fresh one."""
        self._listed = {}

    def _panes(self, pane: Pane) -> list[dict[str, Any]]:
        """This round's panes: every session asked for the whole list twice,
        a process each time (nine sessions: 18 of them, 1.7 s of a round, and
        as many timeouts when WezTerm did not answer). Empty when it did not."""
        import json

        listed = self._listed       # a round begun meanwhile has its own
        if pane.env not in listed:
            try:
                got = json.loads(self._cli(pane, "list", "--format", "json") or "[]")
            except (TerminalError, ValueError):
                got = []
            listed[pane.env] = [p for p in got if isinstance(p, dict)] \
                if isinstance(got, list) else []
        return listed[pane.env]

    @property
    def opens(self) -> bool:
        """A new pane from WSL opens on Windows: only the Windows daemon can
        start it in this distro, and only while it answers."""
        return not self.windows_gui or (self.bridge is not None and self.bridge.up())

    def available(self) -> bool:
        if self.windows_gui:
            # the Windows daemon may come up after this one
            return True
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
        if not self.windows_gui:
            return self._run([self._bin, "cli", *args], dict(pane.env) if pane else None)
        if self.bridge is not None and self.bridge.up():
            op, kw = _bridge_op(args)
            try:
                out = self.bridge.call(op, **kw)
            except _unanswered() as exc:
                if exc.taken and op == "send-text":
                    # it took the text: typing it again with wezterm.exe typed it twice
                    raise TerminalError("the Windows daemon took the text but did not say it "
                                        "was typed — look at the session before sending again") from exc
                # the Windows daemon went quiet: wezterm.exe itself
            else:
                self.unreachable = ""
                return out
        import time

        if time.monotonic() < self._exe_down_until:
            raise TerminalError(f"{INTEROP}: WSL cannot start Windows programs now")
        try:
            out = self._run([self._bin, "cli", *args], windows_socket_env())
        except TerminalError as exc:
            if interop_broken(str(exc)):
                # every .exe hangs the same way: not tried again for a while
                self.unreachable = INTEROP
                self._exe_down_until = time.monotonic() + INTEROP_RETRY_S
            raise
        self.unreachable = ""
        return out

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
        return any(str(p.get("pane_id")) == pane.ref for p in self._panes(pane))

    def title(self, pane: Pane) -> str:
        """The pane's title: Claude Code sets it to the session's topic."""
        return next((str(p.get("title") or "") for p in self._panes(pane)
                     if str(p.get("pane_id")) == pane.ref), "")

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
        from axor_wrap.windows import IS_WINDOWS, cli_argv, with_env, wsl_distro

        if self.windows_gui:
            # WSL: a tab of the Windows WezTerm, opened by the Windows daemon
            # in this distro (wsl.exe there), with this daemon's PATH
            if self.bridge is None or not self.bridge.up():
                raise TerminalError("a new tab for WSL is opened by axor-wrap on Windows, "
                                    "and it does not answer — is its daemon running?")
            import os

            out = self.bridge.spawn(wsl_distro(), cwd, list(argv),
                                    {"PATH": os.environ.get("PATH", ""), **env},
                                    window=self._where == "window").strip()
            if not out.isdigit():
                raise TerminalError(f"the Windows daemon answered {out[:80]!r}, not a pane id")
            return Pane(self.name, out)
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

    def start(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              popen: Callable[..., Any] = subprocess.Popen) -> None:
        """No WezTerm runs: start it, with ``argv`` in its first window (the
        program gets the environment of the process WezTerm starts with)."""
        from axor_wrap.remote.accounts import own_environ
        from axor_wrap.windows import CREATE_NEW_PROCESS_GROUP, IS_WINDOWS

        extra: dict[str, Any] = {}
        if IS_WINDOWS:
            extra["creationflags"] = CREATE_NEW_PROCESS_GROUP | 0x00000008  # DETACHED_PROCESS
        else:
            extra["start_new_session"] = True
        try:
            popen([self._bin, "start", "--cwd", cwd, "--", *argv], cwd=cwd,
                  env={**own_environ(), **env}, stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **extra)
        except OSError as exc:
            raise TerminalError(f"{WEZTERM_DOWN}, and it did not start: {exc}") from exc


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

    if in_wsl() and not shutil.which("wezterm"):
        # the Windows WezTerm: through the Windows daemon, else wezterm.exe
        from axor_wrap.remote.wsl_bridge import Client

        wez = WezTerm(run, binary=wsl_wezterm() or "wezterm.exe", spawn_where=where,
                      windows_gui=True, bridge=Client())
    else:
        wez = WezTerm(run, spawn_where=where)
    return [Pty(), Tmux(run), wez, Kitty(run, spawn_where=where), ITerm2(run)]


def windows_socket_env(users: Path | None = None) -> dict[str, str] | None:
    """For ``wezterm.exe cli`` run from WSL outside every pane (the daemon,
    a systemd service): the Windows GUI's socket by its full Windows path,
    passed through WSLENV. Left to itself it follows the folder's ``sock``
    link to a bare ``gui-sock-<pid>`` it looks for in its own working folder,
    and fails ("failed to connect to Socket(gui-sock-…)"). The newest socket
    of any profile this user can read; None when there is none."""
    users = users or Path("/mnt/c/Users")
    found: list[tuple[float, Path]] = []
    with contextlib.suppress(OSError):
        for profile in users.iterdir():
            with contextlib.suppress(OSError):
                for p in (profile / ".local" / "share" / "wezterm").glob("gui-sock-*"):
                    found.append((p.stat().st_mtime, p))
    if not found:
        return None
    path = max(found)[1]
    parts = path.parts            # (…, "mnt", "c", "Users", …): the drive follows mnt
    at = len(parts) - 1 - parts[::-1].index("mnt")
    win = f"{parts[at + 1].upper()}:\\" + "\\".join(parts[at + 2:])
    wslenv = ":".join(x for x in (os.environ.get("WSLENV", ""), "WEZTERM_UNIX_SOCKET") if x)
    return {"WEZTERM_UNIX_SOCKET": win, "WSLENV": wslenv}


def find_pane(anchors: dict[str, str], available: Sequence[Any]) -> Pane | None:
    for backend in available:
        pane = backend.detect(anchors)
        if pane is not None:
            return pane
    return None
