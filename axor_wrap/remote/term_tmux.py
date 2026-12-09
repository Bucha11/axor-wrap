"""tmux as a terminal backend (docs/mobile-app-v0.2.md §3.7.3, level A).

A hook running inside tmux sees ``TMUX_PANE`` (``%N``, unique per server) and
``TMUX`` (``<socket>,<server pid>,<session>``). The socket path makes every
command reach the same server the agent runs in — also from a host started
outside tmux, or when the user runs several servers (``tmux -L``/``-S``).

Every call goes through ``run`` (argv list, no shell), as in ``terminal.py``.
"""
from __future__ import annotations

import re
import shutil
from collections.abc import Sequence

from axor_wrap.remote.terminal import KEY_BYTES, Pane, Runner, TerminalError, default_runner

SOCKET_KEY = "TMUX_SOCKET"      # where Pane.env keeps the server's socket path
_PANE_ID = re.compile(r"%\d+")


def _arg(text: str) -> str:
    """tmux reads an argument ending in ``;`` as the end of a command and
    drops the ``;`` (``hello;`` becomes ``hello``); ``\\;`` keeps it."""
    return text[:-1] + "\\;" if text.endswith(";") else text


class Tmux:
    name = "tmux"

    def __init__(self, run: Runner = default_runner, binary: str = "tmux") -> None:
        self._run = run
        self._bin = binary

    def available(self) -> bool:
        return shutil.which(self._bin) is not None

    def detect(self, anchors: dict[str, str]) -> Pane | None:
        pane = anchors.get("TMUX_PANE", "")
        if not _PANE_ID.fullmatch(pane):
            return None
        sock = anchors.get("TMUX", "").split(",", 1)[0]
        return Pane(self.name, pane, ((SOCKET_KEY, sock),) if sock else ())

    @staticmethod
    def socket(pane: Pane | None) -> str:
        return dict(pane.env).get(SOCKET_KEY, "") if pane else ""

    def _tmux(self, sock: str, *args: str) -> str:
        return self._run([self._bin, *(["-S", sock] if sock else []), *args], None)

    def send_text(self, pane: Pane, text: str) -> None:
        # set-buffer + paste-buffer -p: the text arrives as one bracketed
        # paste (when the program asked for bracketed paste), so a multi-line
        # message is one message; -d drops the buffer afterwards
        buf = f"axor-{pane.ref.lstrip('%')}"
        sock = self.socket(pane)
        self._tmux(sock, "set-buffer", "-b", buf, "--", _arg(text))
        self._tmux(sock, "paste-buffer", "-p", "-d", "-b", buf, "-t", pane.ref)

    def send_keys(self, pane: Pane, keys: Sequence[str]) -> None:
        data = "".join(KEY_BYTES[k] for k in keys)
        if not data:
            return
        # -H: each argument is one byte in hex, so escape sequences go in
        # exactly, not reinterpreted as tmux key names
        self._tmux(self.socket(pane), "send-keys", "-t", pane.ref, "-H",
                   *(f"{b:02x}" for b in data.encode()))

    def screen(self, pane: Pane) -> str:
        return self._tmux(self.socket(pane), "capture-pane", "-p", "-t", pane.ref)

    def seen(self, pane: Pane | None = None) -> bool:
        """Whether a terminal shows the server ``pane`` is in (the default one
        without a pane): a client attached. A window opened in a server no
        one is attached to runs where nobody at the computer sees it."""
        try:
            return bool(self._tmux(self.socket(pane), "list-clients", "-F", "#{client_name}").strip())
        except TerminalError:
            return False

    def alive(self, pane: Pane) -> bool:
        try:
            out = self._tmux(self.socket(pane), "display-message", "-p", "-t", pane.ref,
                             "#{pane_id}")
        except TerminalError:
            return False
        return out.strip() == pane.ref

    def title(self, pane: Pane) -> str:
        """The pane's title: Claude Code sets it to the session's topic."""
        try:
            return self._tmux(self.socket(pane), "display-message", "-p", "-t", pane.ref,
                              "#{pane_title}").strip()
        except TerminalError:
            return ""

    def foreground(self, pane: Pane) -> str:
        return self._tmux(self.socket(pane), "display-message", "-p", "-t", pane.ref,
                          "#{pane_current_command}").strip()

    def spawn(self, cwd: str, argv: Sequence[str], env: dict[str, str],
              via: Pane | None = None) -> Pane:
        sock = self.socket(via)
        tail = ["-P", "-F", "#{pane_id}", "-c", _arg(cwd),
                *(a for k, v in env.items() for a in ("-e", _arg(f"{k}={v}"))),
                "--", *map(_arg, argv)]
        try:
            out = self._tmux(sock, "new-window", *tail)
        except TerminalError:
            # no server on that socket (or no session to add a window to)
            out = self._tmux(sock, "new-session", "-d", *tail)
        ref = out.strip()
        if not _PANE_ID.fullmatch(ref):
            raise TerminalError(f"tmux answered {ref[:80]!r}, not a pane id")
        return Pane(self.name, ref, ((SOCKET_KEY, sock),) if sock else ())
