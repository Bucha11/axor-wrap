"""Plan PG4, PG11 step 6: the program ends on the owner's approval of the
commit every gate passed at, and only then does one PR go to main."""
from __future__ import annotations

import copy
import subprocess
import sys

import pytest
from axor_core.kernel import program as pg

from axor_wrap import keys as kk
from axor_wrap.agents import program_finish as pf
from axor_wrap.agents.program_gate import command_check
from tests.test_program_gate import CHECK, PROGRAM, _commit, _git


class _Run:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kw):
        self.calls.append(argv)
        out = "https://github.com/acme/app/pull/7" if argv[0] == "gh" else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def program_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    keys = kk.init("acme", "ada")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text(CHECK)
    (repo / "server").mkdir()
    (repo / "server" / "a.py").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    head = _commit(repo, "program/auth", {"server/b.py": "x"})
    program = pg.parse_program(copy.deepcopy(PROGRAM))
    return keys, program, repo, head


def test_pg11_the_owner_approves_the_head_every_gate_passed_at_and_one_pr_opens(program_repo):
    keys, program, repo, head = program_repo
    run, asked = _Run(), []
    url = pf.finish(keys, program, repo, command_check([sys.executable, "check.py"]),
                    approve=lambda h, stat: asked.append((h, stat)) or True, run=run)
    assert url.endswith("/pull/7") and asked[0][0] == head
    push, pr = run.calls
    assert push[-2:] == ["origin", f"{head}:refs/heads/program/auth"]
    assert pr[:2] == ["gh", "pr"] and "--base" in pr and "main" in pr


def test_pg11_a_failing_gate_or_no_approval_ends_nothing(program_repo):
    keys, program, repo, _head = program_repo
    run = _Run()
    with pytest.raises(SystemExit, match="not approved"):
        pf.finish(keys, program, repo, command_check([sys.executable, "check.py"]),
                  approve=lambda *_: False, run=run)
    _commit(repo, "program/auth", {"server/on": "1", "web/on": "1"}, start="program/auth")
    with pytest.raises(SystemExit, match="does not pass"):
        pf.finish(keys, program, repo, command_check([sys.executable, "check.py"]),
                  approve=lambda *_: True, run=run)
    assert run.calls == []


def test_from_a_phone_what_is_shown_is_what_goes_to_main(program_repo, monkeypatch):
    """The laptop shows the head and what it changes; the yes starts the checks
    at that head, in a process of its own."""
    from types import SimpleNamespace

    from axor_wrap.agents import program_run, programs_here

    keys, program, repo, head = program_repo
    monkeypatch.setattr(program_run, "gateway_for", lambda *_a, **_k: SimpleNamespace(program=program))
    started = []
    monkeypatch.setattr(programs_here, "finish", lambda entry, sha: started.append((entry["check"], sha)))
    request = {"id": "r1", "kind": "finish"}

    def call(method, path, body):
        return {"requests": [request]} if method == "GET" else None

    with pytest.raises(SystemExit, match="does not run on this computer"):
        kk.sign_request(call, keys, "auth", "r1", True)
    programs_here.keep({"program": "auth", "swarm": "auth", "checkout": str(repo), "check": "true", "seq": 1})
    said = kk.show_request(call, keys, "auth", "r1")
    assert any(head in line for line in said) and any("server/b.py" in line for line in said)
    assert started == [] and said == kk.show_request(call, keys, "auth", "r1")
    assert kk.sign_request(call, keys, "auth", "r1", lambda lines: lines == said)
    assert started == [("true", head)]
    _commit(repo, "program/auth", {"server/c.py": "y"}, start="program/auth")
    assert kk.show_request(call, keys, "auth", "r1") != said
