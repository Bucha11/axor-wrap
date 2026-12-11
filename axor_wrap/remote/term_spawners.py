"""Openers for terminals with no input API (docs/mobile-app-v0.2.md §3.7.3, level B).

These only open a window running ``argv`` in ``cwd``. The caller wraps the
agent in the PTY wrapper (``axor-wrap session …``), which is how the session
is then typed into. The environment rides along as an ``env K=V …`` prefix.

No shell anywhere: commands are argv lists. A GUI terminal started directly
(not through ``open``/IPC) would block, so it is started detached through
``popen``; both ``run`` and ``popen`` are injected so tests need no terminal.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence

from axor_wrap.remote.accounts import own_environ
from axor_wrap.remote.terminal import Runner, TerminalError, default_runner
from axor_wrap.windows import (
    CREATE_BREAKAWAY_FROM_JOB,
    CREATE_NEW_CONSOLE,
    CREATE_NEW_PROCESS_GROUP,
    IS_WINDOWS,
)

Popen = Callable[[Sequence[str], dict[str, str] | None], None]


def default_popen(argv: Sequence[str], env: dict[str, str] | None = None) -> None:
    """Start ``argv`` detached from the host: own session, no stdio."""
    try:
        subprocess.Popen(list(argv), env={**own_environ(), **(env or {})},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise TerminalError(f"{argv[0]}: {exc}") from exc


def with_env(argv: Sequence[str], env: dict[str, str]) -> list[str]:
    return ["env", *(f"{k}={v}" for k, v in env.items()), *argv] if env else list(argv)


class TerminalApp:
    """macOS Terminal.app: ``do script`` runs one line in the user's login
    shell, so the line is built with ``shlex`` (POSIX quoting) and handed to
    a fixed ``on run argv`` script as an argument — never AppleScript source."""

    name = "terminal_app"
    SCRIPT = ("on run argv", 'tell application "Terminal" to do script (item 1 of argv)',
              "end run")

    def __init__(self, run: Runner = default_runner, binary: str = "osascript") -> None:
        self._run = run
        self._bin = binary

    def available(self) -> bool:
        return sys.platform == "darwin" and shutil.which(self._bin) is not None

    @staticmethod
    def line(cwd: str, argv: Sequence[str], env: dict[str, str]) -> str:
        return f"{shlex.join(['cd', cwd])} && exec {shlex.join(with_env(argv, env))}"

    def open(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> None:
        # the line starts with "cd", so osascript never takes it for a flag
        self._run([self._bin, *(a for ln in self.SCRIPT for a in ("-e", ln)),
                   self.line(cwd, argv, env)], None)


class Ghostty:
    """Ghostty: on macOS a new instance through ``open -na`` (returns at once);
    elsewhere the ``ghostty`` binary, started detached."""

    name = "ghostty"

    def __init__(self, run: Runner = default_runner, popen: Popen = default_popen,
                 platform: str = sys.platform, binary: str = "ghostty") -> None:
        self._run = run
        self._popen = popen
        self._mac = platform == "darwin"
        self._bin = binary

    def available(self) -> bool:
        if self._mac:
            return os.path.isdir("/Applications/Ghostty.app") or shutil.which(self._bin) is not None
        return shutil.which(self._bin) is not None

    def open(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> None:
        args = [f"--working-directory={cwd}", "-e", *with_env(argv, env)]
        if self._mac:
            self._run(["open", "-na", "Ghostty", "--args", *args], None)
        else:
            self._popen([self._bin, *args], None)


class Alacritty:
    """Alacritty: a window in the running instance over its IPC socket
    (``alacritty msg create-window``); with none running, a new instance."""

    name = "alacritty"

    def __init__(self, run: Runner = default_runner, popen: Popen = default_popen,
                 binary: str = "alacritty") -> None:
        self._run = run
        self._popen = popen
        self._bin = binary

    def available(self) -> bool:
        return shutil.which(self._bin) is not None

    def open(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> None:
        args = ["--working-directory", cwd, "-e", *with_env(argv, env)]
        try:
            self._run([self._bin, "msg", "create-window", *args], None)
        except TerminalError:
            self._popen([self._bin, *args], None)


class CustomCommand:
    """The user's own command from config, e.g. ``"my-term --cwd {cwd} -e {argv}"``.

    The template is split with ``shlex`` first; only then is ``{cwd}``
    replaced inside its item (one item, whatever it contains) and a lone
    ``{argv}`` item replaced by the argv items — nothing is ever re-parsed,
    so no value can become a flag split or shell code. Without ``{argv}``
    the argv goes at the end."""

    name = "custom"

    def __init__(self, template: str, popen: Popen = default_popen) -> None:
        try:
            self._parts = shlex.split(template)
        except ValueError as exc:
            raise TerminalError(f"spawn command {template!r}: {exc}") from exc
        if not self._parts:
            raise TerminalError("spawn command is empty")
        if any("{argv}" in p and p != "{argv}" for p in self._parts):
            raise TerminalError("{argv} must be a word of its own in the spawn command")
        self._popen = popen

    def available(self) -> bool:
        return shutil.which(self._parts[0].replace("{cwd}", "")) is not None

    def argv(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> list[str]:
        prog = with_env(argv, env)
        out: list[str] = []
        for part in self._parts:
            if part == "{argv}":
                out.extend(prog)
            else:
                out.append(part.replace("{cwd}", cwd))
        if "{argv}" not in self._parts:
            out.extend(prog)
        return out

    def open(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> None:
        self._popen(self.argv(cwd, argv, env), None)


class WindowsConsole:
    """Windows: a console window of its own (conhost, or Windows Terminal
    where it is the default terminal). The argv goes to CreateProcess as it
    is — no cmd.exe, no env(1): the environment is the process's own. Out of
    the daemon's job where that job allows it, so the session outlives a
    restart of the service."""

    name = "console"

    def __init__(self, popen: Callable[..., object] = subprocess.Popen) -> None:
        self._popen = popen

    def available(self) -> bool:
        return IS_WINDOWS

    def open(self, cwd: str, argv: Sequence[str], env: dict[str, str]) -> None:
        flags = CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP
        try:
            try:
                self._popen(list(argv), cwd=cwd, env={**own_environ(), **env},
                            creationflags=flags | CREATE_BREAKAWAY_FROM_JOB)
            except OSError:
                self._popen(list(argv), cwd=cwd, env={**own_environ(), **env},
                            creationflags=flags)
        except OSError as exc:
            raise TerminalError(f"{argv[0]}: {exc}") from exc
