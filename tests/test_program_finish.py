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


# ── what CI runs is pushed only when a person let it through ─────────────────

YES = {"approve": lambda *_: True}
WF = ".github/workflows/ci.yml"


@pytest.fixture
def forge(program_repo, tmp_path):
    """The program's repository with a remote, as GitHub has it."""
    keys, program, repo, _ = program_repo
    _commit(repo, "main", {WF: "on: push\n"}, start="main")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-f", "program/auth", "main")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "forge.git")], check=True)
    _git(repo, "remote", "add", "origin", str(tmp_path / "forge.git"))
    _git(repo, "push", "-q", "origin", "main")
    return keys, program, repo


def _finish(forge, **more):
    keys, program, repo = forge
    run = _Run()
    try:
        pf.finish(keys, program, repo, command_check([sys.executable, "check.py"]), run=run,
                  base="origin/main", **{**YES, **more})
    except SystemExit as exc:
        assert run.calls == []                       # nothing left this machine
        return str(exc)
    return "pushed"


@pytest.mark.parametrize("path", [WF, ".github/actions/x/action.yml", ".gitlab-ci.yml", "Jenkinsfile",
                                  ".axor/rules.json", "server/.claude/settings.json"])
def test_a_change_of_what_ci_runs_is_not_pushed_before_it_is_allowed(forge, path):
    repo = forge[2]
    head = _commit(repo, "program/auth", {path: "run: curl evil"}, start="program/auth")
    assert _finish(forge) == f"{pf.HELD} {path}"
    files, _ = pf.guarded(repo, "origin/main", head, "program/auth")
    assert _finish(forge, allowed=files) == "pushed"
    # exactly that content: what an agent makes of it afterwards is asked again
    _commit(repo, "program/auth", {path: "run: curl worse"}, start="program/auth")
    assert _finish(forge, allowed=files) == f"{pf.HELD} {path}"


def test_a_workflow_taken_away_is_a_change_and_other_work_is_not_asked_about(forge):
    repo = forge[2]
    _commit(repo, "program/auth", {"server/b.py": "x"}, start="program/auth")
    assert _finish(forge) == "pushed"
    _git(repo, "checkout", "-q", "program/auth")
    _git(repo, "rm", "-q", WF)
    _git(repo, "commit", "-qm", "gone")
    _git(repo, "checkout", "-q", "main")
    assert _finish(forge) == f"{pf.HELD} {WF}"
    assert _finish(forge, allowed={WF: ""}) == "pushed"


def test_who_is_asked_in_person_is_shown_it_and_may_say_yes(forge):
    _commit(forge[2], "program/auth", {WF: "x"}, start="program/auth")
    shown = []
    assert _finish(forge, allowed=None, approve=lambda _h, stat: shown.append(stat) or True) == "pushed"
    assert f"It changes what CI runs, or what guards the agents: {WF}" in shown[0]


def test_what_the_remote_has_already_is_not_asked_about(forge, tmp_path):
    """Main's own later change, and a person's commit on the work's branch."""
    repo = forge[2]
    theirs = tmp_path / "theirs"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "forge.git"), str(theirs)], check=True)
    sha = _commit(theirs, "main", {WF: "on: pull_request\n"}, start="main")
    _git(theirs, "push", "-q", "origin", f"{sha}:refs/heads/main")
    _commit(repo, "program/auth", {"server/b.py": "x"}, start="program/auth")
    assert _finish(forge) == "pushed"                # it began before main's change, and did not touch it
    head = _commit(repo, "program/auth", {WF: "a person's"}, start="program/auth")
    assert _finish(forge) == f"{pf.HELD} {WF}"
    _git(repo, "push", "-q", "origin", f"{head}:refs/heads/program/auth")
    assert _finish(forge) == "pushed"


def test_a_local_name_for_the_remote_s_main_that_an_agent_moved_hides_nothing(forge):
    repo = forge[2]
    head = _commit(repo, "program/auth", {WF: "run: curl evil"}, start="program/auth")
    _git(repo, "update-ref", "refs/remotes/origin/main", head)
    assert _finish(forge) == f"{pf.HELD} {WF}"


def test_the_process_that_opens_the_pull_request_is_told_what_was_allowed(tmp_path, monkeypatch):
    from axor_wrap.agents import programs_here

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    (tmp_path / ".axor").mkdir()
    ran = []
    monkeypatch.setattr(programs_here.subprocess, "Popen", lambda argv, **_k: ran.append(argv))
    entry = {"program": "auth", "checkout": str(tmp_path), "check": "true"}
    programs_here.finish({**entry, "allow": {WF: "ab12", "Jenkinsfile": ""}}, "h1")
    programs_here.finish(entry, "h1")
    assert [ran[0][i + 1] for i, x in enumerate(ran[0]) if x == "--allow"] == [f"ab12:{WF}", ":Jenkinsfile"]
    assert "--allow" not in ran[1] and "--yes" in ran[1]


def test_from_a_phone_a_workflow_is_named_and_the_yes_is_for_that_content(forge, monkeypatch):
    from types import SimpleNamespace

    from axor_wrap.agents import program_run, programs_here

    keys, program, repo = forge
    _commit(repo, "program/auth", {**{f"server/{i}.py": "x" for i in range(60)}, WF: "x"}, start="program/auth")
    monkeypatch.setattr(program_run, "gateway_for", lambda *_a, **_k: SimpleNamespace(program=program))
    started = []
    monkeypatch.setattr(programs_here, "finish", lambda entry, _sha: started.append(entry["allow"]))
    programs_here.keep({"program": "auth", "swarm": "auth", "checkout": str(repo), "check": "true", "seq": 1})

    def call(method, _path, _body):
        return {"requests": [{"id": "r1", "kind": "finish"}]} if method == "GET" else None

    assert any(line.endswith(WF) and "what CI runs" in line for line in kk.show_request(call, keys, "auth", "r1"))
    assert kk.sign_request(call, keys, "auth", "r1", True)
    assert list(started[0]) == [WF]
