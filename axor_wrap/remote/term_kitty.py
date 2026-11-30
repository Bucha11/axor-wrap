"""kitty as a terminal backend (docs/mobile-app-v0.2.md §3.7.3, level A).

kitty is reached over its remote-control socket: a window's processes see
``KITTY_WINDOW_ID`` and — when kitty runs with ``listen_on`` (and
``allow_remote_control``) — ``KITTY_LISTEN_ON``. Without a listen address a
process outside kitty (the host) has no way in, so such a window is not
detected: ``host doctor`` tells the user to set ``listen_on``.

Every call goes through ``run`` (argv list, no shell), as in ``terminal.py``.
"""
from __future__ import annotations

import shutil
from collections.abc import Sequence

from axor_wrap.remote.terminal import KEY_BYTES, Pane, Runner, TerminalError, default_runner

LISTEN_KEY = "KITTY_LISTEN_ON"   # where Pane.env keeps the remote-control address


def _literal(text: str) -> str:
    # `send-text TEXT` interprets Python-style escapes (`\e`, `⇺`, …);
    # doubling backslashes keeps what the user typed exactly as typed
    return text.replace("\\", "\\\\")


class Kitty:
    name = "kitty"

    def __init__(self, run: Runner = default_runner, binary: str = "kitten",
                 spawn_where: str = "tab") -> None:
        self._run = run
        self._bin = binary
        self._type = "os-window" if spawn_where == "window" else "tab"

    def available(self) -> bool:
        return shutil.which(self._bin) is not None

    def detect(self, anchors: dict[str, str]) -> Pane | None:
        win = anchors.get("KITTY_WINDOW_ID", "")
        listen = anchors.get("KITTY_LISTEN_ON", "")
        if not win.isdigit() or not listen:
            return None
        return Pane(self.name, win, ((LISTEN_KEY, listen),))

    @staticmethod
    def listen(pane: Pane | None) -> str:
        return dict(pane.env).get(LISTEN_KEY, "") if pane else ""

    def _at(self, pane: Pane, *args: str) -> str:
        to = self.listen(pane)
        if not to:
            raise TerminalError("kitty: no remote-control address (listen_on) for this window")
        return self._run([self._bin, "@", "--to", to, *args], None)

    def send_text(self, pane: Pane, text: str) -> None:
        self._at(pane, "send-text", "--match", f"id:{pane.ref}",
                 "--bracketed-paste", "enable", "--", _literal(text))

    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None:
        data = "".join(KEY_BYTES[k] for k in keys)
        if data:
            self._at(pane, "send-text", "--match", f"id:{pane.ref}", "--", _literal(data))

    def screen(self, pane: Pane) -> str:
        return self._at(pane, "get-text", "--match", f"id:{pane.ref}")

    def alive(self, pane: Pane) -> bool:
        try:
            self.screen(pane)
        except TerminalError:
            return False
        return True

    def foreground(self, pane: Pane) -> str:
        import json

        try:
            tree = json.loads(self._at(pane, "ls", "--match", f"id:{pane.ref}") or "[]")
        except ValueError as exc:
            raise TerminalError(f"kitten @ ls: {exc}") from exc
        for win in (w for o in tree for t in o.get("tabs", []) for w in t.get("windows", [])):
            if str(win.get("id")) == pane.ref:
                procs = win.get("foreground_processes") or [{}]
                return str((procs[0].get("cmdline") or [""])[0])
        return ""

    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane:
        if via is None or not self.listen(via):
            raise TerminalError("kitty: spawning needs a known kitty window to reach kitty by")
        out = self._at(via, "launch", f"--type={self._type}", "--cwd", cwd,
                       *(a for k, v in env.items() for a in ("--env", f"{k}={v}")),
                       "--", *argv).strip()
        if not out.isdigit():
            raise TerminalError(f"kitten @ launch answered {out[:80]!r}, not a window id")
        return Pane(self.name, out, via.env)
