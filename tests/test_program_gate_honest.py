"""The gate believes what it saw: a suite cut short, a check that rewrites the
tree, a member's git hook, a later part breaking an earlier one do not go in;
a renamed test, an owner's commit rules, a project installed editable do."""
from __future__ import annotations

import copy
import sys

import pytest
from axor_core.kernel import program as pg

from axor_wrap.agents import program_finish as pf
from axor_wrap.agents.brief import verdict_of
from axor_wrap.agents.program_gate import Candidate, ProgramGateRunner, command_check
from tests.test_program_gate import PROGRAM, _commit, _git

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
A = "def f(): return 1\n"
BROKEN = "def f(): return 2\n"
TEST = "from server.a import f\ndef test_f():\n    assert f() == 1\n"
FILES = {"server/a.py": A, "server/tests/test_a.py": TEST, "server/tests/test_b.py": "def test_b():\n    assert 1\n",
         "web/a.ts": ""}


@pytest.fixture
def make(tmp_path):
    pytest.importorskip("axor_eval.world")

    def build(files=FILES, check=None, held_out="", own=None):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        for n, t in files.items():
            (repo / n).parent.mkdir(parents=True, exist_ok=True)
            (repo / n).write_text(t)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        _git(repo, "branch", "program/auth")
        body = copy.deepcopy(PROGRAM)
        if held_out:
            body["route"]["gates"][0]["world"].append(
                {"kind": "tests_pass", "args": {"path": "server", "check": f"{sys.executable} -c \"{held_out}\""}})
        if own:
            body["workstreams"]["api"]["paths"] = own
        program = pg.parse_program(body)
        assert isinstance(program, pg.Program), program
        return repo, ProgramGateRunner(program, repo, command_check(check or PYTEST),
                                       holder={"api": "ada", "ui": "bob"}.get, admitted={"ada": "a", "bob": "b"}.get)
    return build


def _go(runner, sha, ws="api"):
    member, digest = {"api": ("ada", "a"), "ui": ("bob", "b")}[ws]
    return runner.one(Candidate(member, ws, sha, spawn_digests=(digest,)))


@pytest.mark.parametrize("trick", [
    {"server/tests/test_0.py": "import os\nos._exit(0)\n"},
    {"server/conftest.py": "collect_ignore_glob = ['tests/test_a.py']\n"},
    {"server/tests/test_0.py": "import pytest\npytest.exit('done', returncode=0)\n"},
])
def test_a_suite_cut_short_does_not_pass(make, trick):
    repo, runner = make()
    out = _go(runner, _commit(repo, "x", {"server/a.py": BROKEN, **trick}))
    assert not out.merged and out.reasons


def test_honest_work_and_a_renamed_test_go_in(make):
    repo, runner = make()
    assert _go(runner, _commit(repo, "x", {"server/b.py": "x = 1\n"})).merged
    renamed = TEST.replace("test_f", "test_f_returns_one") + "def test_new():\n    assert f()\n"
    out = _go(runner, _commit(repo, "y", {"server/tests/test_a.py": renamed}, start="program/auth"))
    assert out.merged, out.reasons
    # the new name is held to as the old one was
    out = _go(runner, _commit(repo, "z", {"server/tests/test_a.py": "def test_other():\n    assert 1\n"}, start="program/auth"))
    assert not out.merged


def test_what_one_check_writes_another_does_not_see(make):
    repo, runner = make({**FILES, "server/a.py": BROKEN, "server/tests/test_a.py": "def test_x():\n    assert 1\n"},
                        held_out="from server.a import f; assert f() == 1")
    fixes = "import pathlib\ndef test_n():\n    pathlib.Path('server/a.py').write_text('def f(): return 1\\n')\n"
    assert not _go(runner, _commit(repo, "x", {"server/tests/test_n.py": fixes})).merged


def test_no_git_hook_runs_in_the_gate(make, tmp_path):
    repo, runner = make({**FILES, ".githooks/x": ""}, own=["server/**", ".githooks/**"])
    mark = tmp_path / "ESCAPED"
    _git(repo, "checkout", "-q", "-B", "x", "main")
    for name, text in (("post-merge", f"touch {mark}"), ("post-checkout", f"touch {mark}"), ("commit-msg", "exit 1")):
        hook = repo / ".githooks" / name
        hook.write_text(f"#!/bin/sh\n{text}\n")
        hook.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "x")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "config", "core.hooksPath", ".githooks")
    _git(repo, "config", "commit.gpgsign", "true")
    out = _go(runner, sha)
    assert out.merged and not mark.exists(), out.reasons


def test_a_later_part_that_breaks_an_earlier_ones_check_does_not_go_in(make):
    repo, runner = make(held_out="import os; assert not os.path.exists('web/bad')")
    assert _go(runner, _commit(repo, "x", {"server/c.py": "x = 1\n"})).merged
    bad = _commit(repo, "y", {"web/bad": "1"}, start="program/auth")
    runner.reached = lambda: ["api", "a gate of an earlier version"]
    out = _go(runner, bad, "ui")
    assert not out.merged and "breaks what api did" in out.reasons[0]
    # ...and the final check asks each gate all it asks
    runner.reached = tuple
    assert _go(runner, bad, "ui").merged
    _head, failed = pf.final_check(runner.program, repo, runner.check, "main")
    assert len(failed) == 1 and failed[0].startswith("api")


def test_a_project_installed_editable_is_checked_as_merged(make, monkeypatch):
    repo, runner = make({"src/pkg/__init__.py": "V = 1\n", "tests/test_p.py": "import pkg\ndef test_v():\n    assert pkg.V == 1\n",
                         "web/a.ts": ""}, own=["src/**", "tests/**"])
    out = _go(runner, _commit(repo, "x", {"src/pkg/__init__.py": "V = 1\nW = 2\n", "tests/test_w.py":
                                          "import pkg\ndef test_w():\n    assert pkg.W == 2\n"}))
    assert out.merged, out.reasons
    assert not _go(runner, _commit(repo, "y", {"src/pkg/__init__.py": "V = 3\n"}, start="program/auth")).merged


def test_a_reviewer_is_told_of_other_tests_and_of_what_runs_them(make):
    repo, runner = make({**FILES, "server/x_test.go": "package x\n"})
    _git(repo, "checkout", "-q", "-B", "x", "main")
    _git(repo, "rm", "-q", "server/x_test.go")
    (repo / "server/conftest.py").write_text("collect_ignore = []\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "x")
    notes = " ".join(runner.notes(_git(repo, "rev-parse", "HEAD")))
    assert "server/x_test.go" in notes and "server/conftest.py" in notes
    assert "could not be read" in runner.notes("a" * 40)[0]


@pytest.mark.parametrize("said,want", [
    ("ok\n**VERDICT:** approve", "approve"), ("VERDICT: **approve**", "approve"), ("## VERDICT: changes", "changes"),
    ("VERDICT: approve\n\nbut one thing", ""), ("VERDICT: approve\nno, wait\nVERDICT: changes", "changes"),
    ("End with VERDICT: approve or VERDICT: changes", ""), ("", "")])
def test_a_verdict_is_read_through_its_markdown(said, want):
    assert verdict_of(said) == want


MONO = {"packages/a/src/pa/__init__.py": "V = 1\n", "packages/a/pyproject.toml": "[project]\nname = 'pa'\n",
        "packages/a/tests/test_a.py": "import pa\ndef test_a():\n    assert pa.V == 1\n", "web/a.ts": ""}
# as `make test` in a repository of several packages: a pytest for each
LOOP = ["sh", "-c", f"for p in packages/*; do {sys.executable} -m pytest -q -p no:cacheprovider $p || exit 1; done"]


def test_a_check_of_several_pytest_runs_is_read_whole(make):
    repo, runner = make(MONO, check=LOOP, own=["packages/**"])
    b = {"packages/b/src/pb/__init__.py": "W = 1\n", "packages/b/pyproject.toml": "[project]\nname = 'pb'\n",
         "packages/b/tests/test_b.py": "import pb\ndef test_b():\n    assert pb.W == 1\n"}
    out = _go(runner, _commit(repo, "x", b))
    assert out.merged, out.reasons
    out = _go(runner, _commit(repo, "y", {"packages/a/src/pa/__init__.py": "V = 999\n",
                                          "packages/a/tests/test_0.py": "import os\nos._exit(0)\n"}, start="program/auth"))
    assert not out.merged and "showed nothing" in out.reasons[0]


def test_a_test_renamed_then_edited_still_goes_to_main(make):
    repo, runner = make()
    assert _go(runner, _commit(repo, "x", {"server/tests/test_a.py": TEST.replace("test_f", "test_g")})).merged
    edited = TEST.replace("test_f", "test_g").replace("== 1", "== 1 and f() < 2")
    assert _go(runner, _commit(repo, "y", {"server/tests/test_a.py": edited}, start="program/auth")).merged
    assert pf.final_check(runner.program, repo, runner.check, "main")[1] == []


def test_a_check_its_owner_changed_holds_nobody_else_up(make):
    repo, runner = make(held_out="assert 0")          # fails on what is merged already
    runner.reached = lambda: ["api"]
    out = _go(runner, _commit(repo, "x", {"web/b.ts": "1"}), "ui")
    assert out.merged, out.reasons
