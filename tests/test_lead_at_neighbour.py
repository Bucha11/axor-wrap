"""A large piece of a colleague's, led here by an agent that starts others
(agents/lead_files.part): on this computer's own keys and agents."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import exchange, lead_files, lead_run, safe_git, share
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents.factory import OURS
from tests import test_exchange as tex
from tests import test_lead_run as tlr
from tests.test_swarm_run import _spawn

world, two = tex.world, tex.two      # the fixtures
_git = tlr._git


def _task(start, name="billing", **over):
    return {"program": "p1", "workstream": name, "paths": ["src/**"], "check": "true", "into": "lead/p1/root", "start": start,
            "feature": f"{OURS} acme/api#7: split billing", "leads": True, "agents": 3, "lasts_s": 3600, **over}


# ── the computer that does it ──

class Host:
    def __init__(self, two, world, tmp_path, slots):
        self.near, far, _origin = two
        _owner, self.signer, self.host, self.plane, self.started, self.clock = world
        self.keys = kk.init("acme", "bob")
        self.host.inbox, self.host.workdir, self.host.slots = sg.Inbox(tmp_path / "inbox.json"), far, slots
        self.host.led = lambda peer, task, free: lead_files.part(self.keys, {"runtime": "claude-code", "model": "m"}, [], str(far), peer, task, free)
        self.plane["orders"] = [{"pub": i + 1, "kind": "spawn_order", "signed": self.signer.sign(_spawn(f"answers/default/{i}"))["signed"]}
                                for i in range(slots)]

    def give(self, key, **over):
        """``over`` with leads=None: a piece for one agent."""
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
    h.give("small", leads=None, agents=None)
    h.host.step()
    assert h.at_work() == ["billing"]                               # it has both agents, the other slot stands still
    env = h.started[0].env
    task = json.loads(env["AXOR_TASK"])
    assert env["AXOR_TEMPLATE"] == "lead@1" and task["program"].startswith("far-") and env["AXOR_TASK_FROM"] == "own:ada-leads"
    job = json.loads((lead_files.folder(task["program"]) / "job.json").read_text())
    body = job["grant"]["doc"]["body"]
    assert body["namespace"].startswith("operator/bob/") and (body["share"]["agents"], body["share"]["levels"]) == (2, 1)
    assert body["share"]["paths"] == ["src/**"] and body["not_after"] <= time.time() + 3601 and job["mark"] == start["made"]
    h.started[0].code = 0
    h.host.step()
    assert dict(h.host.inbox.done())["billing"]["result"]["claim"] == "pass" and h.at_work() == ["small"]
    assert h.started[1].env["AXOR_TEMPLATE"] == "worker@7"


def test_a_lead_waits_until_two_are_free_and_what_came_later_does_not_pass_it(two, world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    h = Host(two, world, tmp_path, 2)
    h.give("one", leads=None)
    h.give("billing")
    h.give("two", leads=None)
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
    h.give("small", leads=None)
    h.host.step()
    assert h.at_work() == ["small"] and "one agent at a time" in dict(h.host.inbox.done())["billing"]["result"]["why"]


# ── the lead there ──

class Far(tlr.Line):
    """The keeper as the slot of a piece runs it."""

    def launch(self, *, token="1" * 16, **over):
        head = _git(self.repo, "rev-parse", "program/p1")
        at = f"refs/axor/share/p1/{token}"
        self.program, self.agents = lead_files.part(self.keys, {"runtime": "claude-code", "model": ""}, [], str(self.repo), "bob-leads", _task(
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
    assert "3 agents at once" in said and "leads=true" not in said and far.started[0].env["AXOR_LEAD_MAY"] == ""
    refused = lambda **a: far.ask("root", "start_agent", **{"name": "x", "does": "it", "paths": ["src/b.py"], **a}).get("refused", "")  # noqa: E731
    assert "not within your files" in refused(paths=["docs/**"])
    assert "nobody below you may lead" in refused(leads=True) and "no neighbour" in refused(where="berlin")
    far.start("a", ["src/a.py"])
    far.start("b", ["src/b.py"])
    assert "are free" in refused(paths=["src/c.py"])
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
    ({}, 3, 1), ({"agents": 50}, 4, 1), ({"agents": True}, 4, 1), ({"agents": 1}, 2, 1), ({"lasts_s": 10**9}, 3, 10), ({"lasts_s": "x"}, 3, 10)])
def test_what_the_other_side_asks_for_never_takes_more_than_the_owner_gives(far, over, agents, hours):
    far.launch(token="3" * 16, **over)
    grant = json.loads((lead_files.folder(far.program) / "job.json").read_text())["grant"]["doc"]["body"]["share"]
    assert grant["agents"] == far.agents == agents and round((grant["not_after"] - time.time()) / 3600) == hours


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


# ── the lead who gives it ──

@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AXOR_SWARM", "p1")
    monkeypatch.setenv("AXOR_SLOT", "work")
    got = tlr.Line(tmp_path)
    got.launch(neighbours={k: {**tlr.BERLIN["berlin"], "agents": n} for k, n in (("berlin", 4), ("oslo", 1))}, text="x" * 30_000)
    got.keeper()
    yield got
    got.k.close()


def test_a_part_too_large_for_one_is_led_at_a_neighbour_and_takes_one_agent_s_place_here(line):
    said = _prompt(line.started[0])
    assert "berlin (up to 4 agents at once)" in said and "With leads=true it gets a lead there" in said
    assert "one agent at a time" in line.ask("root", "start_agent", name="b", does="it", paths=["src/**"], where="oslo", leads=True)["refused"]
    line.start("docs", ["docs/**"], where="berlin", leads=True, agents=9)
    n = line.node("docs")
    task = json.loads(json.loads(Path(line.k.procs["docs"].argv[-1]).read_text())["text"])
    assert (task["leads"], task["agents"]) == (True, 4) and lead_run.LEAF_S < task["lasts_s"] <= lead_run.PARENT_S
    assert "do docs" in task["feature"][:lead_run.TEXT]                # whoever is started there hears of the piece
    assert n["kind"] == "neighbour" and n["may"]["agents"] == 1 and share.ROOT == n["parent"]
    line.k.procs["docs"].code = 0
    lead_files.write_private(Path(line.k.procs["docs"].argv[-1]), {"digest": "", "claim": "fail", "why": "asks you: cents or euros?", "outside": False})
    assert line.at("docs", "asks") and "cents or euros?" in line.tell("root")
    line.start("one", ["docs/**"], where="berlin")
    assert "leads" not in json.loads(json.loads(Path(line.k.procs["one"].argv[-1]).read_text())["text"])


def test_a_parent_gives_a_part_to_the_neighbours_its_own_share_names(line):
    assert "eve: no neighbour" in line.ask("root", "start_agent", name="x", does="it", paths=["x/**"], leads=True, agents=2, starts=1,
                                           neighbours=["eve"])["refused"]
    line.start("api", ["src/**"], leads=True, agents=2, starts=4, neighbours=["berlin"])
    line.start("doc", ["docs/**"], leads=True, agents=2, starts=2, neighbours=[])
    refused = lambda node, **a: line.ask(node, "start_agent", **{"name": "x", "does": "it", **a}).get("refused", "")  # noqa: E731
    assert "berlin (up to 4 agents at once)" in _prompt(line.k.procs["api"]) and "another computer:" not in _prompt(line.k.procs["doc"])
    assert line.k.procs["api"].env["AXOR_LEAD_MAY"] == "where,there" and line.k.procs["doc"].env["AXOR_LEAD_MAY"] == ""
    assert "no neighbour 'oslo'" in refused("api", paths=["src/a.py"], where="oslo")
    assert "no neighbour 'berlin'" in refused("doc", paths=["docs/x.md"], where="berlin")
    assert "nobody below you may lead" in refused("api", paths=["src/a.py"], leads=True)       # here; there is that owner's
    (line.repo / "src/a.py").write_text("mine\n")
    line.start("a", ["src/a.py"], node="api", where="berlin", leads=True)
    job = json.loads(Path(line.k.procs["api--a"].argv[-1]).read_text())
    task = json.loads(job["text"])
    assert (task["into"], task["leads"], job["name"]) == ("lead/p1/api", True, "berlin")
    assert task["start"]["head"] == _git(line.repo, "rev-parse", "lead/p1/api")                # from the parent's branch
    made = _git(line.repo, "commit-tree", f"{_tree_with(line.repo, 'src/a.py', 'afar')}", "-p", task["start"]["head"], "-m", "a")
    line.k.procs["api--a"].code = 0
    lead_files.write_private(Path(line.k.procs["api--a"].argv[-1]), {"digest": f"git:{made}", "claim": "pass", "why": "done", "outside": False})
    assert line.at("api--a", "merged")
    assert line.file("lead/p1/api", "src/a.py") == "afar" and line.file("lead/p1/root", "src/a.py") == "src/a.py"


def test_a_share_that_was_widened_on_disk_sends_nothing_to_a_neighbour(line):
    """What a piece may is read from what was signed, not from what is written beside it."""
    line.start("api", ["src/**"], leads=True, agents=2, starts=4, neighbours=[])
    line.start("a", ["src/a.py"], node="api")
    started = len(line.started)
    line.k.procs.pop("api--a")
    line.node("api--a").update(kind="neighbour", where="berlin")
    assert line.at("api--a", "failed") and "does not let it go to berlin" in line.node("api--a")["why"]
    assert not any(p.kind == "neighbour" for p in line.started[started:])


def test_two_parents_pieces_of_one_name_are_two_programs_there(far):
    at = {"head": "a" * 40, "from": f"refs/axor/share/p1/{'4' * 16}/from", "made": f"refs/axor/share/p1/{'4' * 16}/made"}
    got = {lead_files.part(far.keys, {"runtime": "codex", "model": ""}, [], str(far.repo), "bob-leads", _task(at, into=into), 4)[0]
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

        def __init__(self, job, *_a, **kw):
            seen.append(job["program"])
            kw["operator"](job["grant"], int(time.time()))          # this owner's, under this computer's root

        def run(self):
            return lead_run.Over("split", done=True)

    monkeypatch.setattr(lead_run, "Keeper", Keeper)
    out = tmp_path / "result.json"
    assert lead_run.main(str(far.repo), {"program": far.program}, str(out)) == 0
    assert seen == [far.program] and json.loads(out.read_text())["why"] == "split" and "AXOR_TASK" not in os.environ
