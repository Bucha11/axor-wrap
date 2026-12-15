"""Where a session started from the phone opens on the laptop.

docs/mobile-app-v0.2.md §3.7.6. Two kinds of target:

* **native** backends (WezTerm, tmux, kitty, iTerm2; on Windows WezTerm) open
  a pane and can type into it themselves: the agent runs as is;
* **openers** (Terminal.app, Ghostty, Alacritty, a custom command; on
  Windows a console window) only open a window: the agent
  runs inside ``axor-wrap session``, so it is typed into through the
  wrapper's socket. Either way, a session opened from the phone is
  always one the phone can drive.

Choice, first that applies: the terminal the phone asked for → the one in
``~/.axor/host.json`` (``{"spawn": {"terminal": "ghostty", "where": "tab",
"command": "my-term --cwd {cwd} -e {argv}"}}``) → the terminal of the session
used most recently → the first native backend that opens a pane on its own →
the first opener found.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from axor_wrap.remote import terminal
from axor_wrap.remote.providers import ENV_SEALED
from axor_wrap.remote.term_spawners import (
    Alacritty,
    CustomCommand,
    Ghostty,
    TerminalApp,
    WindowsConsole,
)
from axor_wrap.windows import IS_WINDOWS

ENV_CONFIG = "AXOR_HOST_CONFIG"
OPENER_ORDER = ("ghostty", "alacritty", "terminal_app", "console")
# a session's anchors -> the opener of the terminal it runs in
_BY_TERM_PROGRAM = {"Apple_Terminal": "terminal_app", "ghostty": "ghostty"}


def config_path() -> Path:
    return Path(os.environ.get(ENV_CONFIG) or Path.home() / ".axor" / "host.json")


def settings_root() -> dict[str, Any]:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def settings() -> dict[str, Any]:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    spawn = data.get("spawn") if isinstance(data, dict) else None
    return spawn if isinstance(spawn, dict) else {}


def openers(conf: dict[str, Any] | None = None) -> dict[str, Any]:
    conf = settings() if conf is None else conf
    if IS_WINDOWS:
        # the others start the agent through env(1) or reach a unix socket
        return {"console": WindowsConsole()}
    out: dict[str, Any] = {"ghostty": Ghostty(), "alacritty": Alacritty(),
                           "terminal_app": TerminalApp()}
    template = conf.get("command")
    if isinstance(template, str) and template.strip():
        try:
            out["custom"] = CustomCommand(template)
        except terminal.TerminalError:
            pass
    return out


def wrapped(agent: str, argv: Sequence[str]) -> list[str]:
    """The agent inside the PTY wrapper, run by this very interpreter."""
    return [sys.executable, "-P", "-m", "axor_wrap.cli", "session", agent, "--", *argv[1:]]


def launched(agent: str, argv: Sequence[str]) -> list[str]:
    """The agent through ``axor-wrap provider-exec``: it opens a provider
    key carried sealed in its environment, then becomes the agent."""
    return [sys.executable, "-P", "-m", "axor_wrap.cli", "provider-exec", agent, "--", *argv[1:]]


def _unseen(backend: Any, pane: terminal.Pane | None) -> bool:  # noqa: ANN401
    """A backend whose new pane nobody at the computer would see: a tmux
    server with no client attached."""
    seen = getattr(backend, "seen", None)
    return seen is not None and not seen(pane)


def _opens_alone(backend: Any) -> bool:  # noqa: ANN401
    """A native backend that can open a pane with no pane to go through."""
    if backend.name == "kitty":
        return False                      # remote control needs a window's socket
    if backend.name == "iterm2":
        return Path("/Applications/iTerm.app").exists()
    return backend.name in ("wezterm", "tmux")


def available(backends: Sequence[Any], conf: dict[str, Any] | None = None,
              panes: Sequence[terminal.Pane] = ()) -> list[str]:
    """What the phone may offer: native backends that can open a pane now,
    and the openers found on this machine."""
    have = {p.backend for p in panes}
    names = [b.name for b in backends if b.name != "pty" and getattr(b, "opens", True)
             and b.available()
             and (_opens_alone(b) or b.name in have)]
    names += [n for n, o in openers(conf).items() if o.available()]
    return names


class Spawner:
    def __init__(self, backends: Sequence[Any], conf: dict[str, Any] | None = None,
                 opener_map: dict[str, Any] | None = None) -> None:
        # asked whether it opens a pane each time: WSL's WezTerm does only while
        # the Windows daemon answers
        self.backends = [b for b in backends if b.name != "pty"]
        self.conf = settings() if conf is None else conf
        self.openers = openers(self.conf) if opener_map is None else opener_map

    def _native(self, name: str) -> Any | None:  # noqa: ANN401
        return next((b for b in self.backends if b.name == name and b.available()
                     and getattr(b, "opens", True)), None)

    def choose(self, asked: str | None, recent: Sequence[tuple[terminal.Pane | None,
                                                               dict[str, str]]]) -> str:
        """The target's name. ``recent``: (pane, anchors) of known sessions,
        most recently used first."""
        for name in (asked, self.conf.get("terminal")):
            if name and name != "auto":
                if self._native(name) is None and not (
                        name in self.openers and self.openers[name].available()):
                    raise terminal.TerminalError(f"terminal {name!r} is not available here")
                return name
        # a backend nobody at the computer sees (tmux with no client attached):
        # only when there is nothing else
        unseen: str | None = None
        for pane, anchors in recent:
            if pane is not None and pane.backend != "pty" and self._native(pane.backend):
                if not _unseen(self._native(pane.backend), pane):
                    return pane.backend
                unseen = unseen or pane.backend
                continue
            opener = _BY_TERM_PROGRAM.get(anchors.get("TERM_PROGRAM", ""))
            if anchors.get("ALACRITTY_WINDOW_ID"):
                opener = "alacritty"
            if opener and opener in self.openers and self.openers[opener].available():
                return opener
        for b in self.backends:
            if b.available() and getattr(b, "opens", True) and _opens_alone(b):
                if not _unseen(b, None):
                    return b.name
                unseen = unseen or b.name
        for name in OPENER_ORDER:
            if name in self.openers and self.openers[name].available():
                return name
        if unseen:
            return unseen
        if "custom" in self.openers:
            return "custom"
        raise terminal.TerminalError(
            "no terminal to open a session in — set one in ~/.axor/host.json "
            '({"spawn": {"terminal": "…"}}) or see `axor-wrap host doctor`')

    def spawn(self, name: str, agent: str, cwd: str, argv: Sequence[str], env: dict[str, str],
              panes: Sequence[terminal.Pane]) -> terminal.Pane | None:
        """The pane it opened in (a native backend's); None for an opener's window."""
        native = self._native(name)
        asked = list(argv)
        if native is not None and env.get(ENV_SEALED):
            # a provider's key, sealed: the agent starts through the launcher
            # that opens it in its own process (the opener's wrapper does so too)
            argv = launched(agent, argv)
        if native is not None:
            via = next((p for p in panes if p.backend == name), None)
            if name == "kitty" and via is None:
                raise terminal.TerminalError("kitty opens a tab only next to an open kitty "
                                             "window with remote control on")
            try:
                return native.spawn(cwd, list(argv), env, via=via)
            except terminal.TerminalError as exc:
                start = getattr(native, "start", None)
                if start is None or getattr(native, "windows_gui", False) \
                        or not terminal.wezterm_down(exc):
                    raise
                # no WezTerm runs (it was closed): open it, with the agent in the
                # wrapper, so the phone types into it as into an opener's window
                start(cwd, wrapped(agent, asked), env)
                return None
        self.openers[name].open(cwd, wrapped(agent, argv), env)
        return None
