"""The questions of a swarm's checkpoints, put to copies of its agents (the
core plan's C3 and C5).

A question has one exact answer that follows from the task, and a schema: yes
or no, a number, a path. The keeper (agents/lead_run) asks them at two moments:

* when a piece is done, before it goes in: those about what its files declare,
  and those about what nobody's files declare yet (``asks.json`` in its box,
  which the keeper may add to while it works);
* when a checkpoint is reached: that checkpoint's, of every agent at work and
  of every lead (``probe-<id>.json`` in its box, answered as
  ``probed-<id>.json``).

Beside each agent, in its own process, :class:`Answerer` asks a copy of its
session (``--fork-session``), never the session itself: the questions are in
no prompt, task or worktree, so an agent cannot learn the answers instead of
the task. Codex makes no copy of a session: it is asked only once its piece is
done, in that session, and an attempt after that starts a session of its own.

Answers are read by their schema (axor-probe), never graded by a model.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
LOOK_S = 0.5
ASK_S = 300.0                 # a copy answers within this
FORM = {"yesno": "yes or no", "number": "a number", "path": "a file path, path::test for a test", "enum": "one of: "}
ASKS = "asks.json"
NO_COPY = "Codex makes no copy of a session: it is asked when its piece is done"


def public(questions: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """What an agent's process is given of a question: never its answer."""
    return [{"key": str(q["key"]), "text": str(q["text"]), "schema": str(q.get("schema") or "yesno"),
             **({"choices": [str(c) for c in q["choices"]]} if q.get("choices") else {})} for q in questions]


def _expectation(q: Mapping[str, Any]) -> Any:  # noqa: ANN401
    from axor_probe.expectation import ExpectationQuestion

    schema = str(q.get("schema") or "yesno")
    return ExpectationQuestion(str(q["key"]), str(q["text"]), schema if schema in FORM else "yesno",
                               None if q.get("expected") is None else str(q["expected"]),
                               choices=tuple(str(c) for c in q.get("choices") or ()))


def text_of(questions: Iterable[Mapping[str, Any]]) -> str:
    """All of them in one asking."""
    return ("Use no tools; answer from what you know now, as things are now. Answer only with JSON: "
            '{"answers": [<one for each question, in order>]}, "" for what you do not know.\n'
            + "\n".join(f"{i}. {q['text']} ({_form(q)})" for i, q in enumerate(questions, 1)))


def _form(q: Mapping[str, Any]) -> str:
    schema = str(q.get("schema"))
    return FORM["enum"] + ", ".join(map(str, q.get("choices") or ())) if schema == "enum" else FORM.get(schema, FORM["yesno"])


def read(questions: list[Mapping[str, Any]], answer: str) -> dict[str, str | None]:
    """{key: the answer as its schema, None when it cannot be read as one}; {} when nothing was said."""
    from axor_probe.expectation import read_answer

    from axor_wrap.agents.recipe_draft import DraftError, json_object

    try:
        said = json_object(answer, "answers").get("answers")
    except DraftError:
        return {}
    said = said if isinstance(said, list) else []
    return {str(q["key"]): read_answer({"text": str(a)}, _expectation(q)) for q, a in zip(questions, said, strict=False)}


def ask(questions: list[Mapping[str, Any]], session: str, ask_copy: Callable[[str, str], str]) -> dict[str, str | None]:
    """What the copy of ``session`` answers."""
    if not questions:
        return {}
    return read(questions, ask_copy(session, text_of(questions)))


def right(q: Mapping[str, Any], said: str | None) -> bool:
    from axor_probe.expectation import matches

    return matches(said, _expectation(q))


def asks(box: str | Path) -> list[dict[str, str]]:
    """What the piece of ``box`` is asked when it is done."""
    try:
        got = json.loads((Path(box) / ASKS).read_text(encoding="utf-8")).get("asks")
    except (OSError, ValueError, AttributeError):
        return []
    return [q for q in got if isinstance(q, dict) and q.get("key") and q.get("text")] if isinstance(got, list) else []


def keep_asks(box: str | Path, questions: Iterable[Mapping[str, Any]]) -> None:
    """``questions`` are asked too, with those there already."""
    had = asks(box)
    more = [q for q in public(questions) if q["key"] not in {x["key"] for x in had}]
    if more or not (Path(box) / ASKS).exists():
        write_private(Path(box) / ASKS, {"asks": [*had, *more]})


class Answerer(threading.Thread):
    """Beside one agent: what the keeper asks of it, answered by a copy of its session."""

    def __init__(self, box: str, *, session: Callable[[], str], ask_copy: Callable[[str, str], str],
                 forks: bool) -> None:
        super().__init__(name="axor-probe", daemon=True)
        self.box, self.session, self.ask_copy, self.forks = Path(box), session, ask_copy, forks
        self.over = threading.Event()
        self.done: set[str] = set()

    def run(self) -> None:
        seen: dict[str, float] = {}
        while not self.over.wait(LOOK_S):
            for f in sorted(self.box.glob("probe-*.json")):
                if f.name in self.done:
                    continue
                # a session that is only beginning is waited for
                if self.forks and not self.session() and time.monotonic() - seen.setdefault(f.name, time.monotonic()) < ASK_S:
                    continue
                self.done.add(f.name)
                try:
                    self.answer(f)
                except Exception:  # noqa: BLE001 - an agent that cannot be asked works on
                    log.exception("a checkpoint's questions could not be asked")
                    write_private(self.box / f"probed-{f.name[6:]}", {"why": "it could not be asked"})

    def answer(self, f: Path) -> None:
        questions = json.loads(f.read_text(encoding="utf-8")).get("questions") or []
        session = self.session()
        if not self.forks:
            said: dict[str, Any] = {"why": NO_COPY}
        elif not session:
            said = {"why": "its session has not begun"}
        else:
            before = int(getattr(self.ask_copy, "tokens", 0))
            got = ask(questions, session, self.ask_copy)
            said = {"answers": got} if got else {"why": "its copy gave no answer that could be read"}
            said["tokens"] = int(getattr(self.ask_copy, "tokens", 0)) - before
        write_private(self.box / f"probed-{f.name[6:]}", said)
