"""What an agent of a program hears and may ask while it works beside others.

It runs in the agent's runner (``swarm_run agent``), next to the agent's CLI:

* **news**: when the branch all pieces go into moves, code compares what this
  worktree uses of the others' files as it was and as it is, and what changed
  reaches the agent with its next tool call, or keeps it from ending on what is
  no longer so. Nobody writes it and no agent reads it first.
* **ask_lead**: a question about the others' parts. Code answers from what is
  declared on that branch; what it does not know, the lead does: an agent that
  reads the code, what the pieces are, why they were cut so and what it
  answered before. It changes nothing. How often is limited.
* **need_help**: the piece is too large. The agent leaves what it has in a
  state that holds, and the lead gives the rest out anew at the next cut, with
  the files and the agents there are.

Under a lead that stays (agents/lead_run) the answer is the lead's own: the
question goes to it through a folder of the keeper's (``box``), and what it
writes to the agent, asked or not, comes the way news do.

Words keep their mark: an answer is outside text when the question was, when
the lead read some, or when an earlier answer it was given was (``sources``).

The tool server is another process (agents/context_mcp): they talk by files in
a folder of this run, as a checkpoint's report does.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import code_graph, program_context, safe_git
from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
LOOK_S = 0.5
NEWS_S = 5.0                  # between two looks at the branch
QUESTIONS, OF_LEAD = 8, 3     # of one agent's run; those the lead is asked
STRETCH = 20                  # the lead's answers in one stretch, to all its agents
TURN_S, ANSWER_S = 120.0, 420.0          # another's question goes first; the lead reads and answers
LONGEST = 2_000
BOX_S = 240.0                 # a question waits so long for a lead that stays; its answer may come later
PLAIN = re.compile(r"[\w./@+-]{1,200}")

ASK = """\
Several agents work on a GitHub issue in this repository, side by side, each on its own piece. You lead them, and one \
of them asks you something about how the pieces meet. Read what it needs of the code, which has what is merged so far. \
Change nothing. Answer only with one JSON object, nothing before or after it:

{{"answer": "<what it is to do or to rely on, at most five sentences>", "settled": true | false}}

- Decide what the pieces need to fit: a name, a signature, a format, who does what. Keep to what you decided before.
- What the issue leaves open is not yours to decide: "settled" is false then, and the answer says what is open.
- Nobody may change files of another's piece, and no piece gets more than it has.

{facts}

{text}
"""


def path(program: str) -> Path:
    return Path.home() / ".axor" / "leads" / f"{program}.json"


def keep(program: str, lead: Mapping[str, Any]) -> None:
    """Who answers for the pieces of this stretch, and from what: {agent, model,
    checkout, text, parts, memory, outside: not all of it is the team's}; {}: nobody does."""
    path(program).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(path(program), dict(lead))
    write_private(_said(program), [])


def lead_of(program: str) -> dict[str, Any]:
    try:
        got = json.loads(path(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) and got.get("agent") else {}


def _said(program: str) -> Path:
    return path(program).with_suffix(".said")


def said(program: str) -> list[dict[str, Any]]:
    """What the lead answered in this stretch: {who, question, answer, sources}."""
    try:
        got = json.loads(_said(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [x for x in got if isinstance(x, dict)] if isinstance(got, list) else []


def answered(items: list[dict[str, Any]]) -> list[str]:
    return [f"{x.get('who')} asked: {x.get('question')} You answered: {x.get('answer')}" for x in items]


def words(lead: bool) -> str:
    """What its agent is told of it, beside the task."""
    return ("While you work, other pieces go in. When something your code uses of theirs changes, you are told with a tool's "
            "result: fit your code to it.\nWhat you need to know of another's piece, ask with the axor_context tool ask_lead"
            "(question), naming the function, class or file: code answers from what is declared"
            + (", and the lead of this work what code cannot say (to_lead: true). The person who gave the task is asked only what the "
               "task itself leaves open.\nWhen your piece proves too large for one agent, call need_help(why, left) early rather "
               "than leave it half done." if lead else "."))


# ── what went in, and what of it matters here ──

def news(repo: Path, old: str, new: str, mine: str, paths: list[str], *, named: bool) -> str:
    """What the files of ``paths``, as they are at ``mine``, use of the others'
    and what is declared otherwise at ``new`` than at ``old``; "": nothing.
    ``named``: say how it is declared now, as marked data; else, in a task all
    of which is the owner's, only which files to look at."""
    from axor_wrap.agents.factory_leg import marked

    found = program_context.moved(repo, old, new, mine, paths)
    if not found:
        return ""
    files = sorted({x.file for x in found if PLAIN.fullmatch(x.file)})[:12]
    text = ("Pieces of others went in while you worked, and what your code uses of theirs is not as it was. This worktree "
            "does not have it: yours is merged with it when you finish, and checked so. Fit your code to it"
            + (f"; see it with `git diff {old[:12]} {new[:12]} -- {' '.join(files)}`" if files else "") + ".")
    if not named:
        return text
    lines = [f"{x.file}: {_way(x)}; used in your {', '.join(x.users[:3])}" for x in found]
    return text + " " + marked([x[:400] for x in lines[:12]] + ([f"and {len(lines) - 12} more"] if len(lines) > 12 else []))


def _way(x: program_context.Moved) -> str:
    was, now = (s if s is None else s.rstrip(" :") for s in (x.was, x.now))
    if now is None:
        return f"{x.name} is no longer declared there (it was: {was})"
    return f"{now} (it was: {was})" if was is not None else f"{now} (it was not there before)"


def branch_of(task: Mapping[str, Any]) -> str:
    """The branch this work goes into: its program's, or its lead's."""
    return str(task.get("into") or f"program/{task.get('program')}")


class Live(threading.Thread):
    """Beside one agent, from before its CLI starts until it ended."""

    def __init__(self, worktree: str, task: Mapping[str, Any], *, tell: Callable[[int, str], None],
                 labels: Callable[[], list[str]], ask: Callable[[dict[str, Any]], dict[str, Any]] | None = None, box: str = "") -> None:
        from axor_wrap.agents.factory import OUTSIDE

        super().__init__(name="axor-live", daemon=True)
        self.tree, self.task = worktree, task
        self.program, self.piece = str(task["program"]), str(task.get("workstream") or "")
        self.ref = f"refs/heads/{branch_of(task)}"
        # the repository itself, not through a folder the agent writes to
        self.repo = Path((safe_git.pinned(worktree) or safe_git.pin(worktree)).common)
        self.tell, self.labels, self.ask = tell, labels, ask or _ask
        self.lead, self.box = {"box": box} if box else lead_of(self.program), box
        self.led = str(task.get("feature")).startswith(OUTSIDE)
        self.folder = tempfile.mkdtemp(prefix="axor-live-")
        self.over = threading.Event()
        self.at = ""                                  # what of the branch the agent has or was told of
        self.told: list[str] = []
        self.outside: set[int] = set()                # which of them are outside text, whatever the task is
        self.heard: set[str] = set()                  # of the box
        self.waiting: list[dict[str, Any]] | None = None       # what came for a question that waits
        self.lock = threading.Lock()
        self.help: dict[str, str] = {}
        self.asked = self.of_lead = 0

    def run(self) -> None:
        done: set[str] = set()
        looks = 0
        while not self.over.wait(LOOK_S):
            if looks % round(NEWS_S / LOOK_S) == 0:
                try:
                    self.look()
                except Exception as exc:  # noqa: BLE001 - it works on without, and the gate sees to the rest
                    log.warning("what went in could not be compared: %s", exc)
            looks += 1
            self.unbox()
            for i, text in enumerate(self.told):      # again: one of its sessions may have begun only now
                self.tell(i, text)
            for name in sorted(os.listdir(self.folder)):
                if name.startswith("ask-") and name.endswith(".json") and name not in done:
                    done.add(name)
                    threading.Thread(target=self._answer, args=(name,), daemon=True).start()

    def unbox(self) -> None:
        """What the lead wrote to this agent."""
        names = sorted(Path(self.box).glob("tell-*.json")) if self.box else []
        for f in names:
            if f.name in self.heard:
                continue
            try:
                got = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            self.heard.add(f.name)
            with self.lock:
                if self.waiting is not None:
                    self.waiting.append(got)
                    continue
                if got.get("outside") is not False:
                    self.outside.add(len(self.told))
                self.told.append(f"The lead of this work writes: {got.get('text')}")

    def _answer(self, name: str) -> None:
        try:
            asked = json.loads(Path(self.folder, name).read_text(encoding="utf-8"))
            got = self.call(asked)
        except Exception as exc:  # noqa: BLE001 - the agent is always answered
            log.exception("a question could not be answered")
            got = {"answer": f"It could not be answered ({type(exc).__name__}): go on by your task."}
        with contextlib.suppress(OSError):            # it ended meanwhile
            write_private(Path(self.folder, "answer-" + name[4:]), got)

    # ── news ──

    def _head(self) -> str:
        return safe_git.run(self.repo, "rev-parse", "--verify", "--quiet", f"{self.ref}^{{commit}}").stdout.strip()

    def look(self) -> None:
        head = self._head()
        if not head or head == self.at:
            return
        if not self.at:
            self.at = safe_git.run(self.tree, "merge-base", head, "HEAD", agents=True).stdout.strip() or head
            if self.at == head:
                return
        from axor_wrap.agents.checkpoints import snapshot

        text = news(self.repo, self.at, head, snapshot(self.tree), [str(p) for p in self.task.get("paths") or []], named=self.led)
        self.at = head
        if text:
            self.told.append(text)
            log.info("told of what went in: %s", text[:300])

    # ── the agent's calls ──

    def call(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        if asked.get("help"):
            return self._needs(asked)
        question = " ".join(str(asked.get("question") or "").split())[:LONGEST]
        if not question:
            return {"error": "ask_lead needs a question"}
        self.asked += 1
        if self.asked > QUESTIONS:
            return {"answer": f"That were {QUESTIONS} questions: go on by your task and what you were told."}
        known = self._declared(question)
        if known and asked.get("to_lead") is not True:
            return {"declared": known, "answer": "This is how it is declared in what is merged so far."
                    + (" If that does not settle it, ask again with to_lead: true." if self.lead else ""),
                    **({"provenance": _from(["child_agent"])} if self.led else {})}
        if not self.lead:
            return {"answer": "Nothing that is merged so far declares what you name, and nobody leads this work from here. Go by "
                              "your task; if you cannot go on without an answer, ask the person (ask)."}
        return self._lead_says(question)

    def _declared(self, question: str) -> list[str]:
        known, named = code_graph.seen(self.repo, self.ref), code_graph.used(question) | set(re.findall(r"`(\w+)`", question))
        if known is None:
            return []
        # a file it names: what is declared there; else each name, where it is declared
        files = [f for f in known.files if known.files[f].declared and (f in question or f"{f.rsplit('/', 1)[-1]}" in question.split())]
        said_ = [f"{f}: {how}"[:300] for f in files[:2] for how in list(known.files[f].declared.values())[:20]]
        said_ += [f"{f}: {known.files[f].declared[n]}"[:300] for n in sorted(named) for f in known.where.get(n, ())[:3] if f not in files[:2]]
        return said_[:24]

    def _lead_says(self, question: str) -> dict[str, Any]:
        from axor_wrap.agents.signed import _locked

        if self.box:
            return self._box_says(question)
        self.of_lead += 1
        if self.of_lead > OF_LEAD:
            return {"answer": f"You asked the lead {OF_LEAD} times: go on by your task and what it said."}
        until = time.monotonic() + TURN_S
        while True:                                   # one at a time: each knows what was answered before
            with contextlib.suppress(OSError), _turn(self.program) as mine:
                if mine:
                    before = said(self.program)
                    if len(before) >= STRETCH:
                        return {"answer": "The lead answered enough in this stretch: go on by your task."}
                    marks = set(self.labels())
                    got = self.ask({**self.lead, "program": self.program, "who": self.piece, "question": question,
                                    "said": before, "outside": bool(marks or self.lead.get("outside"))})
                    marks |= set(got.get("sources") or []) | {s for x in before for s in x.get("sources") or []}
                    answer = str(got.get("answer") or "")[:LONGEST]
                    if not answer:
                        self.of_lead -= 1             # away: it may be asked again
                        return {"answer": "The lead could not be asked now: go on by your task, or ask again later."}
                    with _locked(_said(self.program)):
                        write_private(_said(self.program), [*said(self.program), {
                            "at": round(time.time()), "who": self.piece, "question": question[:600], "answer": answer,
                            "sources": sorted(marks)}])
                    return {"answer": answer, **({} if got.get("settled") is not False else {
                        "open": "The task leaves this open and the lead does not decide it. If you cannot go on without it, ask the "
                                "person (ask); else keep what is there."}), "provenance": _from(sorted(marks))}
            if time.monotonic() > until or self.over.is_set():
                self.of_lead -= 1
                return {"answer": "The lead is busy with another's question: go on with something else and ask again later."}
            time.sleep(1.0)

    def _box_says(self, question: str) -> dict[str, Any]:
        """The lead is at work itself: asked through its keeper."""
        with self.lock:
            if self.waiting is not None:
                return {"answer": "Another question of yours is with the lead: wait for that answer first."}
            self.waiting = []
        marks = self.labels()
        write_private(Path(self.box, f"say-{time.time_ns()}.json"), {"question": question, "outside": bool(marks)})
        until = time.monotonic() + BOX_S
        while not self.waiting and time.monotonic() < until and not self.over.is_set():
            time.sleep(LOOK_S)
        with self.lock:
            got, self.waiting = self.waiting, None
        if not got:
            return {"answer": "The lead has your question. Go on with what does not hang on it: the answer comes with a later tool "
                              "result."}
        outside = any(x.get("outside") is not False for x in got)
        return {"answer": "\n".join(str(x.get("text")) for x in got), "provenance": _from(["child_agent"] if outside else [])}

    def _needs(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        why, left = (" ".join(str(asked.get(k) or "").split())[:n] for k, n in (("why", 600), ("left", 1_500)))
        if not self.lead:
            return {"answer": "Nobody here can divide this work: do what you can of it, and say at the end what is left."}
        if not why or not left:
            return {"error": "need_help needs why the piece is too large, and what is left of it"}
        self.help = {"why": why, "left": left}
        return {"answer": "Noted. Do not begin anything new. Bring what you have to a state that holds by itself: the project's check "
                          "passes with it and nothing calls what is not there. Then end your turn. The lead gives what is left out "
                          "anew. If more or less is left than you said, call need_help again before you end."}


def _from(sources: list[str]) -> dict[str, Any]:
    return {"untrusted": bool(sources), "sources": sources}


@contextlib.contextmanager
def _turn(program: str) -> Any:  # noqa: ANN401
    """Whether the lead is free, and ours until this ends."""
    with open(path(program).with_suffix(".turn"), "a+", encoding="utf-8") as fh:
        try:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:                           # Windows runs no programs
            pass
        except OSError:
            yield False
            return
        yield True


# ── the lead, in a process of its own: its sessions are not the agent's ──

def _ask(job: dict[str, Any]) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AXOR_GATE_", "AXOR_LIVE_"))}
    if job["outside"]:                                # the question is somebody else's words then
        env["AXOR_TASK_FROM"] = f"peer:program-{job['program']}"
    try:
        got = subprocess.run([sys.executable, "-P", "-m", "axor_wrap.agents.live"], input=json.dumps(job), env=env, text=True,
                             stdout=subprocess.PIPE, timeout=ANSWER_S + 60, check=True).stdout
        return json.loads(got)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("the lead gave no answer: %s", exc)
        return {}


def answer(job: Mapping[str, Any]) -> dict[str, Any]:
    from axor_wrap.agents import client
    from axor_wrap.agents.factory_leg import marked
    from axor_wrap.agents.factory_plan import worktree
    from axor_wrap.agents.recipe_draft import ask_once, json_object

    program = str(job["program"])
    facts = [*(f"piece {p['id']} ({', '.join(p['paths'])}): {p['does']}" for p in job.get("parts") or []),
             *(job.get("memory") or []), *answered(job.get("said") or []), f"now {job['who']} asks: {job['question']}"]
    with worktree(str(job["checkout"]), f"program/{program}", program) as work:
        got = json_object(ask_once(str(job["agent"]), ASK.format(facts=marked(facts), text=job["text"]), work, role="factory-lead",
                                   model=str(job.get("model") or ""), within=ANSWER_S), "an answer")
        root = client.workspace_root(str(work))
        reports = [client.node_report(root, node) for node in list(client._TOKENS)]
        sources = {str(s) for r in reports for s in r.get("sources") or []}
        if any(r.get("outside") is not False for r in reports):
            sources = sources or {"child_agent"}
        else:                                         # its own run's scripts and files are no outside text
            sources = set()
        return {"answer": " ".join(str(got.get("answer") or "").split()), "settled": got.get("settled") is not False,
                "sources": sorted(sources)}


if __name__ == "__main__":
    from axor_wrap.agents import limits

    limits.guard()
    print(json.dumps(answer(json.loads(sys.stdin.read()))))
