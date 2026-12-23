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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from axor_wrap.agents import checkpoints
from axor_wrap.agents.recipe_draft import DraftError, ask_once, forget_sessions_in, json_object

MAX_PARTS = 30
WAYS = ("single", "tree", "swarm")
_ID = re.compile(r"[a-z][a-z0-9-]{0,30}")
TOGETHER = "together"

PROMPT = """\
A GitHub issue is to be worked on in this repository. Read it and the code it is about, \
then decide how. Change nothing and do not do the work. Answer only with one JSON object, \
nothing before or after it:

{{"way": {ways}, "why": "<one short sentence for the owner>", \
"parts": [{{"id": "<short-name>", "does": "<what this part must do, with the names the parts share>", \
"paths": ["<file or glob>", ...], "after": ["<id>", ...], "route": [<gates>]}}, ...], \
"route": [<gates>], "shared": [<questions>]}}

Only the ways named above may be chosen.
- "single": one agent, nobody reviews it. A typo, a text, a small fix whose place is clear.
- "tree": one agent plans, builds, reviews and mends its own change. Most real work: one thing \
that touches several places, or needs thought first.
- "swarm" without parts: one agent writes, another reviews. Work where a mistake is dear: \
security, money, data that can be lost, a public interface.
- "swarm" with 2 to {most} parts: only work too big for one agent to hold at once, that falls into \
pieces done at the same time. That it could be cut is no reason: one agent wrote a library of six file formats, \
a query language and a command line, about a thousand lines, in 4 minutes; a swarm of five took 13 and \
seventeen times the tokens, and it was no better. So several thousand lines, or many separate places of a \
large codebase each to be understood by itself; when in doubt do not split. Up to \
{agents} agents take them side by side, each the next free one, and review each other. They do not talk: a \
part knows of another only what this plan says, and the code of those it comes "after". Cut it into as many pieces as there really are, each one thing that an \
agent does and tests in one sitting; three pieces that wait in a row are not a swarm. Few "after": put what \
others build on (types, an interface, a schema) into one small first part, so that the rest goes at once. \
Do not split what one agent does whole in one sitting, nor one decision into two parts: pieces that \
must agree on every detail come out worse than from one agent. Parts that do not wait for each other must \
not share a file. "paths" are all the files the \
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
"shared": only with parts: 0 to 2 such questions about what the whole issue asks, put to every part's agent.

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


def confirmed(got: dict[str, Any], answer: Callable[[str], str],
              noted: Callable[[list[tuple[str, Any, bool]]], None] = lambda _a: None) -> dict[str, Any]:
    """Only questions a second reader, who does not see the answers, answers the
    same: a wrong expectation would send good work the wrong way. The others are
    points the issue leaves open (``unclear``), which its author is told of.
    ``noted``: what both readers had right (agents/sources)."""
    from axor_probe.expectation import ExpectationQuestion, matches, read_answer

    gates = [g for r in (got["route"], *(p["route"] for p in got["parts"])) for g in r]
    asked: dict[str, dict] = {q["text"]: q for g in gates for q in g["questions"]}
    got["unclear"] = []
    if not asked:
        return got
    try:
        said = json_object(answer("\n".join(f"{i}. {t}" for i, t in enumerate(asked, 1))), "answers").get("answers")
        answers = said if isinstance(said, list) else []
    except (DraftError, OSError, ValueError):
        answers = []
    good = {}
    for i, (text, q) in enumerate(asked.items()):
        want = ExpectationQuestion(q["id"], text, q["schema"], q["expected"])
        given = str(answers[i]) if i < len(answers) else ""
        if matches(read_answer(given, want), want):
            good[text] = q["expected"]
        elif given:
            got["unclear"].append(text)
    for g in gates:
        g["questions"] = [q for q in g["questions"] if q["text"] in good]
    noted([(text, a, True) for text, a in good.items()])
    return got


def read(answer: str, ways: Sequence[str] = WAYS, most: int = MAX_PARTS) -> dict[str, Any]:
    """{way, why, parts: [{id, does, paths, after, route}], route} from the
    agent's answer; parts that do not hold together are left out: it goes unsplit."""
    said = json_object(answer, "decision")
    if said.get("way") not in ways:
        raise DraftError("the agent named no way to work that is allowed here")
    out = {"way": said["way"], "why": " ".join(str(said.get("why") or "").split())[:300], "parts": []}
    parts = said.get("parts") if isinstance(said.get("parts"), list) else []
    if out["way"] == "swarm" and holds(parts, most):
        shared = said.get("shared") if isinstance(said.get("shared"), list) else []
        out["parts"] = [{"id": p["id"], "does": " ".join(str(p.get("does") or "").split())[:800],
                         "paths": [q.strip() for q in p["paths"]], "after": list(p.get("after") or []),
                         "route": _with(checkpoints.held(p.get("route")), shared)} for p in parts]
    out["route"] = [] if out["parts"] else checkpoints.held(said.get("route"))
    if out["way"] == "single":               # small: its code is looked at, nobody is asked
        out["route"] = [{**g, "questions": [], "ask": False} for g in out["route"]]
    return out


def _with(route: list[dict], shared: list) -> list[dict]:
    """The questions about the whole issue, at a part's first gate: agents of
    several parts answer the same one, so what misled them can be told."""
    if not route or not shared:
        return route
    first = {**route[0], "questions": [*shared[:2], *route[0]["questions"]]}
    return checkpoints.held([first, *route[1:]]) or route


# where the one that puts the parts together stops: it has no gate from the reader of the issue
WHOLE = [{"id": "whole", "goal": "All the parts are in, they fit, a test uses them together, and everything the issue "
          "asks is there.", "world": [{"kind": "tests_pass", "args": {}}], "outputs": [], "questions": []}]


def holds(parts: list, most: int = MAX_PARTS) -> bool:
    from graphlib import CycleError, TopologicalSorter

    if not 2 <= len(parts) <= most or not all(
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


def words(parts: list[dict], room: int = 13_500) -> str:
    """The plan as every agent of it reads it: no part is left out of it."""
    each = room // (len(parts) + 1) - 40
    return "\n".join([*(f"- {p['id']}: {p['does'][:each]}" for p in parts),
                      f"- {TOGETHER}: when all the others are in, see that they fit and do all the issue "
                      "asks; mend what does not, and add a test that uses them together"])


def decide(job: Mapping[str, Any]) -> dict[str, Any]:
    """``job``: checkout, base, repo, program, agent, model, text, ways, parts.
    Read in a worktree of ``base``, taken away after."""
    from axor_wrap.agents import client, sources

    checkout, repo = str(job["checkout"]), str(job["repo"])
    # named by the program: what was spent on it is counted by it (factory.spent)
    work = Path(tempfile.mkdtemp(prefix=f"axor-decide-{job['program']}-"))
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", checkout, "worktree"]

    def ask(prompt: str, role: str) -> str:
        return ask_once(str(job["agent"]), prompt, work, role=role, model=str(job.get("model") or ""))

    def noted(answers: list[tuple[str, Any, bool]]) -> None:
        root = client.workspace_root(str(work))
        for node in list(client._TOKENS):
            calls = client.node_report(root, node).get("calls") or []
            sources.answered(repo, node, sources.reads(calls, str(work)), answers)

    try:
        made = subprocess.run([*git, "add", "--quiet", "--detach", str(work), str(job["base"])],
                              capture_output=True, text=True, check=False)
        if made.returncode:
            raise DraftError(made.stderr.strip()[:200])
        ways = [w for w in WAYS if w in job["ways"]]
        text = "\n\n".join(x for x in (str(job["text"]), sources.words(repo)) if x)
        got = read(ask(PROMPT.format(most=job["parts"], agents=job.get("agents", 5), text=text, ways=" | ".join(f'"{w}"' for w in ways)),
                       "factory-plan"), ways, int(job["parts"]))
        return confirmed(got, lambda asked: ask(CONFIRM.format(questions=asked, text=text), "factory-confirm"), noted)
    finally:
        subprocess.run([*git, "remove", "--force", str(work)], capture_output=True, check=False)
        shutil.rmtree(work, ignore_errors=True)
        forget_sessions_in(work)


class Deciding:
    """The decision in a process of its own: ``poll`` and then ``result``."""

    def __init__(self, job: Mapping[str, Any], log: Path, module: str = "factory_plan") -> None:
        self._out = tempfile.TemporaryFile()
        with open(log, "ab") as err:
            self._proc = subprocess.Popen(
                [sys.executable, "-P", "-m", f"axor_wrap.agents.{module}"],
                stdin=subprocess.PIPE, stdout=self._out, stderr=err,
                env={**os.environ, "AXOR_SANDBOX": "1", "AXOR_SLOT": "factory"}, start_new_session=True)
        self._proc.stdin.write(json.dumps(job).encode())
        self._proc.stdin.close()
        self.poll: Callable[[], int | None] = self._proc.poll
        self.pid, self.kill = self._proc.pid, self._proc.kill

    def result(self) -> dict[str, Any] | None:
        """None: it could not decide (its log says why)."""
        self._out.seek(0)
        try:
            return json.loads(self._out.read()) if self._proc.returncode == 0 else None
        except ValueError:
            return None


if __name__ == "__main__":
    print(json.dumps(decide(json.loads(sys.stdin.read()))))
