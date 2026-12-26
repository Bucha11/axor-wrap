"""What a program's gate learns of the files its authors had read: those that
refused work has in common are marked, and whoever comes after is told."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

pytest.importorskip("axor_sentinel")

from axor_wrap.agents import sources
from axor_wrap.agents import program_gate as pg
from axor_wrap.agents.brief import brief
from axor_wrap.agents.program_gate import Candidate, NoWord, command_check
from tests import test_program_gate, test_program_train, test_solo
from tests.test_program_gate import _commit, _git

solo, run, gate = test_solo.solo, test_program_train.run, test_program_gate.gate      # the fixtures
PARTS = ("one", "two", "three", "four")
CHECK = "import glob, sys; sys.exit('a bad part' if glob.glob('*/bad') else 0)\n"
READ = ["file:docs/old.md", "file:README.md", "url:https://x.example/p"]


def _parts(run, repo, check: str = CHECK, **more):  # noqa: ANN001, ANN003, ANN202
    (repo / "check.py").write_text(check)
    _git(repo, "commit", "-qam", "its check")
    gates = [{**test_solo._solo_program()["route"]["gates"][0], "id": w, "after": [], **more} for w in PARTS]
    return run(route={"route_id": "auth", "version": 1, "gates": [
        *gates, {**test_solo._solo_program()["route"]["gates"][-1], "after": list(PARTS)}]}, workstreams={
        w: {"paths": [f"{w}/**"], "gates": [w], "members": ["ada"]} for w in PARTS},
        members={"ada": {"operator": "ada", "workstreams": list(PARTS)}})


def _bad(r, tasks, w: str, read=READ, **more) -> None:  # noqa: ANN001, ANN003
    r.done(tasks[w][0], _commit(r.repo, f"b-{w}", {f"{w}/bad": "x"}, start="program/auth"), read=read, **more)


def test_what_refused_authors_had_read_is_marked_and_the_next_one_is_told(run, solo):
    r = _parts(run, solo[1])
    tasks = r.tasks()
    assert set(tasks) == set(PARTS) and "misleading" not in tasks["one"][1]
    r.done(tasks["four"][0], _commit(r.repo, "ok", {"four/a": "x"}, start="program/auth"), read=["file:README.md"])
    for w in PARTS[:3]:
        _bad(r, tasks, w)
    r.step()
    assert set(r.service.merged) == {"four"}
    # README misled nobody: an author whose work went in had read it too
    assert [x.partition("/")[2] for x in r.service._reputation().refused_after()] == ["docs/old.md"]
    again = r.tasks()["one"][1]
    assert "- docs/old.md" in again["misleading"] and "README" not in again["misleading"]
    assert again["misleading"] in brief(again)


def test_a_conflict_or_a_check_that_could_not_run_marks_nothing(run, solo, monkeypatch):
    r = _parts(run, solo[1])
    was = r.service.gate.check
    monkeypatch.setattr(pg.deps, "prepared", lambda *a: (_ for _ in ()).throw(OSError("no network")))
    tasks = r.tasks()
    for w in PARTS:
        _bad(r, tasks, w)
    r.step()
    assert not r.service.merged and was is r.service.gate.check
    assert any("could not be got ready" in w for w in r.service.refused["one"])
    assert not r.service._reputation().levels()


def test_a_check_that_fails_without_the_work_says_nothing_of_it(run, solo):
    r = _parts(run, solo[1], check="import sys; sys.exit('red before')\n")
    tasks = r.tasks()
    for w in PARTS:
        _bad(r, tasks, w)
    r.step()
    assert not r.service.merged and not r.service._reputation().levels()


def test_only_the_work_itself_is_wrong(gate, monkeypatch):
    repo, runner, _holders = gate

    def judged(name: str, files: dict, check=None):  # noqa: ANN001, ANN202
        if check is not None:
            runner.check = check
        runner._last, runner._sound = (), {}
        sha = _commit(repo, name, files, start="program/auth")
        return runner.one(Candidate("ada", "api", sha, spawn_digests=("sha256:a",)))

    def bad(tree, _gate):  # noqa: ANN001, ANN202
        return not (tree / "server" / "bad").exists(), "api: exit 1: assert"
    assert judged("w", {"server/bad": "x"}, bad).wrong
    assert not judged("o", {"web/x": "x"}).wrong                      # not its files: nothing was checked
    assert not judged("r", {"server/bad": "x"}, lambda _t, _g: (False, "api: exit 1: red before")).wrong
    assert not judged("n", {"server/bad": "x"}, lambda t, g: (bad(t, g)[0], NoWord("no sandbox"))).wrong
    ok = judged("k", {"server/fine": "x"}, bad)
    assert ok.merged and not ok.wrong
    # what cannot tell says so
    for check in (command_check(["true"]), command_check([sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"], sandbox=False)):
        monkeypatch.setattr(pg, "sandboxed", lambda *a, **k: None)
        passed, saw = check(repo, "api")
        assert not passed and isinstance(saw, NoWord), saw


def test_two_authors_wrong_alike_trace_what_both_had_read(run, solo):
    r = _parts(run, solo[1], context=[{"q": "Per line?", "a": "yes"}])
    tasks = r.tasks()

    def said(answer: str) -> dict:
        return {"workstream": "x", "passes": True, "answers": {"Per line?": answer}}
    _bad(r, tasks, "one", probe=said("no"))
    _bad(r, tasks, "two", probe=said("No"), read=["file:docs/old.md", "file:two.py"])
    _bad(r, tasks, "three", probe=said(""), read=["file:three.py"])                   # knows nothing: no wrong picture
    r.done(tasks["four"][0], _commit(r.repo, "ok", {"four/a": "x"}, start="program/auth"),
           read=["file:README.md"], probe=said("yes"))
    r.step()
    assert [(x["id"], x["level"]) for x in sources.levels(r.service._repo_name())] == [("file:docs/old.md", "WATCH")]
    assert "wrong picture" in r.tasks()["one"][1]["misleading"]


def test_what_an_agent_read_goes_with_its_result(tmp_path, monkeypatch):
    """The host's side: a run's calls, as files of the repository."""
    from axor_wrap.agents import client, swarm_run, tree

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "old.md").write_text("x")
    result = tmp_path / "result.json"
    monkeypatch.setattr(client, "node_report", lambda root, node: {
        "known": True, "outside": False, "calls": [["Read", {"file_path": str(tmp_path / "docs/old.md")}]]})

    async def run_tree(spec, workdir, *, report, services):  # noqa: ANN001, ANN202
        report("n1")
        return type("R", (), {"report": {"nodes": {"a": [{"status": "ok", "output": "done"}]}}})()
    monkeypatch.setattr(tree, "run_tree", run_tree)
    monkeypatch.setattr(swarm_run.signal, "signal", lambda *a: None)
    monkeypatch.setenv("AXOR_RUNTIME", "codex")

    def ran(task: dict) -> dict:
        result.write_text(json.dumps({"asks": []}))
        monkeypatch.setenv("AXOR_RESULT", str(result))
        monkeypatch.setenv("AXOR_TASK", json.dumps(task))
        assert swarm_run._agent_main(str(tmp_path)) == 0
        return json.loads(result.read_text())
    assert ran({"program": "p", "workstream": "api"})["read"] == ["file:docs/old.md"]
    assert "read" not in ran({"program": "p", "review": {"workstream": "api"}})
