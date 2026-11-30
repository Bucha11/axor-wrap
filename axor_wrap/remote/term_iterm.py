"""iTerm2 as a terminal backend (macOS; docs/mobile-app-v0.2.md §3.7.3, level A).

A session's processes see ``ITERM_SESSION_ID=w0t1p0:<UUID>``; the UUID is the
``id`` AppleScript knows the session by. Every call is ``osascript`` with a
fixed ``on run argv`` script given as ``-e`` lines: what the user typed only
ever travels as an argv item, never as AppleScript source.

osascript stops reading its own options at the first plain argument, so the
first argv item is always one that cannot start with ``-`` (a session UUID,
or the ``/bin/sh`` command line): user text after it is never taken for an
osascript flag.

Every call goes through ``run`` (argv list, no shell), as in ``terminal.py``.
"""
from __future__ import annotations

import re
import shlex
import shutil
from collections.abc import Sequence

from axor_wrap.remote.terminal import (
    KEY_BYTES,
    Pane,
    Runner,
    TerminalError,
    default_runner,
    foreground_on_tty,
)

_UUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
# cd into $1, then exec the rest: cwd and argv stay sh arguments, never code
CD_EXEC = 'cd "$1" && shift && exec "$@"'


def _in_session(*action: str) -> list[str]:
    """A script that finds session ``item 1 of argv`` and runs ``action`` on it as ``s``."""
    return [
        "on run argv",
        'tell application "iTerm2"',
        "repeat with w in windows",
        "repeat with t in tabs of w",
        "repeat with s in sessions of t",
        "if (id of s as text) is (item 1 of argv) then",
        *action,
        "end if",
        "end repeat",
        "end repeat",
        "end repeat",
        "end tell",
        'error "iTerm2 session not found"',
        "end run",
    ]


WRITE_SCRIPT = _in_session("tell s to write text (item 2 of argv) newline no", 'return ""')
CONTENTS_SCRIPT = _in_session("return contents of s")
TTY_SCRIPT = _in_session("return tty of s")
SPAWN_SCRIPT = [
    "on run argv",
    'tell application "iTerm2"',
    "set w to (create window with default profile command (item 1 of argv))",
    "return id of current session of w",
    "end tell",
    "end run",
]


def spawn_command(cwd: str, argv: Sequence[str], env: dict[str, str]) -> str:
    """The one command string iTerm2 takes: sh cds into ``cwd`` and execs
    ``env K=V … argv``, every value shell-quoted."""
    return shlex.join(["/bin/sh", "-c", CD_EXEC, "sh", cwd,
                       "env", *(f"{k}={v}" for k, v in env.items()), *argv])


class ITerm2:
    name = "iterm2"

    def __init__(self, run: Runner = default_runner, binary: str = "osascript") -> None:
        self._run = run
        self._bin = binary

    def available(self) -> bool:
        import sys

        return sys.platform == "darwin" and shutil.which(self._bin) is not None

    def detect(self, anchors: dict[str, str]) -> Pane | None:
        sid = anchors.get("ITERM_SESSION_ID", "").rsplit(":", 1)[-1]
        return Pane(self.name, sid) if _UUID.fullmatch(sid) else None

    def _osa(self, script: Sequence[str], *args: str) -> str:
        return self._run([self._bin, *(a for line in script for a in ("-e", line)), *args], None)

    def send_text(self, pane: Pane, text: str) -> None:
        # `write text` types; wrapping it in bracketed-paste markers keeps a
        # multi-line message one message in the agent's TUI (Claude Code and
        # Codex both turn bracketed paste on)
        self._osa(WRITE_SCRIPT, pane.ref, PASTE_START + text + PASTE_END)

    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None:
        data = "".join(KEY_BYTES[k] for k in keys)
        if data:
            self._osa(WRITE_SCRIPT, pane.ref, data)

    def screen(self, pane: Pane) -> str:
        return self._osa(CONTENTS_SCRIPT, pane.ref)

    def alive(self, pane: Pane) -> bool:
        try:
            self.screen(pane)
        except TerminalError:
            return False
        return True

    def foreground(self, pane: Pane) -> str:
        return foreground_on_tty(self._run, self._osa(TTY_SCRIPT, pane.ref).strip())

    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane:
        out = self._osa(SPAWN_SCRIPT, spawn_command(cwd, argv, env)).strip()
        if not _UUID.fullmatch(out):
            raise TerminalError(f"iTerm2 answered {out[:80]!r}, not a session id")
        return Pane(self.name, out)
