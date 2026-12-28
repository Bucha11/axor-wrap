"""One runner for the steps of ``tools connect`` and ``tools disconnect``,
in a terminal and in the console's machine jobs (``tool_connect``,
``tool_disconnect``).

A step that changes the person's files or settings is asked first
(:meth:`Steps.ask`): in a terminal on the terminal unless ``--yes``; in a job
the console's confirm was the ask, so every step goes. What each step did is
kept as ``{what, done}`` (:meth:`Steps.done`, :meth:`Steps.not_done`), said
one line a step as it goes, and handed to ``on_step`` (the job's progress). A
step that cannot be done stops the run (:class:`StepFailed`, :meth:`failed`).
Something only the person can give (Orca's approval of the plugin) is
:meth:`ask_person`: a terminal says the command for it; a job stops there and
the console asks them.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

Ask = Callable[[str], bool]
Say = Callable[[str], None]

MAX_STEPS = 20
MAX_WORDS = 200


class StepFailed(Exception):
    """A step of connect or disconnect did not do what it should: said as it
    is. ``code``: the CLI's exit for it (1 failed, 2 refused as asked)."""

    def __init__(self, message: str, *, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def short(text: str, limit: int = MAX_WORDS) -> str:
    """One line of at most ``limit`` characters."""
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


class Steps:
    """``approve``: the fingerprint of Orca's plugin the person approved in
    the console (a job's ``approve``). ``stop_at_ask``: a run stops at what
    only the person can give (a job) instead of going on (a terminal)."""

    def __init__(self, ask: Ask, say: Say = print, *, on_step: Callable[[dict[str, Any]], None] | None = None,
                 approve: str = "", stop_at_ask: bool = False) -> None:
        self._ask = ask
        self._say = say
        self._on_step = on_step
        self.approve = approve
        self.stop_at_ask = stop_at_ask
        self.steps: list[dict[str, Any]] = []
        self.asked: dict[str, Any] | None = None
        self.why = ""

    def ask(self, question: str) -> bool:
        return bool(self._ask(question))

    def say(self, line: str) -> None:
        self._say(line)

    def step(self, what: str, done: bool) -> None:
        self._say(what)
        one = {"what": short(what), "done": bool(done)}
        self.steps.append(one)
        if self._on_step is not None:
            self._on_step(one)

    def done(self, what: str) -> None:
        self.step(what, True)

    def not_done(self, what: str) -> None:
        self.step(what, False)

    def failed(self, why: str) -> None:
        """The run stopped: why, in words."""
        self.why = short(why)
        self._say(f"stopped: {why}")

    def ask_person(self, kind: str, **what: str) -> None:
        self.asked = {"kind": kind, **what}

    @property
    def waiting(self) -> bool:
        """It stops here: the person must give what was asked first."""
        return self.asked is not None and self.stop_at_ask

    def result(self) -> list[dict[str, Any]]:
        """The steps, at most :data:`MAX_STEPS`: the first ones and the last."""
        if len(self.steps) <= MAX_STEPS:
            return list(self.steps)
        return [*self.steps[:MAX_STEPS - 1], self.steps[-1]]
