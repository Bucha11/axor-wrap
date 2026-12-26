"""A swarm's work starts at the remote's default branch, whatever its name and
as it is now, and its pull request goes there."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import base_branch, factory, program_plan, programs_here, swarm_run
from axor_wrap.agents import program_finish as pf
from axor_wrap.agents.program_gate import command_check
from tests import test_program_finish, test_solo
from tests.test_program_finish import _Run
from tests.test_program_gate import _git
from tests.test_programs_here import _launch

pytestmark = pytest.mark.skipif(os.name == "nt", reason="a swarm's program does not run on Windows")
solo, program_repo = test_solo.solo, test_program_finish.program_repo


def _forge(repo, name="master"):
    """A remote whose default branch is ``name``, of what ``repo`` has in main,
    and a way for somebody else to push a commit there. ``repo`` keeps no main."""
    at, theirs = repo.parent / "forge.git", repo.parent / "theirs"
    subprocess.run(["git", "init", "-q", "--bare", "-b", name, str(at)], check=True)
    _git(repo, "branch", "-f", name, "main")
    _git(repo, "checkout", "-q", name)
    _git(repo, "branch", "-D", "main")
    _git(repo, "remote", "add", "origin", str(at))
    _git(repo, "push", "-q", "origin", name)
    subprocess.run(["git", "clone", "-q", str(at), str(theirs)], check=True)

    def push(file: str, branch: str = name) -> str:
        _git(theirs, "checkout", "-q", "-B", branch)
        (theirs / file).write_text("theirs")
        _git(theirs, "add", "-A")
        _git(theirs, "commit", "-q", "-m", file)
        _git(theirs, "push", "-q", "origin", branch)
        return _git(theirs, "rev-parse", "HEAD")
    return at, push


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def test_it_is_the_remote_s_default_branch_as_it_is_now(repo):
    at, push = _forge(repo)
    new = push("b")
    got = base_branch.look(repo)
    assert got == ("origin/master", "master", True, "") and _git(repo, "rev-parse", got.ref) == new
    _git(repo, "remote", "set-head", "origin", "master")
    push("c", "trunk")                                # and it is another one from now on
    _git(at, "symbolic-ref", "HEAD", "refs/heads/trunk")
    assert base_branch.look(repo).ref == "origin/trunk"
    assert factory.GitHub().branch(str(repo), "program/x") == "origin/trunk"
    assert _git(repo, "rev-parse", "program/x") == _git(repo, "rev-parse", "origin/trunk")


def test_a_clone_of_one_branch_gets_the_one_it_is_asked_for(repo, tmp_path):
    at, push = _forge(repo)
    new = push("b", "develop")
    one = tmp_path / "one"
    subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "master", str(at), str(one)], check=True)
    assert base_branch.look(one, "origin/develop").ref == "origin/develop"
    assert _git(one, "rev-parse", "origin/develop") == new
    with pytest.raises(ValueError, match="did not give its branch gone"):
        base_branch.look(one, "origin/gone")


def test_what_the_remote_does_not_have_is_said(repo):
    at, push = _forge(repo)
    push("b")
    (repo / "mine").write_text("mine")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "mine")
    assert "1 commit of master on this computer is not on origin" in base_branch.look(repo).note
    assert swarm_run.git_main(repo)() == _git(repo, "rev-parse", "origin/master") != _git(repo, "rev-parse", "master")
    at.rename(at.with_name("away"))
    got = base_branch.look(repo)
    assert got.ref == "origin/master" and not got.now and "origin did not answer" in got.note
    assert swarm_run.git_main(repo)() == ""           # no merge onto what may be long past


def test_without_a_remote_it_is_the_checkout_s_own(repo, tmp_path):
    assert base_branch.look(repo) == ("main", "main", True, "")
    _git(repo, "branch", "-m", "main", "trunk")
    assert base_branch.look(repo).ref == "trunk"
    assert base_branch.look(repo, "refs/heads/trunk") == ("refs/heads/trunk", "trunk", True, "")
    with pytest.raises(ValueError, match="no remote origin"):
        base_branch.look(repo, "origin/main")
    _git(repo, "checkout", "-q", "-b", "program/x")   # a program's branch is nobody's start
    with pytest.raises(ValueError, match="no main branch"):
        base_branch.look(repo)
    empty = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)
    with pytest.raises(ValueError, match="no main branch"):
        base_branch.look(empty)
    assert swarm_run.git_main(empty)() == "" == swarm_run.git_main(None)()


def test_every_start_goes_on_from_what_the_remote_has_now(solo):
    make, repo = solo
    _, push = _forge(repo)
    first = push("b")
    make()
    assert _git(repo, "rev-parse", "program/auth") == first
    assert subprocess.run(["git", "-C", str(repo), "config", "branch.program/auth.merge"],
                          check=False).returncode       # a push there never goes to master
    second = push("c")
    s = make()
    assert _git(repo, "rev-parse", "program/auth") == second == s.signer.main_sha()


def test_the_checkpoints_are_drafted_on_the_code_the_agents_start_at(repo, monkeypatch):
    _, push = _forge(repo)
    push("b")
    seen = []

    def ask(_agent, _prompt, work, *, role):
        seen.extend(sorted(p.name for p in work.iterdir() if p.name != ".git"))
        return json.dumps({"parts": {"api": {"checks": ["true"]}}})

    monkeypatch.setattr(program_plan, "ask_once", ask)
    monkeypatch.setattr(program_plan.try_out, "available", lambda: False)
    program_plan.draft_plan({"workstreams": {"api": ["src/**"]}, "check": "true", "feature": "f"}, repo)
    assert seen == ["a", "b"]


def test_a_start_says_and_keeps_where_its_work_begins(repo, tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    keys = kk.init("acme", "ada")
    _, push = _forge(repo)
    push("b", "develop")
    ask = _launch(repo)

    def call(method, path, _body):
        if method == "POST":
            return {}
        return {"requests": [ask], "slots": []} if path == "/v1/swarms/bot" else {"spec": None, "commands": []}

    def start() -> str:
        said: list[str] = []
        assert kk.sign_request(call, keys, "bot", "r1", lambda lines: said.extend(lines) or True)
        return "\n".join(said)

    said = start()
    assert "it starts at origin/master" in said and "master only by your PR" in said
    [run] = programs_here.entries()
    argv = programs_here.command(run)
    assert argv[argv.index("--branch-from") + 1] == "origin/master"
    # an issue's work, started again from the page, stays on the branch its factory was given
    programs_here.keep({**run, "issue": 7, "base": "origin/develop"})
    assert "it starts at origin/develop" in start() and programs_here.entries()[0]["base"] == "origin/develop"


def test_the_pull_request_goes_to_the_default_branch(program_repo, monkeypatch):
    keys, program, repo, head = program_repo
    _forge(repo)
    from axor_wrap.agents import program_run

    monkeypatch.setattr(program_run, "gateway_for", lambda *_a, **_k: SimpleNamespace(program=program))
    started = []
    monkeypatch.setattr(programs_here, "finish", lambda entry, sha: started.append((entry["base"], sha)))
    programs_here.keep({"program": "auth", "swarm": "auth", "checkout": str(repo), "check": "true", "seq": 1})
    said: list[str] = []
    call = lambda method, *_: {"requests": [{"id": "r1", "kind": "finish"}]} if method == "GET" else None  # noqa: E731
    assert kk.sign_request(call, keys, "auth", "r1", lambda lines: said.extend(lines) or True)
    assert "program auth to master:" in said[0] and started == [("origin/master", head)]
    run = _Run()
    pf.finish(keys, program, repo, command_check([sys.executable, "check.py"]), approve=lambda *_: True, run=run)
    pr = next(c for c in run.calls if c[:3] == ["gh", "pr", "create"])
    assert pr[pr.index("--base") + 1] == "master"
