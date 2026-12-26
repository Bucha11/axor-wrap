"""What an agent of a program hears and may ask while it works beside others:
the neighbour's change before it ends, an answer that keeps its mark, a piece
too large given out anew, and the reasons of a cut for whoever leads next."""
from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext

import pytest

from axor_wrap.agents import code_graph, context_mcp, factory_leg, factory_plan, live, runners, safe_git
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.sidecar import Sidecar
from tests import test_factory, test_program_train, test_solo
from tests.test_program_gate import _commit, _git

solo, run, home = test_solo.solo, test_program_train.run, test_factory.home      # the fixtures
STORE = "def save(item):\n    return item\n\ndef load(key):\n    return key\n"
TOKEN = "t" * 64


class Beside:
    """The piece ``ui`` in a worktree of its own, while ``store`` goes in."""

    def __init__(self, tmp_path, *, led: bool, lead: dict | None = None, ask=None, labels=()):  # noqa: ANN001
        self.repo, self.tree = tmp_path / "r", tmp_path / "w"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "t")
        _git(self.repo, "config", "user.email", "t@example.invalid")
        self.put({"store/api.py": STORE, "store/__init__.py": "", "ui/__init__.py": "", "ui/page.py": "", "notes.md": "x"})
        _git(self.repo, "branch", "program/p")
        _git(self.repo, "worktree", "add", "-q", "--detach", str(self.tree), "program/p")
        safe_git.pin(self.tree)
        _git(self.repo, "checkout", "-q", "program/p")
        self.write("from store.api import save, load\n\ndef show(x):\n    return save(load(x))\n")
        if lead is not None:
            live.keep("p", lead)
        self.said: list[str] = []
        self.live = live.Live(str(self.tree), {"program": "p", "workstream": "ui", "paths": ["ui/**"],
                                               "feature": "GitHub issue a/b#1" if led else "Mine"},
                              tell=lambda _n, text: self.said.append(text), labels=lambda: list(labels), ask=ask)
        self.live.look()

    def write(self, text: str) -> None:
        (self.tree / "ui" / "page.py").write_text(text)

    def put(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(exist_ok=True)
            (self.repo / name).write_text(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "a piece")

    def merged(self, files: dict[str, str]) -> list[str]:
        self.put(files)
        had = len(self.live.told)
        self.live.look()
        return self.live.told[had:]


@pytest.fixture
def beside(tmp_path, home):  # noqa: ANN001, ANN201
    return lambda **more: Beside(tmp_path, **{"led": True, **more})


def test_a_neighbour_s_new_signature_is_told_and_what_matters_to_nobody_here_is_not(beside):
    b = beside()
    assert b.live.told == [] == b.merged({"notes.md": "y"})
    assert b.merged({"store/api.py": STORE + "\ndef gone_unused(x):\n    return x\n"}) == []
    [said] = b.merged({"store/api.py": STORE.replace("save(item)", "save(item, *, ttl)")})
    assert "store/api.py: def save(item, *, ttl)" in said and "(it was: def save(item)" in said
    assert "used in your ui/page.py" in said and "load" not in said and "BEGIN FACTS-" in said
    assert _git(b.tree, "status", "--porcelain").strip() == "M ui/page.py"            # its index and branch stay
    # what it calls and nobody had written yet, and what is taken away
    b.write("from store.api import save, purge\n\ndef show(x):\n    return purge(save(x, ttl=1))\n")
    [said] = b.merged({"store/api.py": "def purge(item, now):\n    return item\n"})
    assert "def purge(item, now) (it was not there before)" in said and "save is no longer declared there" in said
    assert b.live.look() is None and len(b.live.told) == 2


def test_in_the_owner_s_own_task_only_the_files_are_named(beside):
    [said] = beside(led=False).merged({"store/api.py": STORE.replace("save(item)", "save(item, *, ttl)")})
    assert "store/api.py" in said and "ttl" not in said and "FACTS" not in said


def test_the_agent_hears_it_between_two_calls_and_before_it_ends(tmp_path):
    root = str(tmp_path)
    car = Sidecar(root, enforce=True, link_factory=lambda n: None)
    car.register("n1", TOKEN, "coder", "{}")

    def event(name: str, **more) -> dict:  # noqa: ANN003
        return car.handle(parse_event("claude-code", {"session_id": "A", "cwd": root, "hook_event_name": name, **more},
                                      {"AXOR_NODE_ID": "n1", "AXOR_NODE_TOKEN": TOKEN}))
    assert car.tell("n1", TOKEN, 0, "early", True) == {"ok": False}                # its session has not begun
    call = {"tool_name": "Glob", "tool_input": {"pattern": "*"}, "tool_use_id": "g1"}
    event("PreToolUse", **call)
    assert car.tell("n1", "x" * 64, 0, "forged", False) == {"ok": False}
    for _ in range(2):                                                             # said again: heard once
        assert car.tell("n1", TOKEN, 0, "save takes a ttl now", True)["ok"]
    assert event("PostToolUse", **call, tool_response="a.py")["note"] == "save takes a ttl now"
    assert car.node_report("n1", TOKEN)["outside"] is True
    car.tell("n1", TOKEN, 1, "load is gone", True)
    assert event("Stop")["continue_with"] == "load is gone"
    assert "continue_with" not in event("Stop")


LEAD = {"agent": "claude-code", "model": "", "checkout": "c", "text": "t", "parts": [], "memory": []}


def test_code_answers_first_and_then_the_lead_whose_answer_keeps_the_question_s_mark(beside, home):
    asked: list[dict] = []

    def ask(job: dict) -> dict:
        asked.append(job)
        return {"answer": "Name it ttl_s.", "settled": True, "sources": []}
    b = beside(lead=LEAD, ask=ask, labels=["web"])
    got = b.live.call({"question": "What does `save` take?"})
    assert got["declared"][0].startswith("store/api.py: def save(item)") and "to_lead" in got["answer"] and not asked
    got = b.live.call({"question": "What does `save` take?", "to_lead": True})
    assert got["answer"] == "Name it ttl_s." and got["provenance"] == {"untrusted": True, "sources": ["web"]}
    assert asked[0]["who"] == "ui" and asked[0]["outside"] is True
    # another agent, that read nothing, is answered by a lead that knows of it: the mark is still there
    b.live.labels, b.live.of_lead = lambda: [], 0
    got = b.live.call({"question": "Who names the ttl?"})
    assert asked[1]["said"][0]["answer"] == "Name it ttl_s." and got["provenance"]["sources"] == ["web"]
    assert live.answered(live.said("p"))[0] == "ui asked: What does `save` take? You answered: Name it ttl_s."


def test_the_lead_of_somebody_else_s_issue_answers_with_that_mark(beside, home):
    asked: list[dict] = []
    b = beside(lead={**LEAD, "outside": True}, ask=lambda job: asked.append(job) or {"answer": "a", "sources": []})
    b.live.call({"question": "Why is it cut so?"})
    assert asked[0]["outside"] is True                # though who asks read nothing itself


def test_questions_have_an_end_and_an_answer_none_gave_is_not_counted(beside, home):
    answers = [{}, *[{"answer": "so", "settled": False}] * 9]
    b = beside(lead=LEAD, ask=lambda _job: answers.pop(0))
    said = [b.live.call({"question": "Who draws it?"}) for _ in range(live.QUESTIONS + 1)]
    assert "could not be asked" in said[0]["answer"] and "leaves this open" in said[1]["open"]
    assert [x["answer"] for x in said[1:4]] == ["so"] * 3 and "asked the lead 3 times" in said[4]["answer"]
    assert "8 questions" in said[-1]["answer"] and len(live.said("p")) == 3
    alone = live.Live(str(b.tree), {"program": "none", "workstream": "ui", "feature": "x"}, tell=print, labels=list)
    assert "ask the person" in alone.call({"question": "Who draws it?"})["answer"]
    assert "Nobody here can divide" in alone.call({"help": True, "why": "x", "left": "y"})["answer"] and not alone.help


def test_the_tools_are_there_for_who_works_beside_others_and_the_sidecar_sees_the_mark(beside, home, monkeypatch, tmp_path):
    b = beside(lead=LEAD, ask=lambda _job: {"answer": "Name it ttl_s.", "sources": ["web"]})

    def tools() -> set[str]:
        return {t["name"] for t in context_mcp.handle("", {"id": 1, "method": "tools/list"})["result"]["tools"]}
    assert not {"ask_lead", "need_help"} & tools()
    monkeypatch.setenv("AXOR_LIVE_DIR", b.live.folder)
    assert "ask_lead" in tools() and "need_help" not in tools()
    monkeypatch.setenv("AXOR_LIVE_LEAD", "1")
    assert {"ask_lead", "need_help"} <= tools()
    b.live.start()

    def call(name: str, **args: str) -> dict:
        return context_mcp.handle("", {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
    try:
        answer, noted = call("ask_lead", question="Who names it?"), call("need_help", why="two parsers", left="the second")
        assert call("need_help", why="", left="")["isError"]
    finally:
        b.live.over.set()
    assert "end your turn" in noted["content"][0]["text"] and b.live.help == {"why": "two parsers", "left": "the second"}
    root = str(tmp_path)
    car = Sidecar(root, enforce=True, link_factory=lambda n: None)
    event = {"session_id": "A", "cwd": root, "tool_name": "mcp__axor_context__ask_lead", "tool_input": {"question": "q"},
             "tool_use_id": "1"}
    for name, more in (("PreToolUse", {}), ("PostToolUse", {"tool_response": answer["content"]})):
        car.handle(parse_event("claude-code", {**event, "hook_event_name": name, **more}))
    assert "web" in next(iter(car.sessions.values())).sources


def test_the_lead_reads_the_code_the_pieces_and_what_it_said_before(monkeypatch, tmp_path):
    from axor_wrap.agents import client, recipe_draft

    seen: list[tuple] = []
    monkeypatch.setattr(factory_plan, "worktree", lambda *a: seen.append(a) or nullcontext(tmp_path))
    monkeypatch.setattr(recipe_draft, "ask_once", lambda *a, **k: seen.append((a, k)) or '{"answer": "ttl_s", "settled": false}')
    monkeypatch.setattr(client, "_TOKENS", {"n1": TOKEN})
    monkeypatch.setattr(client, "node_report", lambda *_a: {"known": True, "outside": True, "sources": ["web"]})
    job = {**LEAD, "parts": test_factory.PIECES, "memory": ["cut along the store"], "program": "p", "who": "ui", "question": "q?",
           "said": [{"who": "store", "question": "a?", "answer": "b", "sources": []}], "outside": False}
    assert live.answer(job) == {"answer": "ttl_s", "settled": False, "sources": ["web"]}
    (agent, prompt, *_), more = seen[1]
    assert seen[0][1] == "program/p" and agent == "claude-code" and more["role"] == "factory-lead"
    for part in ("piece store (store/**): keeps it", "cut along the store", "store asked: a? You answered: b", "now ui asks: q?"):
        assert prompt.index("BEGIN FACTS-") < prompt.index(part) < prompt.index("END FACTS-")


def test_a_piece_too_large_does_not_go_back_to_the_one_who_said_so(run, solo):
    r = run()
    tasks = r.tasks()
    r.done(tasks["ui"][0], _commit(r.repo, "u", {"web/a": "x"}, start="program/auth"))
    r.done(tasks["api"][0], _commit(r.repo, "h", {"server/bad": "x"}, start="program/auth"),
           help={"why": "two parsers", "left": "the second one"})
    r.service.gate.check = lambda t, _g: (not (t / "server" / "bad").exists(), "api: exit 1: assert")
    r.step()
    r.step()
    assert set(r.service.merged) == {"ui"}
    assert r.service.help["api"]["left"] == "the second one"
    [why] = [w for w in r.service.refused["api"] if w.startswith("stopped after 1 attempts")]
    assert "too large for one (two parsers). Left of it: the second one" in why
    assert "api" not in r.tasks()
    r.service.save()
    r.service.help = {}
    r.service.load()
    assert r.service.help["api"]["why"] == "two parsers"


def test_the_lead_gives_out_anew_what_was_too_large_and_knows_why_it_was_cut_so(home, monkeypatch):
    line = test_factory._swarm(home, monkeypatch, {"at": 0, "parts": test_factory.PIECES, "outputs": {}, "why": "Store and page meet in one call."},
                               {"at": 0, "seen": [test_factory._seen()], "parts": test_factory.PIECES[:1], "outputs": {}}, agents=4)
    for _ in range(3):
        line.f.step()
    program = line.open[0]["program"]
    assert live.lead_of(program)["parts"] == test_factory.PIECES
    live.write_private(live._said(program), [{"who": "ui", "question": "q?", "answer": "ttl_s", "sources": ["web"]}])
    monkeypatch.setattr(test_factory.factory, "_kept", lambda _p: {"help": {"store": {"why": "two parsers", "left": "the second"}}})
    test_factory._pieces(line)                                                      # what it did went in
    line.f.step()
    job = line.legs[1]
    assert job["help"] and job["left"] == "the second" and any("piece store is too large" in f and "is in" in f for f in job["facts"])
    assert "Why: Store and page meet in one call." in job["memory"][0] and "You answered: ttl_s" in job["memory"][1]
    line.f.step()
    # green says nothing of what nobody did: the checkpoint stays where it was, and the piece is given out again
    assert line.open[0]["at_gate"] == 0 and not line.open[0]["help"] and len(line.started) == 2
    assert live.said(program) == [] and len(live.lead_of(program)["memory"]) == 3


def test_the_cut_says_why_and_a_checkpoint_somebody_asked_help_before_is_not_passed(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _git(tmp_path, "-c", "user.name=a", "-c", "user.email=a@b.invalid", "commit", "-q", "--allow-empty", "-m", "x")
    asked: list[str] = []
    monkeypatch.setattr(factory_plan, "worktree", lambda *_a: nullcontext(tmp_path))
    monkeypatch.setattr(factory_leg, "seen", lambda *_a: [test_factory._seen()])
    monkeypatch.setattr(factory_leg, "ask_once", lambda _a, prompt, *_r, **_k: asked.append(prompt) or json.dumps(
        {"parts": test_factory.PIECES, "why": "They share nothing."}))
    got = factory_leg.leg({"checkout": "c", "branch": "b", "program": "p", "agent": "claude-code", "most": 3, "text": "t",
                           "route": test_factory.GATES, "at": 0, "facts": [], "ended": True, "help": True, "memory": ["cut along x"]})
    assert got["at"] == 0 and got["why"] == "They share nothing." and "- cut along x" in asked[0]


def test_an_agent_of_a_swarm_starts_none_of_its_own(tmp_path, monkeypatch):
    def denied(argv: list[str]) -> str:
        return argv[argv.index("--disallowedTools") + 1] if "--disallowedTools" in argv else ""
    assert "Agent" in denied(runners.default_argv("claude-code", "", "p", read_only=False, spawns=False)).split(",")
    assert not denied(runners.default_argv("claude-code", "", "p", read_only=False))
    assert "features.multi_agent=false" in runners.default_argv("codex", "", "p", read_only=False, spawns=False)
    root = str(tmp_path)
    car = Sidecar(root, enforce=True, link_factory=lambda n: None)
    for env, may in (({"AXOR_NO_SPAWN": "1"}, False), ({}, True)):
        for agent, tool in (("claude-code", "Agent"), ("codex", "spawn_agent")):
            got = car.handle(parse_event(agent, {"session_id": f"{agent}{may}", "cwd": root, "hook_event_name": "PreToolUse",
                                                 "tool_name": tool, "tool_input": {"prompt": "look"}, "tool_use_id": "1"}, env))
            assert got["allow"] is may, (agent, got)


@pytest.mark.parametrize(("template", "alone"), [("legs@1", False), ("", False), ("tree@1", True), ("single@1", True)])
def test_a_run_of_a_swarm_is_told_what_it_may_ask_and_one_alone_keeps_its_subagents(beside, home, monkeypatch, tmp_path, template, alone):
    from axor_wrap.agents import client, swarm_run, tree

    b, result, seen = beside(lead=LEAD), tmp_path / "result.json", {}
    result.write_text(json.dumps({"asks": []}))
    monkeypatch.setattr(client, "node_report", lambda *_a: {"known": True, "outside": False, "calls": []})

    async def run_tree(spec, workdir, *, report, services):  # noqa: ANN001, ANN202
        seen.update(task=spec.task, env={k: v for k, v in swarm_run.os.environ.items() if k in ("AXOR_NO_SPAWN", "AXOR_LIVE_LEAD")})
        if not alone:
            context_mcp._handed(swarm_run.os.environ["AXOR_LIVE_DIR"], {"help": True, "why": "big", "left": "half"})
        report("n1")
        return type("R", (), {"report": {"nodes": {"a": [{"status": "ok", "output": "done"}]}}})()
    monkeypatch.setattr(tree, "run_tree", run_tree)
    monkeypatch.setattr(swarm_run.signal, "signal", lambda *a: None)
    for name in ("AXOR_NO_SPAWN", "AXOR_LIVE_DIR", "AXOR_LIVE_LEAD", "MCP_TOOL_TIMEOUT"):
        monkeypatch.setenv(name, "")                                                # taken back after the test
    monkeypatch.setenv("AXOR_RUNTIME", "codex")
    monkeypatch.setenv("AXOR_TEMPLATE", template)
    monkeypatch.setenv("AXOR_RESULT", str(result))
    monkeypatch.setenv("AXOR_TASK", json.dumps({**b.live.task}))
    assert swarm_run._agent_main(str(b.tree)) == 0
    said = json.loads(result.read_text())
    if alone:
        assert "ask_lead" not in seen["task"] and seen["env"]["AXOR_NO_SPAWN"] == "" and "help" not in said
    else:
        assert "ask_lead" in seen["task"] and "need_help" in seen["task"]
        assert seen["env"] == {"AXOR_NO_SPAWN": "1", "AXOR_LIVE_LEAD": "1"} and said["help"] == {"why": "big", "left": "half"}


def test_a_graph_with_one_piece_s_own_files_as_they_are_there(beside):
    b = beside()
    from axor_wrap.agents.checkpoints import snapshot

    known = code_graph.beside(b.repo, "program/p", snapshot(str(b.tree)), lambda f: f.startswith("ui/"))
    assert known.uses["ui/page.py"]["store/api.py"] == {"save", "load"}
