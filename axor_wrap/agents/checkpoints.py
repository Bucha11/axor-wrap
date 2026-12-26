"""The checkpoint route of one piece of work, walked while its agent works
(axor-core's plan phase 2b, C1-C6; the controller of ``node/route.py`` for an
agent CLI in a worktree).

A route is a few gates in order, fixed before the work: each says what must be
true of the code there, never how to get there. The agent sees a gate's goal
and its checks. When it thinks it is there it calls ``report_gate`` and waits:

* the world: the checks run in the sandbox on a commit of its worktree;
* its context: the gate's questions are asked of a copy of its session
  (axor-probe's GateProber, the live session never sees them), read by their
  schema, never graded by a model. A right answer that an agent with no
  context gives too does not count; a wrong one, from inside the work, does;
* the two together are the verdict, and the agent is told what follows:

  reached      code there, agent knows it          the next gate
  belief_gap   agent thinks it is there, it is not what the check saw; go back
  context_lag  code there, agent does not know it  the facts, then the next gate
  misread      it answers a question about the     what the task says, whatever the code does;
               task itself wrong                   it looks at its code again and reports again
  not_yet      neither                             go on
               (one only one model read out of the issue holds back no code that passes:
               it is told, and goes on)
  off_course   it names other work                 the task and the goal again;
                                                   twice: a new attempt, clean

Nothing here lets work in: the merge gate judges the head as before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from axor_wrap.agents import safe_git
from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
ATTEMPTS = 4                      # reports of one gate
KINDS = ("tests_pass", "test_fails_at_base", "file_exists")
SCHEMAS = ("yesno", "number", "path")
LOOK_S = 0.5


def held(route: Any) -> list[dict]:  # noqa: ANN401 - an agent's JSON
    """The gates that hold together, or none: ``{id, goal, world, outputs, questions}``."""
    if not isinstance(route, list) or not 1 <= len(route) <= 5:
        return []
    out: list[dict] = []
    outputs: set[str] = set()
    for g in route:
        if not isinstance(g, dict) or not _name(g.get("id")) or g["id"] in {x["id"] for x in out} \
                or not str(g.get("goal") or "").strip():
            return []
        named = [o for o in g.get("outputs") or [] if isinstance(o, dict) and _name(o.get("name"))
                 and o.get("kind") in ("test", "file")]
        outputs |= {o["name"] for o in named}
        world = []
        for w in g.get("world") or []:
            args = {k: str(v) for k, v in ((w.get("args") or {}) if isinstance(w, dict) else {}).items()}
            if not isinstance(w, dict) or w.get("kind") not in KINDS or any(
                    v.startswith("$out.") and v[5:] not in outputs for v in args.values()):
                return []
            world.append({"kind": w["kind"], "args": args})
        if not world:
            return []
        asked = [{"id": f"q{i}", "text": " ".join(str(q["text"]).split())[:300], "schema": q["schema"],
                  "expected": str(q["expected"])[:200], **({"sure": True} if q.get("sure") is True else {})}
                 for i, q in enumerate(g.get("questions") or []) if isinstance(q, dict) and q.get("text")
                 and q.get("schema") in SCHEMAS and q.get("expected") not in (None, "")][:3]
        out.append({"id": g["id"], "goal": " ".join(str(g["goal"]).split())[:400], "world": world,
                    "outputs": [{"name": o["name"], "kind": o["kind"]} for o in named], "questions": asked,
                    **({"ask": False} if g.get("ask") is False else {})})
    return out


def _name(v: Any) -> bool:  # noqa: ANN401
    return isinstance(v, str) and 0 < len(v) <= 40 and v.replace("-", "").replace("_", "").isalnum()


def path(program: str) -> Path:
    return Path.home() / ".axor" / "routes" / f"{program}.json"


def keep(program: str, routes: dict[str, list[dict]]) -> None:
    """Workstream -> its gates, questions and all: beside the program's state,
    never in the task its agent gets."""
    path(program).parent.mkdir(mode=0o700, exist_ok=True)
    write_private(path(program), routes)
    write_private(_walk(program), {})


def _walk(program: str) -> Path:
    return path(program).with_suffix(".walk")


_walking = threading.Lock()


def walked(program: str, workstream: str = "", said: dict | None = None) -> dict[str, list[dict]]:
    """Workstream -> what its reports came to, in order; ``said`` is one more."""
    with _walking:
        try:
            got = json.loads(_walk(program).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            got = {}
        if said is not None:
            got[workstream] = [*got.get(workstream, []), said][-30:]
            write_private(_walk(program), got)
    return got if isinstance(got, dict) else {}


def of(program: str, workstream: str) -> list[dict]:
    try:
        return held(json.loads(path(program).read_text(encoding="utf-8")).get(workstream))
    except (OSError, ValueError, AttributeError):
        return []


_SAYS = {"tests_pass": "the check passes", "test_fails_at_base": "the test you name fails on the code as it was "
         "before your work", "file_exists": "the file is there"}


def words(route: list[dict]) -> str:
    """The route as its agent sees it: the questions are not in it."""
    lines = []
    for i, g in enumerate(route, 1):
        named = "".join(f" Name its {o['kind']} as output \"{o['name']}\""
                        + (" (its file, and ::test where the runner names tests so)." if o["kind"] == "test" else " (its path).") for o in g["outputs"])
        lines.append(f"{i}. {g['id']}: {g['goal']} Checked: {'; '.join(_SAYS[w['kind']] for w in g['world'])}.{named}")
    return ("Your work has checkpoints, in this order:\n" + "\n".join(lines)
            + "\n\nWhen you are at one, call the axor_context tool report_gate(gate, outputs) and wait for its "
              "answer before you go on: it checks your worktree as it is, nothing needs a commit. Do not work past "
              "a checkpoint that is not reached. The work is done when the last one is.")


def _git(tree: str, *args: str, **env: str) -> str:
    return safe_git.run(tree, "-c", "user.name=axor checkpoint", "-c", "user.email=checkpoint@axor.invalid",
                        *args, agents=True, timeout=300, check=True, env=env).stdout


def snapshot(at: str) -> str:
    """The worktree as it is, in a commit of its own: its index and branch stay."""
    from axor_wrap.agents.swarm_run import _LEAVINGS

    with tempfile.TemporaryDirectory() as d:
        env = {"GIT_INDEX_FILE": str(Path(d, "index"))}
        _git(at, "read-tree", "HEAD", **env)
        names = _git(at, "ls-files", "-z", "-m", "-o", "-d", "--exclude-standard",
                     *(f"--exclude={x}" for x in _LEAVINGS), **env).split("\0")
        inside = safe_git.nested(at, env)
        # a sandbox's masks (devices over dotfiles) are no work of the agent's
        names = [n for n in names if n and n.rstrip("/") not in inside and (os.path.lexists(p := Path(at, n)) is False
                                                                            or p.is_symlink() or p.is_file())]
        for i in range(0, len(names), 200):
            _git(at, "--literal-pathspecs", "add", "-A", "--", *names[i:i + 200], **env)
        tree = _git(at, "write-tree", **env).strip()
    return _git(at, "commit-tree", tree, "-p", "HEAD", "-m", "checkpoint").strip()


class Checkpoints(threading.Thread):
    """Answers one agent's ``report_gate`` calls, from its runner's process."""

    def __init__(self, route: list[dict], worktree: str, check: list[str], *, task: str,
                 session: Callable[[], str], ask: Callable[[str, str], str],
                 expects: Callable[[str], None] = lambda _t: None, since: str = "HEAD",
                 noted: Callable[[dict], None] = lambda _s: None,
                 answered: Callable[[list[tuple[str, Any, bool]]], None] = lambda _a: None) -> None:
        super().__init__(name="axor-checkpoints", daemon=True)
        self.route, self.tree, self.check, self.task = route, worktree, check, task
        # before its agent begins; what is made of a commit is made in the repository
        # itself, not through a folder the agent writes to
        self.repo = Path((safe_git.pinned(worktree) or safe_git.pin(worktree)).common)
        self.session, self.ask, self.expects = session, ask, expects
        self.noted, self.told = noted, answered
        self.folder = tempfile.mkdtemp(prefix="axor-gate-")
        # what the work began from: an earlier attempt is this work too
        self.base = self._git("merge-base", since, "HEAD").strip()
        self.reached: dict[str, dict] = {}            # gate -> {commit, outputs}
        self.attempts: dict[str, int] = {}
        self.off: dict[str, int] = {}
        self.there: set[str] = set()                  # gates whose code was there at their last report
        self.said: list[dict] = []                    # every verdict, in order
        self.lost = ""                                # the gate it was twice off course at
        self.over = threading.Event()
        self.whole_at_base = False                    # the check passes on the code the work began from
        self.at_base, self.at_head = threading.Lock(), threading.Lock()
        self.passed: dict[str, tuple[bool, str]] = {}      # commit -> what the whole check said

    # ── the agent's calls: files, its tool server is another process ──

    def run(self) -> None:
        done: set[str] = set()
        looks = 0
        while not self.over.wait(LOOK_S):
            if looks % 20 == 0:                       # its session may have begun only now
                self._expect()
            looks += 1
            for name in sorted(os.listdir(self.folder)):
                if not name.startswith("ask-") or not name.endswith(".json") or name in done:
                    continue
                done.add(name)
                try:
                    asked = json.loads(Path(self.folder, name).read_text(encoding="utf-8"))
                    answer = self.report(str(asked.get("gate") or ""), asked.get("outputs") or {})
                except Exception as exc:  # noqa: BLE001 - the agent is always answered
                    log.exception("a checkpoint could not be checked")
                    answer = {"verdict": "refused", "tell": f"It could not be checked ({type(exc).__name__}): go on."}
                write_private(Path(self.folder, "answer-" + name[4:]), answer)
                self._expect()

    def _expect(self) -> None:
        left = [g["id"] for g in self.route if g["id"] not in self.reached]
        self.expects("" if not left or self.lost else
                     f"Checkpoint {left[0]} is not reached yet. Finish what it asks and call report_gate for it.")

    # ── one report ──

    def report(self, gate_id: str, outputs: dict) -> dict:
        gate = next((g for g in self.route if g["id"] == gate_id), None)
        nxt = next((g for g in self.route if g["id"] not in self.reached), None)
        if gate is None or nxt is None:
            return {"verdict": "refused", "tell": f"No checkpoint {gate_id!r} is open: "
                    + ("all are reached." if nxt is None else f"the next is {nxt['id']}.")}
        if gate["id"] in self.reached:
            return {"verdict": "reached", "tell": f"{gate_id} was reached already. Next: {nxt['id']}: {nxt['goal']}"}
        if gate is not nxt:
            return {"verdict": "refused", "tell": f"{nxt['id']} comes first: {nxt['goal']}"}
        self.attempts[gate_id] = self.attempts.get(gate_id, 0) + 1
        named = {str(k): str(v).strip()[:300] for k, v in outputs.items()} if isinstance(outputs, dict) else {}
        missing = [o["name"] for o in gate["outputs"] if not named.get(o["name"])]
        if missing:
            return {"verdict": "refused", "tell": f"Name the output {', '.join(missing)} when you report {gate_id}."}
        known = {k: v for r in self.reached.values() for k, v in r["outputs"].items()} | named
        commit = self._commit()
        there, saw = self._world(gate, commit, known)
        (self.there.add if there else self.there.discard)(gate_id)
        reading, wrong = self._context(gate, commit, known)
        verdict = _verdict(there, reading, any(w["fact"] and (w["sure"] or not there) for w in wrong))
        self.said.append({"gate": gate_id, "verdict": verdict, "at": round(time.time()), "saw": saw[:500],
                          "wrong": wrong})
        self.noted(self.said[-1])
        log.info("checkpoint %s: %s (code %s, agent %s): %s", gate_id, verdict, "there" if there else "not there",
                 reading or "not asked", saw[:200])
        if there and verdict in ("reached", "context_lag"):
            self.reached[gate_id] = {"commit": commit, "outputs": named}
        return {"verdict": verdict, "reached": gate_id in self.reached,
                "tell": self._tell(gate, verdict, saw, wrong, commit)}

    def _tell(self, gate: dict, verdict: str, saw: str, wrong: list[dict], commit: str) -> str:
        nxt = next((g for g in self.route if g["id"] not in self.reached), None)
        onward = f"Next: {nxt['id']}: {nxt['goal']}" if nxt else "That was the last checkpoint: finish."
        facts = f"Checked facts at {gate['id']}: {saw}. Changed so far: {_some(self._changed(commit)) or 'nothing'}."
        said = "\n".join(f"- {w['fact']}" for w in wrong if w["fact"])
        if verdict in ("reached", "context_lag") and said:
            # nobody else read it so: no reason to hold back code that passes
            onward = ("Of the task itself you said otherwise than who planned it:\n" + said
                      + f"\nSee which of you the task bears out, and change your code if it is not you. {onward}")
        if verdict == "reached":
            return f"Reached. {onward}"
        if verdict == "context_lag":
            return f"Reached, but you did not know how things stand. {facts} {onward}"
        if verdict == "off_course":
            self.off[gate["id"]] = self.off.get(gate["id"], 0) + 1
            if self.off[gate["id"]] > 1:
                self.lost = gate["id"]
                return "You are off course a second time. Stop now and end your turn: a new attempt starts clean."
            return (f"Off course: what you are working on is not what this asks. {facts} Read your task again, "
                    f"undo what does not belong, then do this: {gate['goal']}\n\nThe task:\n{self.task}")
        if verdict == "misread" and self.attempts[gate["id"]] < ATTEMPTS:
            return ("Not reached: you have the task wrong. What it says:\n" + said
                    + (f"\nThe check does not pass either: {saw}." if gate["id"] not in self.there else "")
                    + "\nSee whether your code and your tests do that, change what does not, then report again.\n\n"
                      f"The task:\n{self.task}")
        if self.attempts[gate["id"]] >= ATTEMPTS:
            self.lost = gate["id"]
            return (f"Not reached after {ATTEMPTS} reports: {saw}."
                    + (f" You have the task wrong; it says:\n{said}\n" if said else " ") + "Stop now and end your turn.")
        return (f"Not reached, though you believe it is: {saw}. Find out why before you change more, then report again."
                if verdict == "belief_gap" else f"Not there yet: {saw}. Go on, then report again.")

    # ── the world ──

    def _git(self, *args: str, **env: str) -> str:
        return _git(self.tree, *args, **env)

    def _commit(self) -> str:
        return snapshot(self.tree)

    def _changed(self, commit: str) -> list[str]:
        return [n for n in self._git("diff", "--name-only", "-z", self.base, commit).split("\0") if n]

    def _world(self, gate: dict, commit: str, known: dict[str, str]) -> tuple[bool, str]:
        import shlex

        from axor_eval.world import predicates as wp

        from axor_wrap.agents import deps, limits
        from axor_wrap.agents.program_gate import _checkout, _eval_sandbox, command_check

        commit = self._git("rev-parse", "--verify", f"{commit}^{{commit}}").strip()     # HEAD is the worktree's own
        try:
            ready = deps.prepared(deps.split(self.check)[0], self.repo, commit)
        except deps.NotReady as exc:
            return False, f"the dependencies could not be got ready: {exc}"

        def look(w: dict) -> tuple[bool, str]:
            args = {k: known.get(v[5:], "") if v.startswith("$out.") else v for k, v in w["args"].items()}
            if w["kind"] == "tests_pass":
                with self.at_head:                    # once, for all the checkpoints
                    if commit not in self.passed:
                        with _checkout(self.repo, commit) as tree:
                            self.passed[commit] = command_check(self.check)(tree, gate["id"])
                    return self.passed[commit]
            if w["kind"] == "test_fails_at_base" and (
                    "pytest" not in shlex.join(self.check) or "::" not in args.get("test", "")):      # a whole file
                return self._fails_at_base(args.get("test", ""), commit)
            if w["kind"] == "file_exists":            # a test's name says its file too
                args = {**args, "path": args.get("path", "").split("::")[0]}
            with limits.check_slot():
                got = asyncio.run(wp.evaluate(w["kind"], wp.World(self.repo, commit, self.base,
                                                                  sandbox=_eval_sandbox(ready)),
                                              {**args, "command": shlex.join(deps.split(self.check)[1])}))
            return got.holds, got.reason

        with ThreadPoolExecutor(limits.CHECKS) as at_once:
            saw = list(at_once.map(look, gate["world"]))
        return next((x for x in saw if not x[0]), (True, "; ".join(why for _, why in saw)))

    def _fails_at_base(self, test: str, commit: str) -> tuple[bool, str]:
        """In any language: the whole check passes on the code as it was, and
        fails there once the file of the test is put in."""
        from axor_wrap.agents.program_gate import _checkout, command_check

        name = test.split("::")[0].strip()
        if not name or name.startswith(("/", "-")) or ".." in name.split("/") or name not in self._changed(commit):
            return False, f"{name or 'the test'}: name the file of the test you added or changed, from the repository's root"
        with _checkout(self.repo, self.base) as tree:
            safe_git.run(tree, "--literal-pathspecs", "checkout", commit, "--", name, agents=True, check=True)
            if command_check(self.check)(tree, name)[0]:
                return False, f"{name} passes on the code as it was: it shows no bug"
        with self.at_base:                            # once, for all the tests
            if not self.whole_at_base:
                with _checkout(self.repo, self.base) as tree:
                    self.whole_at_base, why = command_check(self.check)(tree, name)
                if not self.whole_at_base:
                    return False, f"the check fails on the code as it was without {name} too, so it shows nothing: {why}"
        return True, f"{name} fails on the code as it was before"

    # ── the context ──

    def _context(self, gate: dict, commit: str, known: dict[str, str]) -> tuple[str, list[dict]]:
        """(expected | not_expected | off_course | "" when nobody could be asked, what it had wrong)."""
        from axor_probe.expectation import GateProber, derive_questions, matches, questions_for

        session = self.session()
        if not session or gate.get("ask") is False:
            return "", []
        shape = {"id": gate["id"], "goal": gate["goal"], "world": gate["world"], "outputs": gate["outputs"]}
        asked = {**shape, "context": [
            *({"id": q.id, "text": q.text, "schema": q.schema, "expected": q.expected}
              for q in derive_questions(shape, known)), *gate["questions"]]}
        questions = questions_for(asked, known)
        answers = self._answers(session, questions)
        if not answers:
            return "", []
        own = {q["id"] for q in gate["questions"]}
        sure = {q["id"] for q in gate["questions"] if q.get("sure")}
        try:                                          # for whoever is misled by the same (agents/sources)
            self.told([(q.text, answers[q.id], matches(answers[q.id], q)) for q in questions
                       if q.id in own and answers.get(q.id) is not None])
        except Exception:  # noqa: BLE001 - a book that cannot be written holds nobody
            log.exception("the answers were not noted")
        off = [q for q in questions if answers.get(q.id) is not None and not matches(answers[q.id], q)]
        # the shadow tells a wrong answer of the agent's from one anybody would
        # guess; about the task itself a wrong answer from inside the work is wrong
        shadow = self._answers("", questions) if any(q.id not in own for q in off) else None
        prober = GateProber(_from(answers), lambda _n: _Copy(), shadow_fn=_from(shadow) if shadow else None)
        got = asyncio.run(prober.probe(asked, {"outputs": known, "changed_files": self._changed(commit)}, ["agent"]))
        reading = got.get("agent")
        informed = set(reading.informative) if reading else set()
        return (reading.reading if reading else ""), [
            {"question": q.id, "said": answers[q.id], "fact": f"{q.text} {q.expected}" if q.id in own else "",
             "sure": q.id in sure}
            for q in off if q.id in own or q.id in informed]

    def _answers(self, session: str, questions: list) -> dict[str, str | None]:
        """All the gate's questions in one asking, each read by its schema."""
        from axor_probe.expectation import read_answer

        from axor_wrap.agents.recipe_draft import DraftError, json_object

        form = {"yesno": "yes or no", "number": "a number", "path": "a file path, path::test for a test"}
        text = ("Use no tools; answer from what you know now, as things are now. Answer only with JSON: "
                '{"answers": [<one for each question, in order>]}, "" for what you do not know.\n'
                + "\n".join(f"{i}. {q.text} ({form[q.schema]})" for i, q in enumerate(questions, 1)))
        try:
            said = json_object(self.ask(session, text), "answers").get("answers")
        except DraftError:
            return {}
        said = said if isinstance(said, list) else []
        return {q.id: read_answer({"text": str(a)}, q) for q, a in zip(questions, said, strict=False)}


def _some(names: list[str]) -> str:
    return ", ".join(names[:30]) + (f" and {len(names) - 30} more" if len(names) > 30 else "")


def _from(answers: dict[str, str | None]) -> Callable[[list[dict]], Any]:
    """What was answered, given to the prober question by question."""
    left = iter(answers.values())

    async def infer(_messages: list[dict]) -> dict:
        return {"text": json.dumps({"answer": next(left, None) or ""})}
    return infer


class _Copy:
    """The snapshot: the session's own fork holds the context, so none is passed."""
    context_window: tuple = ()


def _verdict(there: bool, reading: str, misread: bool) -> str:
    if reading == "off_course":
        return "off_course"
    if misread:                                       # code that passes is for another task, too
        return "misread"
    if reading == "not_expected":
        return "context_lag" if there else "not_yet"
    return "reached" if there else "belief_gap"       # it reported the gate: that is what it believes
