"""The program's merge train over whole passes of its gateway: what the gate
sees before a reviewer is asked, pieces that need one another, and what stays
of work that did not go in."""
from __future__ import annotations

import json

from pathlib import Path

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import program_run as pr
from axor_wrap.agents.brief import brief
from axor_wrap.agents.program_gate import Candidate
from tests import test_program_gate, test_solo
from tests.test_program_gate import _commit, _git

gate, solo = test_program_gate.gate, test_solo.solo      # the fixtures
# the program's check: server and web have their flag on both or neither; it counts its runs
BOTH = ("import os, sys; "
        "sys.exit('api and ui do not fit' if os.path.exists('server/on') != os.path.exists('web/on') else 0)\n")
DIRS = {"api": "server", "ui": "web"}


class Running:
    def __init__(self, make, repo: Path, **program) -> None:  # noqa: ANN001, ANN003
        body = test_solo._solo_program()
        reviewed = program.pop("review", False)       # as its owner writes it; else as the factory's lead cuts it
        body["program"]["feature"] = program.pop("feature", "SSO" if reviewed else "GitHub issue a/b#1: one")
        body["ceiling"] = {"cross_family_review": reviewed, "cross_member_review": False}
        body.update(program)
        pr.sign_and_keep(kk.load(), body, 2)
        self.repo, self.s = repo, make()
        self.service, self.inbox = self.s.service, self.s.gateway.inbox
        self.service.load()
        self.s.gateway.server.start()
        self.service.start()
        self.s.join()
        self.service.step()

    def tasks(self) -> dict[str, tuple[str, dict]]:
        out = {}
        while (got := self.inbox.take("build", f"b/{len(out)}")) is not None:
            task = json.loads(got[1]["text"])
            out[task["workstream"]] = got[0], task
        return out

    def done(self, key: str, sha: str, **more) -> None:  # noqa: ANN003
        self.inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "outside": False, **more})

    def step(self) -> None:
        self.s.gateway.step()
        self.service.step()

    def stop(self) -> None:
        self.service.stop()
        self.s.gateway.server.stop()


@pytest.fixture
def run(solo):
    make, repo = solo
    (repo / "check.py").write_text(BOTH)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "check")
    began = []

    def begin(**program) -> Running:  # noqa: ANN003
        for r in began:
            r.stop()
        began[:] = [Running(make, repo, **program)]
        return began[0]
    yield begin
    for r in began:
        r.stop()


# ── the gate before the reviewer ──

def test_no_reviewer_is_asked_of_a_head_the_check_refuses(run):
    r = run(review=True)
    took = r.tasks()
    (key, _), (ui, _) = (took[w] for w in ("api", "ui"))
    r.done(key, _commit(r.repo, "a", {"server/on": "x"}, start="program/auth"))
    r.step()
    r.step()
    assert r.inbox.take("review", "r") is None
    key, task = r.tasks()["api"]                    # its author has it back, with what the check said
    assert "do not fit" in task["previous"]["why"][0] and task["attempt"] == 2
    # one that passes is read, and its check is not run a second time at its merge
    checks = []
    was = r.service.gate.check

    def check(*a, **kw):  # noqa: ANN002, ANN003, ANN202
        checks.append(a[1])
        return was(*a, **kw)
    check.reports = True
    r.service.gate.check = check
    r.done(ui, _commit(r.repo, "u", {"web/new": "x"}, start="program/auth"))
    r.step()
    r.step()
    asked, item = r.inbox.take("review", "r")
    assert json.loads(item["text"])["review"]["workstream"] == "ui"
    before = len(checks)
    r.inbox.finish(asked, {"digest": "git:x", "claim": "pass", "verdict": "approve"})
    r.step()
    assert set(r.service.merged) == {"ui"} and len(checks) == before


def test_a_look_says_what_a_review_cannot_mend(gate):
    repo, runner, _holders = gate
    head = runner.head()
    other = _commit(repo, "o", {"web/a.ts": "mine"}, start="program/auth")
    c = Candidate("ada", "api", other, spawn_digests=("sha256:a",))
    assert not runner.look(c).reasons and "needs a review from ui" in runner.one(c).reasons[0]
    guard = _commit(repo, "g", {"check.py": ""}, start="program/auth")
    assert "protected" in runner.look(Candidate("ada", "api", guard, spawn_digests=("sha256:a",))).reasons[0]
    ui = _commit(repo, "u", {"web/a.ts": "theirs"}, start="program/auth")
    assert runner.one(Candidate("bob", "ui", ui, spawn_digests=("sha256:b",))).merged
    assert runner.look(c).conflicts == ["web/a.ts"]
    assert runner.head() != head and _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "main")


def test_an_agent_of_the_author_s_own_member_opens_no_other_piece(run):
    r = run(review=True)
    key, _ = r.tasks()["api"]
    r.done(key, _commit(r.repo, "a", {"server/new": "x", "web/new": "x"}, start="program/auth"))
    r.step()
    r.step()
    if (got := r.inbox.take("review", "r")) is not None:      # an axor-core before 0.14 says it at the merge only
        r.inbox.finish(got[0], {"digest": "git:x", "claim": "pass", "verdict": "approve"})
        r.step()
    assert not r.service.merged and "web/new is ui's" in r.service.refused["api"][0]


# ── pieces that need one another ──

def _both(r: Running, **files) -> dict[str, str]:  # noqa: ANN003
    heads = {}
    for ws, (key, _) in r.tasks().items():
        heads[ws] = _commit(r.repo, f"w-{ws}", {f"{DIRS[ws]}/{files.get(ws, 'on')}": "x"}, start="program/auth")
        r.done(key, heads[ws])
    return heads


def test_pieces_that_need_one_another_go_in_together(run):
    r = run()
    heads = _both(r)
    before = r.service.gate.head()
    r.step()
    assert set(r.service.merged) == {"api", "ui"} == set(r.service.reached)
    assert len(set(r.service.merged.values())) == 1 and not r.service.trains and not r.service.refused
    assert all(r.service.gate.has(sha) for sha in heads.values()) and r.service.gate.head() != before
    assert not r.tasks()


def test_pieces_that_do_not_fit_together_go_back_with_each_other_s_work(run):
    r = run()
    (r.repo / "check.py").write_text("import os, sys; sys.exit(os.path.exists('server/on') or os.path.exists('web/on'))\n")
    _git(r.repo, "commit", "-qam", "a check they cannot pass")
    _git(r.repo, "branch", "-f", "program/auth", "main")
    heads = _both(r)
    r.step()
    assert not r.service.merged
    tasks = r.tasks()
    assert set(tasks) == {"api", "ui"}
    _, api = tasks["api"]
    assert api["previous"]["others"] == {"ui": heads["ui"]} and api["previous"]["head"] == heads["api"]
    assert any("tried together with ui" in w for w in api["previous"]["why"])
    said = brief(api)
    assert f"git diff program/auth...{heads['ui']}" in said and "tried together with the parts below" in said
    # over a restart too, and gone once it delivered anew
    r.service.save()
    assert json.loads(r.service.state_path.read_text())["mates"]["api"] == {"ui": heads["ui"]}
    r.done(tasks["api"][0], _commit(r.repo, "n", {"server/new": "x"}, start="program/auth"))
    r.step()
    assert "api" not in r.service.mates and "ui" in r.service.mates


def test_a_group_goes_in_whole_or_not_at_all(gate):
    repo, runner, _holders = gate
    before = runner.head()
    api = Candidate("ada", "api", _commit(repo, "a", {"server/x": "1"}, start="program/auth"), spawn_digests=("sha256:a",))
    ui = Candidate("bob", "ui", _commit(repo, "u", {"web/x": "1"}, start="program/auth"), spawn_digests=("sha256:b",))
    runner.halted = lambda c: "halted" if c.workstream == "ui" else ""
    outs = runner.group([api, ui])
    assert [o.waits for o in outs] == ["halted", "halted"] and runner.head() == before
    runner.halted = lambda _c: ""
    # one that may not be tried says why, and holds nobody
    stranger = Candidate("ada", "api", api.sha, spawn_digests=("sha256:other",))
    out, fine = runner.group([stranger, ui])
    assert out.reasons and not out.merged and fine.merged
    # they do not merge onto one another: the first is in, the second is told
    one = _commit(repo, "c1", {"server/a.py": "1"}, start="program/auth")
    two = _commit(repo, "c2", {"server/a.py": "2"}, start="program/auth")
    a, b = runner.group([Candidate("ada", "api", s, spawn_digests=("sha256:a",)) for s in (one, two)])
    assert a.merged and b.conflicts == ["server/a.py"] and "(with api)" in b.reasons[0]


# ── what stays of work that did not go in ──

def _given_up(r: Running) -> str:
    key, _ = r.tasks()["api"]
    sha = _commit(r.repo, "bad", {"server/on": "x", "server/deep/b.py": "x"}, start="program/auth")
    r.done(key, sha)
    r.service.tries["api"] = 99
    # and its neighbour's agent never made anything
    r.service.pgw.legs["ui"].status = "done"
    r.service.refused["ui"], r.service.tries["ui"] = ["its agent's run failed"], 99
    r.step()
    assert not r.service.merged and r.service.heads["api"] == sha and r.service.refused["api"]
    return sha


def test_the_same_piece_again_starts_from_the_work_that_was_given_up(run):
    sha = _given_up(run())
    r = run(feature="GitHub issue a/b#1: the next stretch")
    tasks = r.tasks()
    assert tasks["api"][1]["previous"]["head"] == sha
    assert "do not fit" in tasks["api"][1]["previous"]["why"][0]
    assert not any(w.startswith("stopped after") for w in tasks["api"][1]["previous"]["why"])
    assert "previous" not in tasks["ui"][1] and "left" not in tasks["ui"][1]


def test_another_piece_is_told_of_the_work_given_up_on_its_files(run):
    sha = _given_up(run())
    r = run(feature="GitHub issue a/b#1: the next stretch", workstreams={
        "deep": {"paths": ["server/deep/**"], "gates": ["api"], "members": ["ada"]},
        "ui": {"paths": ["web/**"], "gates": ["ui"], "members": ["ada"]}},
        members={"ada": {"operator": "ada", "workstreams": ["deep", "ui"]}})
    tasks = r.tasks()
    [left] = tasks["deep"][1]["left"]
    assert left["head"] == sha and left["files"] == ["server/deep/b.py"] and left["workstream"] == "api"
    assert tasks["deep"][1]["read_outside"] is False and "left" not in tasks["ui"][1]
    said = brief(tasks["deep"][1])
    assert sha in said and "did not go in" in said and "BEGIN FACTS-" in said


def test_work_that_lost_its_task_or_is_in_by_now_is_not_handed_on(run):
    r = run()
    sha = _given_up(r)
    state = json.loads(r.service.state_path.read_text())
    assert [x["head"] for x in pr._not_in(state)] == [sha]
    state["facts"] = {"api": {"api": {"verdict": "off_course"}}}
    assert pr._not_in(state) == []
    _git(r.repo, "branch", "-f", "program/auth", sha)
    r = run(feature="GitHub issue a/b#1: the next stretch")
    assert not any("previous" in t or "left" in t for _, t in r.tasks().values())
