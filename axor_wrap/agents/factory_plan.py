"""How an issue is worked on, decided by an agent that reads it and the code
first (agents/factory): one agent, a tree, or a swarm on parts that wait for
one another. Read-only, in Claude Code's sandbox, in a process of its own:
the issue is outside text.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.agents import checkpoints
from axor_wrap.agents.recipe_draft import DraftError, ask_once, forget_sessions_in, json_object

MAX_PARTS = 6
_ID = re.compile(r"[a-z][a-z0-9-]{0,30}")
TOGETHER = "together"

PROMPT = """\
A GitHub issue is to be worked on in this repository. Read it and the code it is about, \
then decide how. Change nothing and do not do the work. Answer only with one JSON object, \
nothing before or after it:

{{"way": "single" | "tree" | "swarm", "why": "<one short sentence for the owner>", \
"parts": [{{"id": "<short-name>", "does": "<what this part must do, with the names the parts share>", \
"paths": ["<file or glob>", ...], "after": ["<id>", ...], "route": [<gates>]}}, ...], \
"route": [<gates>]}}

- "single": one agent, nobody reviews it. A typo, a text, a small fix whose place is clear.
- "tree": one agent plans, builds, reviews and mends its own change. Most real work: one thing \
that touches several places, or needs thought first.
- "swarm" without parts: one agent writes, another reviews. Work where a mistake is dear: \
security, money, data that can be lost, a public interface.
- "swarm" with 2 to {most} parts: only when the work is too big for one agent to hold at once AND \
falls into parts with files of their own. Each part goes to its own agent, which sees no other's \
work until it is merged. Splitting costs several times more, and parts that share decisions fit \
badly, so when in doubt do not split. Put what others build on into a first part they all wait \
for. Parts that do not wait for each other must not share a file. "paths" are all the files the \
part may change, its tests too; new files are named as they will be.

Leave "parts" empty for everything else.

"route": 1 to 4 checkpoints the agent stops at while it works, in order; with parts, each part has its \
own and the outer one stays empty. A checkpoint says what must be true of the code there, never how to \
get there, and comes early enough that going back is cheap. For a bug: first a test that shows it, then \
the fix. For "single" one or two. A gate:
{{"id": "<short-name>", "goal": "<what must be so there>", \
"world": [{{"kind": "tests_pass"}} | {{"kind": "test_fails_at_base", "args": {{"test": "$out.<output>"}}}} | \
{{"kind": "file_exists", "args": {{"path": "<path>" or "$out.<output>"}}}}, ...], \
"outputs": [{{"name": "<name>", "kind": "test" | "file"}}], \
"questions": [{{"text": "<question>", "schema": "yesno" | "number" | "path", "expected": "<answer>"}}]}}
"world": tests_pass is the project's whole check. A test an agent has yet to write is an output: it names it.
A goal keeps to the issue's own words. Where the issue leaves something open, or the code and its docs \
say otherwise than you would guess, do not decide it in a goal: no formula, no value the issue does not give.
"questions": 0 to 2 a gate, put to a copy of the agent there; the agent never sees them. Each is about the \
point of the issue most easily misread at that gate (a limit, what must not change), has one exact answer \
that follows from the issue, and cannot be answered right by someone who only guesses. None is better than \
a doubtful one.

{text}
"""


CONFIRM = """\
Read the GitHub issue below and the code of this repository it is about, with its docs and tests. Change \
nothing. Then answer each question from what they say, not from what you would choose. Answer only with one \
JSON object, nothing before or after it: {{"answers": ["<answer to question 1>", ...]}}
An answer is only the value: yes or no, a number, a path. When the issue and the code do not settle it, or \
can be read two ways, answer "unsettled".

{questions}

{text}
"""


def confirmed(got: dict[str, Any], answer: Callable[[str], str]) -> dict[str, Any]:
    """Only questions a second reader, who does not see the answers, answers the
    same: a wrong expectation would send good work the wrong way. The others are
    points the issue leaves open (``unclear``), which its author is told of."""
    from axor_probe.expectation import ExpectationQuestion, matches, read_answer

    routes = [got["route"], *(p["route"] for p in got["parts"])]
    asked = [(g, q) for r in routes for g in r for q in g["questions"]]
    got["unclear"] = []
    if not asked:
        return got
    try:
        said = json_object(answer("\n".join(f"{i}. {q['text']}" for i, (_, q) in enumerate(asked, 1))), "answers")
        answers = said.get("answers") if isinstance(said.get("answers"), list) else []
    except (DraftError, OSError, ValueError):
        answers = []
    for i, (g, q) in enumerate(asked):
        want = ExpectationQuestion(q["id"], q["text"], q["schema"], q["expected"])
        given = str(answers[i]) if i < len(answers) else ""
        if not matches(read_answer(given, want), want):
            g["questions"] = [x for x in g["questions"] if x is not q]
            if given:
                got["unclear"].append(q["text"])
    return got


def read(answer: str) -> dict[str, Any]:
    """{way, why, parts: [{id, does, paths, after}]} from the agent's answer;
    parts that do not hold together are left out: it goes unsplit."""
    said = json_object(answer, "decision")
    if said.get("way") not in ("single", "tree", "swarm"):
        raise DraftError("the agent named no way to work")
    out = {"way": said["way"], "why": " ".join(str(said.get("why") or "").split())[:300], "parts": []}
    parts = said.get("parts") if isinstance(said.get("parts"), list) else []
    if out["way"] == "swarm" and holds(parts):
        out["parts"] = [{"id": p["id"], "does": " ".join(str(p.get("does") or "").split())[:800],
                         "paths": [q.strip() for q in p["paths"]], "after": list(p.get("after") or []),
                         "route": checkpoints.held(p.get("route"))}
                        for p in parts]
    out["route"] = [] if out["parts"] else checkpoints.held(said.get("route"))
    if out["way"] == "single":               # small: its code is looked at, nobody is asked
        out["route"] = [{**g, "questions": [], "ask": False} for g in out["route"]]
    return out


def holds(parts: list) -> bool:
    from graphlib import CycleError, TopologicalSorter

    if not 2 <= len(parts) <= MAX_PARTS or not all(
            isinstance(p, dict) and _ID.fullmatch(str(p.get("id"))) and p["id"] not in ("ship", TOGETHER)
            and isinstance(p.get("paths"), list) and p["paths"] and isinstance(p.get("after") or [], list)
            and all(isinstance(q, str) and q.strip() and not q.startswith("/") and ".." not in q.split("/")
                    for q in p["paths"]) for p in parts):
        return False
    after = {p["id"]: [str(a) for a in p.get("after") or []] for p in parts}
    if len(after) != len(parts) or any(a not in after for v in after.values() for a in v):
        return False
    try:
        list(TopologicalSorter(after).static_order())
    except CycleError:
        return False
    return True


def program(parts: list[dict]) -> dict[str, Any]:
    """The parts as a program's workstreams, and one after them all that sees
    to it that they fit."""
    return {"workstreams": {**{p["id"]: p["paths"] for p in parts}, TOGETHER: ["**"]},
            "after": {**{p["id"]: p["after"] for p in parts if p["after"]},
                      TOGETHER: [p["id"] for p in parts]}}


def words(parts: list[dict]) -> str:
    """The plan as every agent of it reads it."""
    return "\n".join([*(f"- {p['id']}: {p['does']}" for p in parts),
                      f"- {TOGETHER}: when all the others are in, see that they fit and do all the issue "
                      "asks; mend what does not, and add a test that uses them together"])


def decide(checkout: str, base: str, agent: str, text: str) -> dict[str, Any]:
    """Read in a worktree of ``base``, taken away after."""
    work = Path(tempfile.mkdtemp(prefix="axor-decide-"))
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", checkout, "worktree"]
    try:
        made = subprocess.run([*git, "add", "--quiet", "--detach", str(work), base],
                              capture_output=True, text=True, check=False)
        if made.returncode:
            raise DraftError(made.stderr.strip()[:200])
        got = read(ask_once(agent, PROMPT.format(most=MAX_PARTS, text=text), work, role="factory-plan"))
        return confirmed(got, lambda asked: ask_once(
            agent, CONFIRM.format(questions=asked, text=text), work, role="factory-confirm"))
    finally:
        subprocess.run([*git, "remove", "--force", str(work)], capture_output=True, check=False)
        shutil.rmtree(work, ignore_errors=True)
        forget_sessions_in(work)


class Deciding:
    """The decision in a process of its own: ``poll`` and then ``result``."""

    def __init__(self, checkout: str, base: str, agent: str, text: str, log: Path) -> None:
        self._out = tempfile.TemporaryFile()
        with open(log, "ab") as err:
            self._proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "axor_wrap.agents.factory_plan", checkout, base, agent],
                stdin=subprocess.PIPE, stdout=self._out, stderr=err,
                env={**os.environ, "AXOR_SANDBOX": "1"}, start_new_session=True)
        self._proc.stdin.write(text.encode())
        self._proc.stdin.close()
        self.poll: Callable[[], int | None] = self._proc.poll

    def result(self) -> dict[str, Any] | None:
        """None: it could not decide (its log says why)."""
        self._out.seek(0)
        try:
            return json.loads(self._out.read()) if self._proc.returncode == 0 else None
        except ValueError:
            return None


if __name__ == "__main__":
    print(json.dumps(decide(*sys.argv[1:4], sys.stdin.read())))
