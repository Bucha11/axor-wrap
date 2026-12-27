"""The checkpoint route, walked while the agent works: what the code shows and
what a copy of the agent answers, together, decide what it is told."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from axor_wrap.agents import brief, checkpoints, context_mcp

pytestmark = pytest.mark.skipif(not (shutil.which("bwrap") or shutil.which("sandbox-exec")),
                                reason="no sandbox on this machine")
ROUTE = [
    {"id": "shown", "goal": "A test shows the bug.", "outputs": [{"name": "bug", "kind": "test"}],
     "world": [{"kind": "test_fails_at_base", "args": {"test": "$out.bug"}}]},
    {"id": "fixed", "goal": "The bug is gone.", "world": [{"kind": "tests_pass"}],
     "questions": [{"text": "What does half(3) return now?", "schema": "number", "expected": "1.5", "sure": True}]},
]
BUG = "tests/test_half.py::test_odd"


class Agent:
    """A copy of the agent answers from ``knows``; one with no context says "no"."""

    def __init__(self, tmp_path):
        self.tree, self.knows, self.asked = tmp_path / "w", {}, []
        (self.tree / "tests").mkdir(parents=True)
        self.write("half.py", "def half(n):\n    return n // 2\n")
        self.write("tests/test_even.py", "from half import half\ndef test_even():\n    assert half(4) == 2\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.tree), *args], check=True)
        self.reminded = []
        self.points = checkpoints.Checkpoints(
            checkpoints.held(ROUTE), str(self.tree), [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            task="Mend half().", session=lambda: "s1", ask=self.ask, expects=self.reminded.append)

    def write(self, name, text):
        (self.tree / name).write_text(text)

    def ask(self, session, text):
        self.asked.append((session, text))
        asked = [line for line in text.splitlines() if line[:1].isdigit()]
        return json.dumps({"answers": [self.says(session, q) for q in asked]})

    def says(self, session, question):
        return next((a for q, a in self.knows.items() if q in question), "no") if session else "no"

    def test_written(self):
        self.write("tests/test_half.py", "from half import half\ndef test_odd():\n    assert half(3) == 1.5\n")
        self.knows["Where is the test"] = BUG

    def mended(self):
        self.write("half.py", "def half(n):\n    return n / 2\n")


@pytest.fixture
def agent(tmp_path):
    return Agent(tmp_path)


def test_a_route_is_walked_in_order_and_each_gate_is_seen_in_the_code(agent):
    p = agent.points
    assert p.report("fixed", {})["verdict"] == "refused"                       # shown comes first
    assert "Name the output bug" in p.report("shown", {})["tell"]
    agent.test_written()
    got = p.report("shown", {"bug": BUG})
    assert got["verdict"] == "reached" and "fixed: The bug is gone." in got["tell"], got
    agent.mended()
    agent.knows |= {"half(3)": "1.5", "pass": "yes"}
    assert p.report("fixed", {})["verdict"] == "reached"
    assert "last checkpoint" in p._tell(p.route[1], "reached", "", [], "HEAD")
    p._expect()
    assert agent.reminded[-1] == ""
    status = subprocess.run(["git", "-C", str(agent.tree), "log", "--oneline"], capture_output=True, text=True).stdout
    assert len(status.splitlines()) == 1                                       # its branch did not move


def test_a_file_is_looked_for_by_the_name_of_a_test_in_it_too(agent):
    agent.test_written()
    subprocess.run(["git", "-C", str(agent.tree), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(agent.tree), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "commit", "-qm", "x"], check=True)
    gate = {"id": "g", "world": [{"kind": "file_exists", "args": {"path": "$out.bug"}}]}
    assert agent.points._world(gate, "HEAD", {"bug": BUG})[0]
    assert not agent.points._world(gate, "HEAD", {"bug": "tests/test_none.py::test_odd"})[0]
    assert not agent.points._world(gate, "HEAD", {})[0]


def test_a_second_attempt_is_measured_from_where_the_work_began(agent):
    agent.test_written()
    agent.mended()
    for args in (["branch", "program/p"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "first attempt"]):
        subprocess.run(["git", "-C", str(agent.tree), *args], check=True)
    again = checkpoints.Checkpoints(agent.points.route, str(agent.tree), agent.points.check, task="",
                                    session=lambda: "", ask=agent.ask, since="refs/heads/program/p")
    assert again.report("shown", {"bug": BUG})["verdict"] == "reached"


def test_an_agent_that_thinks_it_is_there_is_told_what_the_check_saw(agent):
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.knows |= {"half(3)": "1.5", "pass": "yes"}
    got = agent.points.report("fixed", {})                                     # it never touched half()
    assert got["verdict"] == "belief_gap" and "1 failed" in got["tell"] and not got["reached"]
    agent.knows |= {"pass": "no", "half(3)": "1"}
    says = agent.says
    agent.says = lambda s, q: says(s, q) if s else "maybe"
    got = agent.points.report("fixed", {})                                     # it knows, and has the task wrong too
    assert got["verdict"] == "misread" and "What does half(3) return now? 1.5" in got["tell"] and "1 failed" in got["tell"]
    agent.knows["half(3)"] = "1.5"
    assert agent.points.report("fixed", {})["verdict"] == "not_yet"


def test_one_that_has_the_task_wrong_does_not_pass_on_green_tests(agent):
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.mended()
    agent.knows |= {"half(3)": "1", "pass": "yes"}
    got = agent.points.report("fixed", {})
    assert got["verdict"] == "misread" and not got["reached"]
    assert "What does half(3) return now? 1.5" in got["tell"] and "Mend half()." in got["tell"]
    says, agent.says = agent.says, lambda s, q: "1" if "half(3)" in q else "yes" if s else "no"
    assert agent.points.report("fixed", {})["verdict"] == "misread"            # nor when the shadow errs alike
    agent.says = says
    agent.knows["half(3)"] = "1.5"
    assert agent.points.report("fixed", {})["verdict"] == "reached"


def test_what_only_one_model_read_in_the_task_is_told_and_holds_back_no_code_that_passes(agent):
    del agent.points.route[1]["questions"][0]["sure"]
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.knows |= {"half(3)": "1", "pass": "no"}
    got = agent.points.report("fixed", {})                                     # the code is not there: it is told now
    assert got["verdict"] == "misread" and "half(3) return now? 1.5" in got["tell"] and not got["reached"]
    agent.mended()
    agent.knows["pass"] = "yes"
    got = agent.points.report("fixed", {})
    assert got["reached"] and "half(3) return now? 1.5" in got["tell"] and "last checkpoint" in got["tell"]


def test_the_last_word_on_a_task_misread_says_what_it_asks(agent):
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.mended()
    agent.knows |= {"half(3)": "1", "pass": "yes"}
    tells = [agent.points.report("fixed", {})["tell"] for _ in range(checkpoints.ATTEMPTS)]
    assert "Stop now" in tells[-1] and "half(3) return now? 1.5" in tells[-1] and agent.points.lost == "fixed"


def test_one_that_lost_the_facts_gets_them_and_goes_on(agent):
    agent.points.route[1]["questions"] = []
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.mended()
    agent.says = lambda s, _q: "no" if s else "maybe"                          # its tests? it thinks red
    got = agent.points.report("fixed", {})
    assert got["verdict"] == "context_lag" and got["reached"] and "half.py" in got["tell"]


def test_one_at_other_work_is_turned_back_and_the_second_time_stopped(agent):
    agent.test_written()
    agent.knows["Where is the test"] = "docs/other.md"
    got = agent.points.report("shown", {"bug": BUG})
    assert got["verdict"] == "off_course" and not got["reached"] and "Mend half()." in got["tell"]
    assert "Stop now" in agent.points.report("shown", {"bug": BUG})["tell"] and agent.points.lost == "shown"


def test_what_anyone_answers_right_without_context_does_not_count(agent):
    agent.test_written()
    agent.points.report("shown", {"bug": BUG})
    agent.mended()
    agent.asked.clear()
    agent.says = lambda _s, q: "1.5" if "half(3)" in q else "yes"
    assert agent.points.report("fixed", {})["verdict"] == "reached"
    assert len(agent.asked) == 1                      # one asking for all of it, and no shadow without need


def test_the_agent_sees_the_gates_and_never_the_questions(agent, tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    (tmp_path / ".axor").mkdir()
    checkpoints.keep("p", {"work": ROUTE})
    said = brief.brief({"program": "p", "workstream": "work", "feature": "Mend half().", "paths": ["**"]})
    assert "1. shown: A test shows the bug." in said and "report_gate" in said and "half(3)" not in said
    checkpoints.keep("p", {})
    assert "checkpoint" not in brief.brief({"program": "p", "workstream": "work", "feature": "x", "paths": ["**"]})


def test_the_agent_s_tool_waits_for_the_answer(agent, monkeypatch):
    p = agent.points
    p.start()
    monkeypatch.setenv("AXOR_GATE_DIR", p.folder)
    names = [t["name"] for t in context_mcp.handle("", {"id": 1, "method": "tools/list"})["result"]["tools"]]
    got = context_mcp.handle("", {"id": 2, "method": "tools/call", "params": {
        "name": "report_gate", "arguments": {"gate": "fixed"}}})
    p.over.set()
    assert "report_gate" in names and "shown comes first" in got["result"]["content"][0]["text"]
    assert "Checkpoint shown is not reached yet" in agent.reminded[0]


def test_a_route_that_does_not_hold_is_none():
    good = ROUTE[1]
    assert [g["id"] for g in checkpoints.held(ROUTE)] == ["shown", "fixed"]
    for bad in ("x", [], [good, good], [{**good, "world": []}], [{**good, "world": [{"kind": "judge"}]}],
                [{**good, "world": [{"kind": "file_exists", "args": {"path": "$out.nobody"}}]}], [good] * 6):
        assert checkpoints.held(bad) == []


def test_small_work_is_looked_at_and_nobody_is_asked(agent):
    agent.points.route = checkpoints.held([{**ROUTE[1], "ask": False}])
    agent.mended()
    assert agent.points.report("fixed", {})["verdict"] == "reached" and not agent.asked


def test_codex_is_not_told_of_checkpoints_nobody_checks_there(agent, monkeypatch):
    monkeypatch.setattr(checkpoints, "of", lambda *_: agent.points.route)
    from axor_wrap.agents.brief import brief

    task = {"program": "p", "workstream": "w", "feature": "f", "paths": ["**"]}
    assert "report_gate" in brief(task, runtime="claude-code") and "report_gate" not in brief(task, runtime="codex")
