"""A command does a piece: the engine of a name in the settings (outside-tools §11.4).

Today's ``--agent "<cmd>"`` of ``swarm host`` and ``program run``, given a name
(``engines.<name>.command``) and its contract written down: it runs in the
leaf's worktree with ``AXOR_FOCUS`` (what to do, in words), ``AXOR_TASK`` (the
piece as JSON: name, words, paths, check) and ``AXOR_RESULT`` (a file it may
write ``{"why", "tokens"}`` to); it leaves its changes in the worktree; exit 0
is done, any other exit failed. What it changed becomes one commit and goes
through the lead's gate whole. Level ``result``, unless a check measured more.

The command line is the shell's, as ``--agent`` gives it: ``/bin/sh -c`` on
Linux and macOS, ``cmd.exe /d /s /c`` on Windows.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from axor_wrap.tools import engine
from axor_wrap.tools.engine import Handle, Piece, Seen
from axor_wrap.windows import IS_WINDOWS


class Command:
    paid = "subscription"             # the person's own command, on what it signs in with

    def __init__(self, name: str, conf: Mapping[str, Any]) -> None:
        self.name, self.command = name, str(conf.get("command") or "")
        self.level = engine.measured(name, "result", "")

    def ready(self, checkout: Path) -> str | None:
        if not self.command.strip():
            return f"the settings give {self.name} no command"
        try:
            first = shlex.split(self.command, posix=not IS_WINDOWS)[0].strip('"')
        except (ValueError, IndexError):
            return f"the command of {self.name} cannot be read"
        if IS_WINDOWS and first.lower() in _CMD_OWN:
            return None
        if "/" in first or (IS_WINDOWS and "\\" in first):
            here = Path(first) if Path(first).is_absolute() else Path(checkout) / first
            return None if here.exists() else f"{first} is not there"
        return None if shutil.which(first) else f"{first} is not on PATH"

    def start(self, piece: Piece, worktree: Path, env: Mapping[str, str]) -> Handle:
        at = engine.home_of(piece.task)
        at.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = at / "result.json"
        result.unlink(missing_ok=True)
        task = {"name": piece.name, "does": piece.does, "paths": list(piece.paths), "check": piece.check, "base": piece.base}
        h = Handle(self.name, piece, str(worktree), str(at), {"log": str(at / "command.log"), "result": str(result)})
        h.proc = engine.group(shell(self.command), cwd=worktree, out=Path(h.data["log"]), env={
            **env, "AXOR_FOCUS": piece.does, "AXOR_TASK": json.dumps(task), "AXOR_RESULT": str(result),
            "AXOR_WORKTREE": str(worktree)})
        h.save()
        return h

    def poll(self, h: Handle) -> Seen:
        code = h.proc.poll()
        log = engine.tail(Path(h.data["log"]))
        if code is None:
            return Seen("working", log=log)
        said = engine._json(Path(h.data["result"]))
        tokens = said.get("tokens") if isinstance(said.get("tokens"), int) and not isinstance(said.get("tokens"), bool) else None
        why = " ".join(str(said.get("why") or "").split())[:engine.SAID]
        if code == 0:
            return Seen("done", tokens=tokens, log=log, why=why or f"{self.name} ended well")
        return Seen("failed", tokens=tokens, log=log, why=why or f"{self.name} failed (exit {code}): " + " ".join(log.split())[-400:])

    def answer(self, h: Handle, ask: str, text: str) -> None:
        """A command does not ask: nothing to answer."""

    def again(self, h: Handle) -> None:
        """A command is never held for a quota: nothing to try again."""

    def cancel(self, h: Handle) -> None:
        engine.end_group(h.proc)

    def finish(self, h: Handle, worktree: Path) -> str:
        return engine.commit_all(worktree, h.piece, self.name)


# what cmd.exe does itself: no program on PATH has these names
_CMD_OWN = frozenset({"call", "cd", "chdir", "copy", "del", "dir", "echo", "erase", "exit", "for", "if", "md", "mkdir",
                      "move", "popd", "pushd", "rd", "ren", "rename", "rmdir", "set", "type"})


def shell(command: str) -> list[str] | str:
    """The command line run by the shell. Windows: cmd.exe given the line as
    it is (``/s``: the outer quotes go, the line's own are kept), as
    ``subprocess`` does for ``shell=True``."""
    if not IS_WINDOWS:
        return ["/bin/sh", "-c", command]
    return f'"{os.environ.get("COMSPEC") or "cmd.exe"}" /d /s /c "{command}"'


def named(name: str, checkout: str | Path) -> str:
    """The command a repository's factory settings give ``name`` ("": none):
    ``--agent <name>`` instead of a command line."""
    from axor_wrap.agents import factory

    entry = factory.of(str(checkout)) or {}
    conf = ((entry.get("settings") or {}).get("engines") or {}).get(name)
    if not isinstance(conf, Mapping) or name in engine.KINDS or conf.get("on") is not True:
        return ""
    return str(conf.get("command") or "")
