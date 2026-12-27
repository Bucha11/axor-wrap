"""How an issue is worked on, decided by an agent that reads it and the code
first (agents/factory): one agent, a tree or a swarm. Read-only, in Claude Code's sandbox, in a process of its own:
the issue is outside text.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from axor_wrap.agents import checkpoints, code_graph, safe_git
from axor_wrap.agents.factory_settings import WAYS
from axor_wrap.agents.recipe_draft import DraftError, ask_once, forget_sessions_in, json_object

_adding = threading.Lock()

PROMPT = """\
A GitHub issue is to be worked on in this repository. Read it and the code it is about, \
then decide how. Change nothing and do not do the work. Answer only with one JSON object, \
nothing before or after it:

{{"way": {ways}, "why": "<one short sentence for the owner>", "route": [<gates>]}}

Only the ways named above may be chosen.
- "single": one agent, nobody reviews it. A typo, a text, a small fix whose place is clear.
- "tree": one agent plans, builds, reviews and mends its own change. Most real work: one thing \
that touches several places, or needs thought first.
{swarm}

"route": 1 to 3 checkpoints, in order. A checkpoint says what must be true of the code there, never how to get \
there and never who does what. It comes early enough that going back is cheap. For a bug: first a test that \
shows it, then the fix.
For "single" one or two, for "tree" up to three: its agent stops at them while it works; the end needs none.
{swarm_route}A gate:
{{"id": "<short-name>", "goal": "<what must be so there>", \
"world": [{{"kind": "tests_pass"}} | {{"kind": "test_fails_at_base", "args": {{"test": "$out.<output>"}}}} | \
{{"kind": "file_exists", "args": {{"path": "<path>" or "$out.<output>"}}}}, ...], \
"outputs": [{{"name": "<name>", "kind": "test" | "file"}}], \
"questions": [{{"text": "<question>", "schema": "yesno" | "number" | "path", "expected": "<answer>"}}]}}
"world": tests_pass is the project's whole check. Two or three a gate: each may run it again. A test an agent has yet to write is an output: it names it.
A goal keeps to the issue's own words. Where the issue leaves something open, or the code and its docs \
say otherwise than you would guess, do not decide it in a goal: no formula, no value the issue does not give.
"questions": 0 to 2 a gate, put to copies of agents there; the agents \
never see them. Each is about the \
point of the issue most easily misread at that gate (a limit, what must not change), has one exact answer \
that follows from the issue, and cannot be answered right by someone who only guesses. None is better than \
a doubtful one.
{cut}
{text}
"""

_MANY = """Work of many separate places or several thousand lines; or work where a mistake is dear: security, money, data \
that can be lost, a public interface"""
_FIRST = """The first is reached soon and holds \
what the rest is built on or most easily gets wrong: the shared names and formats, one whole example of what will \
be done many times. The last is everything the issue asks."""
# (what it is, its checkpoints), by how a swarm works here
SWARM = {
    "led": (f"""- "swarm": one agent stays and leads: it cuts the work, starts others when it sees what is needed and tells them \
what it learns, and another reviews the whole at the end. {_MANY}; or work that cannot be cut yet, because what the \
later parts are hangs on what the first ones find.""",
            f"""For "swarm" one to three, without questions: they are looked at when its lead says that all is done. {_FIRST} """),
    "cut": (f"""- "swarm": agents work side by side from checkpoint to checkpoint, and another reviews the whole at the end. \
{_MANY}.""",
            f"""For "swarm" two, three only when the work really has three stages: all its agents meet there, their work is put \
together and checked, and only then the way to the next is cut into pieces. {_FIRST} """)}

# whoever has read the code for the way cuts it too: another would read it all again
PIECES = """
For "swarm" the answer has one more key, "cut": the work of the first stretch in pieces done at the same time, \
{{"parts": [{{"id": "<short-name>", "does": "<what this piece must do>", "paths": ["<file or glob>", ...]}}, ...], \
"outputs": {{"<output of a gate>": "<its path, and ::test where the runner names tests so>", ...}}, \
"left": "<what of the issue is still to do after this stretch; empty when nothing is>", "why": "<two sentences>"}}
{rules}"""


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
              noted: Callable[[list[tuple[str, Any, bool]]], None] = lambda _a: None,
              other: Callable[[], bool] = lambda: False) -> dict[str, Any]:
    """Only questions a second reader, who does not see the answers, answers the
    same: a wrong expectation would send good work the wrong way. The others are
    points the issue leaves open (``unclear``), which its author is told of.
    ``noted``: what both readers had right (agents/sources). ``other``: whether
    the second reader was another model than the first, asked once it answered.
    The same one reads the same thing wrong twice, so its word alone does not
    hold back work whose code passes (``sure``, agents/checkpoints)."""
    from axor_probe.expectation import ExpectationQuestion, matches, read_answer

    gates = got["route"]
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
    sure = {"sure": True} if good and other() else {}
    for g in gates:
        g["questions"] = [{**q, **sure} for q in g["questions"] if q["text"] in good]
    noted([(text, a, True) for text, a in good.items()])
    return got


def read(answer: str, ways: Sequence[str] = WAYS, most: int = 0, files: Sequence[str] = (),
         known: code_graph.Graph | None = None, led: bool = False) -> dict[str, Any]:
    """{way, why, route} from the agent's answer, and the first ``cut`` of a swarm that is not ``led``
    into ``most`` pieces over ``files`` (``known``: what uses what there); one that does not hold is left to the lead."""
    from axor_wrap.agents import factory_leg

    said = json_object(answer, "decision")
    if len(ways) == 1:                                # nothing to choose: only its checkpoints are asked for
        said["way"] = ways[0]
    if said.get("way") not in ways:
        raise DraftError("the agent named no way to work that is allowed here")
    route = checkpoints.held(said.get("route"))
    # small work is looked at and nobody is asked; one agent's copy is asked once, early, when a wrong idea
    # is cheap to mend: it costs the whole session's tokens
    asked = {"single": 0, "tree": 1, **({"swarm": 0} if led else {})}.get(said["way"], len(route))
    route = [g if i < asked else {**g, "questions": [], "ask": False} for i, g in enumerate(route)]
    got = {"way": said["way"], "why": " ".join(str(said.get("why") or "").split())[:300], "route": route}
    if most and said["way"] == "swarm" and not led:
        try:
            cut = factory_leg.cut(json.dumps(said.get("cut")), most, [o for g in route for o in g["outputs"]], files)
            factory_leg.apart(known, cut["parts"])
            got["cut"] = cut
        except DraftError as exc:
            print(f"the planner's pieces do not hold: {exc}", file=sys.stderr)
    return got


@contextmanager
def worktree(checkout: str, ref: str, program: str) -> Iterator[Path]:
    """``ref`` in a worktree of its own, taken away after. Named by the
    program: what was spent on it is counted by it (factory.spent)."""
    work = Path(tempfile.mkdtemp(prefix=f"axor-decide-{program}-"))
    try:
        with _adding:                                 # git reads the others' while it makes one
            made = safe_git.run(checkout, "worktree", "add", "--quiet", "--detach", str(work), ref)
        if made.returncode:
            raise DraftError(made.stderr.strip()[:200])
        safe_git.pin(work)                            # before an agent is in it
        yield work
    finally:
        safe_git.run(checkout, "worktree", "remove", "--force", str(work))
        shutil.rmtree(work, ignore_errors=True)
        safe_git.forget(work)
        forget_sessions_in(work)


def heard_outside(work: Path) -> bool:
    """Whether an agent this process asked in ``work`` read text from outside
    (a page): then its answer may be that text's. Not known is yes."""
    from axor_wrap.agents import client

    root = client.workspace_root(str(work))
    return any(client.node_report(root, node).get("outside") is not False for node in list(client._TOKENS))


def decide(job: Mapping[str, Any]) -> dict[str, Any]:
    """``job``: checkout, base, repo, program, agent, model, text, ways, swarm (led or cut), most (its
    agents), reader (who reads the issue a second time: another model where there is one)."""
    from axor_wrap.agents import client, factory_leg, sources

    repo = str(job["repo"])
    with worktree(str(job["checkout"]), str(job["base"]), str(job["program"])) as work:
        first = {"runtime": str(job["agent"]), "model": str(job.get("model") or "")}
        second = {"runtime": str((job.get("reader") or first)["runtime"]), "model": str((job.get("reader") or first).get("model") or "")}
        by = [second]

        def ask(prompt: str, role: str, who: dict[str, str] = first) -> str:
            return ask_once(who["runtime"], prompt, work, role=role, model=who["model"], within=factory_leg.LEAD_S,
                            task_from=factory_leg.whose(job))

        def reread(asked: str) -> str:
            prompt = CONFIRM.format(questions=asked, text=text)
            try:
                return ask(prompt, "factory-confirm", second)
            except (DraftError, OSError, ValueError) as exc:
                if second == first:
                    raise
                print(f"{second['runtime']} could not read the issue ({exc}): {first['runtime']} does", file=sys.stderr)
                by[0] = first
                return ask(prompt, "factory-confirm")

        def noted(answers: list[tuple[str, Any, bool]]) -> None:
            root = client.workspace_root(str(work))
            for node in list(client._TOKENS):
                calls = client.node_report(root, node).get("calls") or []
                sources.answered(repo, node, sources.reads(calls, str(work)), answers)

        ways = [w for w in WAYS if w in job["ways"]]
        text = "\n\n".join(x for x in (str(job["text"]), sources.words(repo)) if x)
        most = int(job["most"])
        led = job["swarm"] == "led"
        cuts, (what, gates) = "swarm" in ways and not led, SWARM[str(job["swarm"])] if "swarm" in ways else ("", "")
        known = code_graph.seen(work) if cuts else None
        pieces = "\n".join((PIECES.format(rules=factory_leg.RULES.format(most=most)), factory_leg.mapped(known, text))) \
            if cuts else ""
        got = read(ask(PROMPT.format(text=text, cut=pieces, swarm=what, swarm_route=gates, ways=" | ".join(f'"{w}"' for w in ways)), "factory-plan"),
                   ways, most, factory_leg.files_of(work), known, led)
        got = confirmed(got, reread, noted, lambda: by[0] != first)
        return {**got, "outside": heard_outside(work)}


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
