"""How many pull requests a swarm's lanes have open, by GitHub's own word.

A pull request is a lane's by the name of its branch: an agent of a lane with
a limit is told to open its own from a branch that begins with
``axor/<swarm>/<slot>-``, and a program's is ``program/<id>``. One an agent
opens from another branch is not counted.
"""
from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("axor.swarm")
LOOK_S = 60.0


def prefix(swarm: str, slot: str) -> str:
    return f"axor/{swarm}/{slot}-"


def _ask(workdir: Path) -> list[str]:
    got = subprocess.run(
        ["gh", "api", "--paginate", "repos/{owner}/{repo}/pulls?state=open&per_page=100", "--jq", ".[].head.ref"],
        cwd=workdir, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
    if got.returncode:
        raise OSError(got.stderr.strip()[:200] or f"gh exited {got.returncode}")
    return got.stdout.split()


class OpenPrs:
    def __init__(self, workdir: Path, *, ask: Callable[[Path], list[str]] = _ask,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.workdir, self.ask, self.clock = workdir, ask, clock
        self._branches: list[str] | None = None
        self._why, self._next = "not asked yet", float("-inf")

    def _look(self) -> None:
        if self.clock() < self._next:
            return
        self._next = self.clock() + LOOK_S
        try:
            self._branches, self._why = self.ask(self.workdir), ""
        except (OSError, subprocess.SubprocessError) as exc:
            if self._branches is not None or not self._why.startswith("GitHub"):
                log.warning("the open pull requests could not be read: %s", exc)
            self._branches, self._why = None, f"GitHub does not say how many it has open: {str(exc)[:200]}"

    def full(self, swarm: str, slot: str, lane: int | None, each: int | None, programs: set[str]) -> str:
        """Why the slot begins nothing new ("": it may). ``lane`` and ``each``:
        how many its lane and one agent may have open (None: no limit);
        ``programs``: those whose pull requests are this lane's too. A number
        that cannot be read holds it: a limit nobody checks is none."""
        if lane is None and each is None:
            return ""
        self._look()
        if self._branches is None:
            return self._why
        own = prefix(swarm, slot)
        mine = sum(b.startswith(own) for b in self._branches)
        if each is not None and mine >= each:
            return f"it has {mine} open pull requests, its limit is {each}"
        names = {f"program/{p}" for p in programs}
        all_ = sum(b.startswith(f"axor/{swarm}/{slot.split('/')[0]}/") or b in names for b in self._branches)
        if lane is not None and all_ >= lane:
            return f"its lane has {all_} open pull requests, its limit is {lane}"
        return ""
