"""What an agent of a program hears and may ask while it works beside others:
the neighbour's change before it ends, an answer that keeps its mark, and a
piece too large for one."""
from __future__ import annotations

import json
import threading
import time

import pytest

from axor_wrap.agents import code_graph, context_mcp, live, runners, safe_git
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.sidecar import Sidecar
from tests import test_factory
from tests.test_program_gate import _git

home = test_factory.home                              # the fixture
STORE = "def save(item):\n    return item\n\ndef load(key):\n    return key\n"
TOKEN = "t" * 64


class Beside:
    """The piece ``ui`` in a worktree of its own, while ``store`` goes in."""

    def __init__(self, tmp_path, *, led: bool, lead: bool = False, labels=()):  # noqa: ANN001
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
        self.box = tmp_path / "box"
        self.box.mkdir()
        self.said: list[str] = []
        self.live = live.Live(str(self.tree), {"program": "p", "workstream": "ui", "paths": ["ui/**"],
                                               "feature": "GitHub issue a/b#1" if led else "Mine"},
                              tell=lambda _n, text: self.said.append(text), labels=lambda: list(labels), box=str(self.box) if lead else "")
        self.live.look()

    def leads(self, *answers: dict) -> list[dict]:
        """The lead, that answers what is asked, one after the other."""
        asked: list[dict] = []

        def run() -> None:
            for i, answer in enumerate(answers):
                while not (new := sorted(self.box.glob("say-*.json"))[i:]) and not self.live.over.is_set():
                    time.sleep(0.01)
                asked.extend(json.loads(f.read_text()) for f in new[:1])
                live.write_private(self.box / f"tell-{i}.json", answer)
                self.live.unbox()
        threading.Thread(target=run, daemon=True).start()
        return asked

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


def test_code_answers_first_and_then_the_lead_with_the_mark_of_both(beside, monkeypatch):
    monkeypatch.setattr(live, "LOOK_S", 0.01)
    b = beside(lead=True, labels=["web"])
    asked = b.leads({"text": "Name it ttl_s.", "outside": True}, {"text": "The page does."})
    got = b.live.call({"question": "What does `save` take?"})
    assert got["declared"][0].startswith("store/api.py: def save(item)") and "to_lead" in got["answer"] and not asked
    got = b.live.call({"question": "What does `save` take?", "to_lead": True})
    assert got["answer"] == "Name it ttl_s." and got["provenance"]["untrusted"] is True
    assert asked == [{"question": "What does `save` take?", "outside": True}]
    got = b.live.call({"question": "Who draws it?"})
    assert got["answer"] == "The page does." and got["provenance"]["untrusted"] is True      # what does not say so is marked


def test_questions_have_an_end_and_without_a_lead_only_code_answers(beside):
    b = beside()
    said = [b.live.call({"question": "Who draws it?"})["answer"] for _ in range(live.QUESTIONS + 1)]
    assert "ask the person" in said[0] and "8 questions" in said[-1]
    assert "to_lead" not in b.live.call({"question": "`save`?"})["answer"]
    assert "Nobody here can divide" in b.live.call({"help": True, "why": "x", "left": "y"})["answer"] and not b.live.help


def test_the_tools_are_there_for_who_works_beside_others_and_the_sidecar_sees_the_mark(beside, home, monkeypatch, tmp_path):
    monkeypatch.setattr(live, "LOOK_S", 0.01)
    b = beside(lead=True)
    b.leads({"text": "Name it ttl_s.", "outside": True})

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
    assert "child_agent" in next(iter(car.sessions.values())).sources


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


@pytest.mark.parametrize(("template", "alone"), [("leaf@1", False), ("", False), ("tree@1", True), ("single@1", True)])
def test_a_run_of_a_swarm_is_told_what_it_may_ask_and_one_alone_keeps_its_subagents(beside, home, monkeypatch, tmp_path, template, alone):
    from axor_wrap.agents import client, swarm_run, tree

    b, result, seen = beside(lead=True), tmp_path / "result.json", {}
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
    monkeypatch.setenv("AXOR_LEAD_BOX", str(b.box))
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
