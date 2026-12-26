"""The swarm goes on after what a laptop does to it: sleep, a kill, a disk that
is full, a file name that is no text, a git hook that fails."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from axor_wrap.agents import swarm_run
from axor_wrap.agents.signed import OrgTrust
from axor_wrap.agents.swarm_gateway import Inbox
from tests import test_solo, test_swarm_run
from tests.test_program_gate import _commit, _git
from tests.test_swarm_run import _spawn

world = test_swarm_run.world
solo = test_solo.solo


def _task_lane(host):
    docs = host._documents
    host._documents = lambda: (docs(), setattr(host, "task_lanes", {"answers"}))


def _host(world, tmp_path, hook=""):
    _owner, signer, host, plane, started, _clock = world
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("a")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "b")
    if hook:
        at = repo / ".git/hooks/post-checkout"
        at.parent.mkdir(exist_ok=True)
        at.write_text(hook)
        at.chmod(0o755)
    host.workdir, host.inbox = repo, Inbox(tmp_path / "inbox.json")
    _task_lane(host)
    host.inbox.add("k1", "program-bot", "answers", json.dumps(
        {"program": "bot", "workstream": "api", "member": "ada", "paths": ["src/**"],
         "feature": "f", "gates": ["api"]}))
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    return repo, started


def test_a_file_name_that_is_no_text_stops_nothing(world, tmp_path):
    _owner, _signer, host, plane, _started, _clock = world
    repo, started = _host(world, tmp_path)
    tree = Path(started[0].env["AXOR_WORKTREE"])
    (tree / "src").mkdir()
    (tree / "src/x.py").write_text("work")
    try:
        open(os.fsencode(tree) + b"/caf\xe9.txt", "w").close()
    except OSError:
        pytest.skip("this file system takes no such name")
    started[0].code = 0
    before = len(plane["reports"])
    host.step()
    assert len(plane["reports"]) == before + 1
    item = host.inbox.all()[0][1]
    sha = item["result"]["digest"].removeprefix("git:")
    assert item["status"] == "done" and _git(repo, "show", f"{sha}:src/x.py") == "work"


def test_a_hook_that_fails_never_puts_the_agent_in_the_owners_checkout(world, tmp_path):
    _repo, started = _host(world, tmp_path, hook="#!/bin/sh\nexit 1\n")
    assert started[0].env["AXOR_WORKTREE"]


def test_no_worktree_is_a_failed_attempt_not_a_run_in_the_owners_checkout(world, tmp_path, monkeypatch):
    host = world[2]
    monkeypatch.setattr(host, "_tree", lambda *a: None)
    _repo, started = _host(world, tmp_path)
    assert started == [] and "no worktree" in host.inbox.all()[0][1]["result"]["why"]


def test_a_killed_hosts_commits_are_what_the_next_attempt_starts_from(world, tmp_path):
    owner, signer, host, plane, started, clock = world
    repo, _ = _host(world, tmp_path)
    tree = Path(started[0].env["AXOR_WORKTREE"])
    (tree / "src").mkdir()
    (tree / "src/x.py").write_text("work")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "its commit")
    again = swarm_run.SwarmHost(OrgTrust(owner["pinned"], tmp_path / "t2.json"), "bot", "h1", "laptops", 2,
                                host.call, host.start, clock=clock, cursor_path=tmp_path / "cursor.json",
                                inbox=Inbox(tmp_path / "inbox.json"), workdir=repo)
    _task_lane(again)
    assert not tree.exists()
    signer.fenced("answers/default/0", 1)
    plane["orders"] = [{"pub": 9, "kind": "spawn_order", "signed": signer.sign(_spawn(attempt=2))["signed"]}]
    again.step()
    assert (Path(started[-1].env["AXOR_WORKTREE"]) / "src/x.py").read_text() == "work"


def test_one_process_runs_a_program(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    held = swarm_run.only_one("bot")
    code = "from axor_wrap.agents.swarm_run import only_one; print(only_one('bot') is None)"

    def other() -> str:
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()

    assert other() == "True"
    held.close()
    assert other() == "False"


def _running(make):
    s = make()
    now = [time.time()]
    s.service.clock = lambda: now[0]
    s.gateway.server.start()
    s.service.start()
    s.join()
    s.service.step()
    return s, now


def _finish(s, repo):
    inbox = s.gateway.inbox
    key, item = inbox.take("build", "b0")
    ws = json.loads(item["text"])["workstream"]
    sha = _commit(repo, "w", {f"{'server' if ws == 'api' else 'web'}/on": "x"}, start="program/auth")
    inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
    s.gateway.step()
    return ws, sha


def test_work_a_sleeping_laptop_holds_is_not_given_out_twice(solo):
    make, repo = solo
    s, now = _running(make)
    try:
        now[0] += 9 * 3600
        s.service.step()
        assert {leg.attempt for leg in s.service.pgw.legs.values()} == {1}
        assert len(s.gateway.inbox.all()) == 2
        ws, sha = _finish(s, repo)
        s.service.step()
        assert s.service.heads == {ws: sha}
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_review_its_reviewer_lost_is_asked_anew(solo):
    make, repo = solo
    s, _now = _running(make)
    try:
        ws, _ = _finish(s, repo)
        s.service.step()
        s.service.step()
        task = s.service.pending[ws]["task"]
        s.gateway.server._tasks.pop(("program-auth", task.task_id))
        s.service.step()
        s.service.step()
        assert s.service.pending[ws]["task"] not in (None, task)
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_full_disk_under_the_board_loses_no_result(solo, monkeypatch):
    make, repo = solo
    s, _now = _running(make)
    try:
        ws, _ = _finish(s, repo)

        def full(*_a, **_k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(s.service.board, "member_post", full)
        s.service.step()
        assert ws in s.service.pending
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_task_given_to_another_stops_its_agent(world, tmp_path):
    host = world[2]
    _repo, started = _host(world, tmp_path)
    host.inbox.drop("k1")
    host.step()
    assert started[0].code == -15 and host.inbox.all()[0][1]["status"] == "cancelled"


def test_a_review_whose_words_are_lost_approves_nothing(world, tmp_path):
    host = world[2]
    _repo, started = _host(world, tmp_path)
    agent = next(iter(host.agents.values()))
    agent.task = {**agent.task, "review": {"workstream": "api"}}
    agent.result.unlink()
    assert host._finished(agent, 0)["verdict"] == ""
