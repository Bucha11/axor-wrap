"""A large piece of a colleague's, led here by an agent that starts others
(agents/lead_files.part): on this computer's own keys and agents."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from axor_core.kernel import composition as comp

from axor_wrap import keys as kk
from axor_wrap.agents import exchange, lead_files, lead_run, safe_git, share
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents.factory import OURS
from tests import test_exchange as tex
from tests import test_lead_run as tlr
from tests.test_swarm_run import _spawn

world, two = tex.world, tex.two      # the fixtures
_git = tlr._git


HERE = {"claude-code": "m", "codex": ""}       # what this computer's owner lets run for others


def _task(start, name="billing", agents=2, **over):
    """As a colleague's keeper asks: a lead of our own, for ``agents`` others in their lane ``work``."""
    return {"program": "p1", "workstream": name, "paths": ["src/**"], "check": "true", "into": "lead/p1/root", "start": start,
            "feature": f"{OURS} acme/api#7: split billing", "runs": "claude-code", "model": "theirs", "tokens": 20_000,
            "lanes": {"work": {"runs": "claude-code", "tokens": 90_000, "agents": agents, "paths": ["**"]}}, "lasts_s": 3600, **over}


# ── the computer that does it ──

class Host:
    def __init__(self, two, world, tmp_path, slots):
        self.near, far, _origin = two
        _owner, self.signer, self.host, self.plane, self.started, self.clock = world
        self.keys = kk.init("acme", "bob")
        self.host.inbox, self.host.workdir, self.host.slots = sg.Inbox(tmp_path / "inbox.json"), far, slots
        self.host.here = HERE
        self.host.led = lambda peer, task, free: lead_files.part(self.keys, HERE, str(far), peer, task, free)
        self.plane["orders"] = [{"pub": i + 1, "kind": "spawn_order", "signed": self.signer.sign(_spawn(f"answers/default/{i}"))["signed"]}
                                for i in range(slots)]

    def give(self, key, **over):
        """``over`` with lanes=None: a piece for one agent."""
        head = _git(self.near, "rev-parse", "HEAD")
        start = exchange.start("p1", head)
        exchange.put(self.near, head, start["from"])
        task = {k: v for k, v in _task(start, key, **over).items() if v is not None}
        self.host.inbox.add(key, "ada-leads", "answers", json.dumps(task), clean=True)
        return start

    def at_work(self):
        return sorted(a.peer_task for a in self.host.agents.values() if a.proc is not None)


def test_a_lead_takes_the_agents_of_its_own_and_the_rest_waits_for_a_free_one(two, world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h = Host(two, world, tmp_path, 2)
    start = h.give("billing", agents=9)
    h.give("small", lanes=None)
    h.host.step()
    assert h.at_work() == ["billing"]                               # it has both agents, the other slot stands still
    env = h.started[0].env
    task = json.loads(env["AXOR_TASK"])
    assert env["AXOR_TEMPLATE"] == "lead@1" and task["program"].startswith("far-") and env["AXOR_TASK_FROM"] == "own:ada-leads"
    job = json.loads((lead_files.folder(task["program"]) / "job.json").read_text())
    body = job["grant"]["doc"]["body"]
    c = share.granted(job["grant"])
    assert body["namespace"].startswith("operator/bob/") and c.agents == 2 and comp.lane_caps(c) == {"work": 1}
    assert body["share"]["paths"] == ["src/**"] and body["not_after"] <= time.time() + 3601 and job["mark"] == start["made"]
    h.started[0].code = 0
    h.host.step()
    assert dict(h.host.inbox.done())["billing"]["result"]["claim"] == "pass" and h.at_work() == ["small"]
    assert h.started[1].env["AXOR_TEMPLATE"] == "worker@7"


@pytest.mark.parametrize(("asks", "runs", "model"), [
    ({"runs": "claude-code", "model": "theirs"}, "claude-code", "m"), ({"runs": "codex", "model": "gpt-6"}, "codex", "gpt-6"),
    ({"runs": "qwen"}, "", ""), ({"runs": "codex", "model": "--yolo"}, "", "")])
def test_a_piece_runs_on_what_its_lane_says_when_the_owner_here_lets_that_run(two, world, tmp_path, monkeypatch, asks, runs, model):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h = Host(two, world, tmp_path, 1)
    h.give("one", lanes=None, **asks)
    h.host.step()
    if runs:
        assert (h.started[0].env["AXOR_RUNTIME"], h.started[0].env["AXOR_MODEL"]) == (runs, model)
    else:
        assert not any(h.at_work()) and dict(h.host.inbox.done())["one"]["result"]["claim"] == "fail"


def test_a_piece_ends_at_the_tokens_set_aside_for_it_and_says_what_it_took(two, world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h, took = Host(two, world, tmp_path, 1), [0]
    monkeypatch.setattr("axor_wrap.agents.usage.of_folder", lambda _f: (1, took[0]))
    h.give("one", lanes=None)
    h.give("two", lanes=None)
    h.host.step()
    took[0] = 7_000
    h.started[0].code = 0
    h.host.step()
    assert dict(h.host.inbox.done())["one"]["result"]["used"] == {"": 7_000}
    h.host.step()                                       # the next one is begun
    took[0] = 20_000
    h.clock.t += 30
    h.host.step()
    said = dict(h.host.inbox.done())["two"]["result"]
    assert said["claim"] == "fail" and "20,000 tokens" in said["why"] and said["used"] == {"": 20_000} and not any(h.at_work())


def test_a_lead_waits_until_two_are_free_and_what_came_later_does_not_pass_it(two, world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h = Host(two, world, tmp_path, 2)
    h.give("one", lanes=None)
    h.give("billing")
    h.give("two", lanes=None)
    h.host.step()
    h.host.step()
    assert h.at_work() == ["one"]
    h.started[0].code = 0
    h.host.step()
    h.host.step()
    assert h.at_work() == ["billing"]


def test_who_runs_one_agent_says_that_nobody_can_lead_there(two, world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h = Host(two, world, tmp_path, 1)
    h.give("billing")
    h.give("small", lanes=None)
    h.host.step()
    assert h.at_work() == ["small"] and "one agent at a time" in dict(h.host.inbox.done())["billing"]["result"]["why"]


# ── the lead there ──

class Far(tlr.Line):
    """The keeper as the slot of a piece runs it."""

    def launch(self, *, token="1" * 16, **over):
        head = _git(self.repo, "rev-parse", "program/p1")
        at = f"refs/axor/share/p1/{token}"
        self.program, self.agents = lead_files.part(self.keys, HERE, str(self.repo), "bob-leads", _task(
            {"head": head, "from": f"{at}/from", "made": f"{at}/made"}, **over), 4)

    def keeper(self, **task):
        n = len(list(self.seats.glob("slot*")))
        self.slot = self.seats / f"slot.{n}"
        _git(self.repo, "worktree", "add", "-q", "--detach", str(self.slot), task.pop("at", "program/p1"))
        safe_git.pin(self.slot)
        self.job = json.loads((lead_files.folder(self.program) / "job.json").read_text())
        self.k = lead_run.Keeper(self.job, self.slot, task=task, operator=lambda *_a: None, spawn=self.spawn, check=self.check,
                                 clock=lambda: self.now)
        self.k.step()
        return self.k

    def finish(self):
        self.tell("root")
        self.ask("root", "finish", summary="billing is split")
        with pytest.raises(lead_run.Over) as end:
            self.steps()
        self.k.close()
        return end.value


@pytest.fixture
def far(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AXOR_SWARM", "ada-repo")
    monkeypatch.setenv("AXOR_SLOT", "pieces")
    monkeypatch.setenv("AXOR_TASK_FROM", "own:bob-leads")
    got = Far(tmp_path)
    yield got
    if got.k is not None:
        got.k.close()


def _prompt(proc):
    return json.loads(Path(proc.argv[-1]).read_text())["prompt"]


def test_it_starts_agents_within_the_piece_and_what_they_made_is_handed_over_unreviewed(far):
    """The check passed; to review the whole is for who leads it."""
    far.keeper()
    said = _prompt(far.started[0])
    assert "one part of a larger work, billing" in said and "Your files: src/**" in said and "split billing" in said
    assert "3 agents at once" in said and far.started[0].env["AXOR_LEAD_LANES"] == "work"
    assert far.refused(paths=["docs/**"]) == "parent_paths" and far.refused(lane="parts") == "no_lane"
    far.start("a", ["src/a.py"])
    far.start("b", ["src/b.py"])
    assert far.refused(paths=["src/c.py"]) == "agents"
    for name in ("a", "b"):
        assert far.started[-1].env["AXOR_TASK_FROM"] == "own:bob-leads"
        far.does(name, {f"src/{name}.py": f"new {name}\n"})
        assert far.at(name, "merged")
    assert far.finish().done
    assert (far.slot / "src/a.py").read_text() + (far.slot / "src/b.py").read_text() == "new a\nnew b\n"
    made = exchange.one_commit(far.slot, _git(far.repo, "rev-parse", "program/p1"), ["src/**"], "billing")
    assert _git(far.repo, "rev-list", "--count", f"program/p1..{made}") == "1"
    assert not list(far.seats.glob("lead.*"))


def test_asked_for_again_it_goes_on_from_what_it_had(far):
    far.keeper()
    far.start("a", ["src/a.py"])
    far.does("a", {"src/a.py": "new a\n"})
    assert far.at("a", "merged")
    with pytest.raises(lead_run.Over, match="asks you: cents or euros"):
        far.ask("root", "finish", summary="", question="cents or euros?")
    far.k.close()
    was = far.program
    far.launch(token="2" * 16, previous={"head": "x", "why": ["cents, always"]})
    assert far.program == was
    far.keeper()
    assert "cents, always" in _prompt(far.started[-1]) and "in your branch" in _prompt(far.started[-1])
    assert far.file(f"lead/{was}/root", "src/a.py") == "new a"


def test_a_computer_that_went_down_leads_on_and_hands_over_what_was_ready(far):
    far.keeper()
    far.start("a", ["src/a.py"])
    far.does("a", {"src/a.py": "new a\n"})
    assert far.at("a", "merged")
    far.k.close()
    far.launch()                                                    # the same task, taken again
    far.keeper()
    assert far.node("a")["state"] == "merged" and "in an earlier round" not in _prompt(far.started[-1])
    assert far.finish().done
    head, sessions = _git(far.slot, "rev-parse", "HEAD"), len(far.started)
    far.launch()                                                    # nobody took it in before it went down
    with pytest.raises(lead_run.Over) as end:
        far.keeper()
        far.steps()
    assert end.value.done and _git(far.slot, "rev-parse", "HEAD") == head and len(far.started) == sessions


@pytest.mark.parametrize("over, agents, hours", [
    ({}, 3, 1), ({"agents": 50}, 4, 1), ({"agents": True}, 2, 1), ({"agents": 1}, 2, 1), ({"lasts_s": 10**9}, 3, 10), ({"lasts_s": "x"}, 3, 10)])
def test_what_the_other_side_asks_for_never_takes_more_than_the_owner_gives(far, over, agents, hours):
    far.launch(token="3" * 16, **over)
    said = json.loads((lead_files.folder(far.program) / "job.json").read_text())["grant"]
    grant = said["doc"]["body"]["share"]
    assert share.granted(said).agents == far.agents == agents and round((grant["not_after"] - time.time()) / 3600) == hours


def test_what_nobody_asked_for_again_goes_after_a_week(far):
    far.keeper()
    far.k.close()
    refs = lambda: _git(far.repo, "for-each-ref", "--format=%(refname)", "refs/heads/lead", "refs/axor")  # noqa: E731
    lead_files.sweep()
    assert refs() and lead_files.folder(far.program).exists()
    lead_files.sweep(time.time() + lead_files.KEPT_S + 60)
    assert not refs() and not lead_files.folder(far.program).exists()


def test_two_do_not_lead_one_piece_at_a_time(far, tmp_path, monkeypatch):
    held = lead_run._alone(far.program)
    monkeypatch.setattr(lead_run._alone, "__defaults__", (0.1,))
    monkeypatch.setattr(lead_run, "Keeper", None)
    out = tmp_path / "result.json"
    assert lead_run.main(str(far.repo), {"program": far.program}, str(out)) == 1
    assert "has not ended" in json.loads(out.read_text())["why"]
    held.close()


def test_what_does_not_run_here_is_left_out_and_nothing_at_all_is_refused(far):
    lane = {"tokens": 10_000, "agents": 2, "paths": ["src/**"]}
    got = lead_files.part_lanes(_task({}, lanes={"a": {**lane, "runs": "codex", "model": "g"}, "b": {**lane, "runs": "qwen"},
                                                 "c": {**lane, "runs": "claude-code", "reads": True}}), HERE, 9)
    c = comp.parse(got)
    assert comp.lane_caps(c) == {"a": 2, "c": 2} and c.review == "c" and c.agents == 5
    assert (c.templates["a@1"]["model"], c.templates["c@1"]["model"], c.templates[c.lead]["model"]) == ("g", "m", "m")
    assert all(comp.lane_tokens(c, k) >= 10_000 for k in "ac")
    with pytest.raises(ValueError, match="nothing of what the piece needs"):
        lead_files.part_lanes(_task({}, lanes={"b": {**lane, "runs": "qwen"}}), HERE, 9)


@pytest.mark.parametrize("n", range(1, 33))
def test_what_was_set_aside_comes_out_as_lanes_that_hold(n):
    """In whole percents, none below what was set aside and no more than all."""
    said = {f"l{i}": {"runs": "codex", "tokens": 10_000 + 777 * i, "agents": 1 + i % 3, "paths": ["**"]} for i in range(n)}
    c = comp.parse(lead_files.part_lanes(_task({}, lanes=said), HERE, 64))
    assert all(comp.lane_tokens(c, k) >= v["tokens"] and comp.lane_caps(c)[k] == v["agents"] for k, v in said.items())


# ── the lead who gives it ──

NEAR = {k: {**tlr.BERLIN["berlin"], "agents": n} for k, n in (("berlin", 4), ("oslo", 1))}
AFAR = {"afar": {"template": "codex@1", "hosts": ["berlin"], "tokens": 10, "share": 60},
        "led": {"template": "lead@1", "hosts": ["berlin"], "tokens": 5, "share": 20, "min": 1, "spawn_into": ["afar"], "max_depth": 1}}


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AXOR_SWARM", "p1")
    monkeypatch.setenv("AXOR_SLOT", "work")
    got = tlr.Line(tmp_path)
    got.launch(neighbours=NEAR, text="x" * 30_000, composition=tlr.lanes(agents=8, **AFAR))
    got.keeper()
    yield got
    got.k.close()


def _asked(line, name):
    said = json.loads(Path(line.k.procs[name].argv[-1]).read_text())
    return said, json.loads(said["text"])


def test_a_part_too_large_for_one_is_led_at_a_neighbour_with_the_places_set_aside_for_it(line):
    said = _prompt(line.started[0])
    assert "afar: up to 4 at once, codex g, on berlin" in said and "hears nothing until it is done" in said
    line.start("docs", ["docs/**"], lane="led")
    n = line.node("docs")
    to, task = _asked(line, "docs")
    assert (n["kind"], n["host"], to["name"], to["lane"]) == ("neighbour", "berlin", "berlin", "led")
    assert (task["runs"], task["model"]) == ("claude-code", "big") and lead_run.LEAF_S < task["lasts_s"] <= lead_run.PARENT_S
    assert task["lanes"] == {"afar": {"runs": "codex", "model": "g", "tokens": n["aside"]["afar"][1], "agents": 3, "paths": ["**"]}}
    assert "do docs" in task["feature"][:lead_run.TEXT]                # whoever is started there hears of the piece
    assert line.refused(lane="afar") == "no_host"                      # berlin has 4: its lead and three
    assert comp.lane_caps(comp.parse(lead_files.part_lanes(task, HERE, 4))) == {"afar": 3}
    line.k.procs["docs"].code = 0
    lead_files.write_private(Path(line.k.procs["docs"].argv[-1]), {"digest": "", "claim": "fail", "why": "asks you: cents or euros?", "outside": False,
                                                                 "used": {"led": 4_000, "afar": 6_000}})
    assert line.at("docs", "asks") and "cents or euros?" in line.tell("root")
    assert {x["name"]: x["used"] for x in lead_files.composed("p1")["lanes"]} == {"work": 0, "parts": 0, "afar": 6_000, "led": 4_000}
    line.start("one", ["docs/**"], lane="afar")
    assert "lanes" not in _asked(line, "one")[1] and line.node("docs")["used"] == 10_000


def test_one_that_does_not_say_what_it_took_took_all_that_was_set_aside(line):
    line.start("docs", ["docs/**"], lane="led")
    aside = line.node("docs")["aside"]["afar"][1]
    line.k.procs["docs"].code = 0
    lead_files.write_private(Path(line.k.procs["docs"].argv[-1]), {"digest": "", "claim": "fail", "why": "gone", "outside": False})
    assert line.at("docs", "failed")
    assert {x["name"]: x["used"] for x in lead_files.composed("p1")["lanes"]}["afar"] == aside


def test_code_fills_this_computer_first_and_then_the_next_of_the_lane(line, monkeypatch):
    """The lead says the lane; where there is room is counted."""
    line.k.close()
    line.launch(neighbours=NEAR, composition=tlr.lanes(agents=9, both={"template": "codex@1", "hosts": ["self", "berlin", "oslo"], "tokens": 20}))
    monkeypatch.setattr(lead_run.limits, "agents_fit", lambda: 3)       # its lead and two more
    line.keeper()
    for i in range(7):
        line.start(f"a{i}", [f"src/{i}.py"], lane="both")
    assert [line.node(f"a{i}")["host"] for i in range(7)] == ["self"] * 2 + ["berlin"] * 4 + ["oslo"]
    assert line.refused(lane="both", paths=["src/9.py"]) == "no_host"
    line.start("w", ["src/w.py"])                                      # a lane of this computer alone is as large as was signed


def test_a_parent_s_pieces_go_afar_from_its_own_branch(line):
    line.k.close()
    line.launch(neighbours=NEAR, composition=tlr.lanes(agents=8, parts={"spawn_into": ["work", "afar"]}, **AFAR))
    line.keeper()
    line.start("api", ["src/**"], lane="parts")
    assert "on berlin" in _prompt(line.k.procs["api"]) and line.k.procs["api"].env["AXOR_LEAD_LANES"] == "work,afar"
    (line.repo / "src/a.py").write_text("mine\n")
    line.start("a", ["src/a.py"], node="api", lane="afar")
    job, task = _asked(line, "api--a")
    assert (task["into"], job["name"]) == ("lead/p1/api", "berlin")
    assert task["start"]["head"] == _git(line.repo, "rev-parse", "lead/p1/api")                # from the parent's branch
    made = _git(line.repo, "commit-tree", f"{_tree_with(line.repo, 'src/a.py', 'afar')}", "-p", task["start"]["head"], "-m", "a")
    line.k.procs["api--a"].code = 0
    lead_files.write_private(Path(line.k.procs["api--a"].argv[-1]), {"digest": f"git:{made}", "claim": "pass", "why": "done", "outside": False})
    assert line.at("api--a", "merged")
    assert line.file("lead/p1/api", "src/a.py") == "afar" and line.file("lead/p1/root", "src/a.py") == "src/a.py"


def test_a_newer_version_may_name_another_computer(line, monkeypatch):
    monkeypatch.setattr("axor_wrap.neighbours.near", lambda _r: {"paris": {**tlr.BERLIN["berlin"], "agents": 2}, "rome": {}})
    wide = tlr.lanes(agents=8, both={"template": "codex@1", "hosts": ["paris"], "tokens": 5}, **AFAR)
    line.signs(2, **wide)
    line.start("a", ["src/a.py"], lane="both")
    assert line.node("a")["host"] == "paris" and _asked(line, "a")[0]["name"] == "paris" and set(line.k.near) == {"berlin", "oslo", "paris"}


def test_what_is_written_beside_a_share_sends_nothing_to_a_neighbour(line):
    """Where a piece goes is read from what was signed."""
    line.start("a", ["src/a.py"])
    started = len(line.started)
    line.k.procs.pop("a")
    line.node("a").update(kind="neighbour", host="berlin")
    assert line.at("a", "failed") and "does not let it go to berlin" in line.node("a")["why"]
    assert not any(p.kind == "neighbour" for p in line.started[started:])


def test_two_parents_pieces_of_one_name_are_two_programs_there(far):
    at = {"head": "a" * 40, "from": f"refs/axor/share/p1/{'4' * 16}/from", "made": f"refs/axor/share/p1/{'4' * 16}/made"}
    got = {lead_files.part(far.keys, HERE, str(far.repo), "bob-leads", _task(at, into=into), 4)[0]
           for into in ("lead/p1/api", "lead/p1/web", "lead/p1/api")}
    assert len(got) == 2


def _tree_with(repo, file, text):
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git/index.test")}
    run = lambda *a, **kw: subprocess.run(["git", "-C", str(repo), *a], env=env, check=True, capture_output=True, text=True, **kw).stdout.strip()  # noqa: E731
    run("read-tree", "HEAD")
    blob = run("hash-object", "-w", "--stdin", input=text + "\n")
    run("update-index", "--add", "--cacheinfo", f"100644,{blob},{file}")
    return run("write-tree")


def test_the_piece_s_process_is_the_keeper_of_its_own_program(far, tmp_path, monkeypatch):
    """As its slot runs it (swarm_run's agent), up to the lead's session."""
    seen = []

    class Keeper:
        state = {"outside": False, "read": []}

        def took(self):
            return {"": 5, "work": 7}

        def __init__(self, job, *_a, **kw):
            seen.append(job["program"])
            kw["operator"](job["grant"], int(time.time()))          # this owner's, under this computer's root

        def run(self):
            return lead_run.Over("split", done=True)

    monkeypatch.setattr(lead_run, "Keeper", Keeper)
    out = tmp_path / "result.json"
    assert lead_run.main(str(far.repo), {"program": far.program}, str(out)) == 0
    assert seen == [far.program] and json.loads(out.read_text())["why"] == "split" and json.loads(out.read_text())["used"] == {"": 5, "work": 7} and "AXOR_TASK" not in os.environ
