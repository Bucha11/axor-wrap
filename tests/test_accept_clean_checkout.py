"""Acceptance on a clean checkout (plan G2): a child's own worktree never
decides its verdict, and what is merged is the commit that was checked.
Real git in temporary folders."""
from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap.agents.checks import check_of
from axor_wrap.agents.tree import TreeSpecError, parse_tree
from axor_wrap.agents.worktrees import eval_ref, run_accept, run_check


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def _q(exe: str) -> str:
    return f'"{exe}"' if os.name == "nt" else shlex.quote(exe)


CHECK = f"{_q(sys.executable)} check.py"


def _repo(tmp: Path) -> tuple[Path, str]:
    """src/value.py must return 2; check.py (the eval) asserts it."""
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "ada@acme.io")
    git(repo, "config", "user.name", "Ada")
    (repo / "src").mkdir()
    (repo / "src" / "value.py").write_text("VALUE = 1\n")
    (repo / "check.py").write_text(
        "import sys\nsys.path.insert(0, 'src')\nimport value\n"
        "sys.exit(0 if value.VALUE == 2 else 1)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def _child_commit(repo: Path, base: str, files: dict[str, str]) -> str:
    git(repo, "checkout", "-q", "-b", "child", base)
    for name, text in files.items():
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "child")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_a_child_that_rewrites_the_check_still_fails_acceptance(tmp_path) -> None:
    repo, base = _repo(tmp_path)
    # the child leaves the code wrong and makes the check always pass
    sha = _child_commit(repo, base, {"check.py": "import sys\nsys.exit(0)\n"})

    git(repo, "checkout", "-q", sha)
    own = asyncio.run(run_check(CHECK, repo))               # in its own tree: green
    git(repo, "checkout", "-q", "main")
    assert own["ok"]

    result = asyncio.run(run_accept(repo, sha, base, CHECK, eval_files=("check.py",)))
    assert not result["ok"]
    assert result["at_sha"] == sha
    assert result["touched_eval_files"] == ["check.py"]
    # the checkout is gone, and the repo's own tree untouched
    assert len(git(repo, "worktree", "list").splitlines()) == 1
    assert "sys.exit(0)\n" not in (repo / "check.py").read_text()


def test_a_real_fix_passes_on_a_clean_checkout(tmp_path) -> None:
    repo, base = _repo(tmp_path)
    sha = _child_commit(repo, base, {"src/value.py": "VALUE = 2\n"})
    result = asyncio.run(run_accept(repo, sha, base, CHECK, eval_files=("check.py",)))
    assert result["ok"] and result["touched_eval_files"] == []
    assert result["eval_ref"] == eval_ref(repo, base, CHECK, ("check.py",))


def test_a_new_eval_file_the_child_adds_is_removed(tmp_path) -> None:
    """A conftest.py the base did not have cannot steer the check either."""
    repo, base = _repo(tmp_path)
    sha = _child_commit(repo, base, {"conftest.py": "raise SystemExit(0)\n"})
    result = asyncio.run(run_accept(repo, sha, base, CHECK,
                                    eval_files=("check.py", "conftest.py")))
    assert result["touched_eval_files"] == ["conftest.py"] and not result["ok"]


def test_the_eval_ref_changes_with_the_command_or_the_eval_files(tmp_path) -> None:
    repo, base = _repo(tmp_path)
    ref = eval_ref(repo, base, CHECK, ("check.py",))
    assert ref == eval_ref(repo, base, CHECK, ("check.py",))
    assert ref != eval_ref(repo, base, CHECK + " -v", ("check.py",))
    (repo / "check.py").write_text("import sys\nsys.exit(1)\n")
    git(repo, "commit", "-qam", "stricter check")
    assert ref != eval_ref(repo, git(repo, "rev-parse", "HEAD"), CHECK, ("check.py",))


def test_the_merged_commit_is_the_one_that_was_checked(tmp_path) -> None:
    """A branch that moves after its check is merged at the checked commit."""
    from axor_wrap.agents.worktrees import Attempt, TreeGit

    repo, base = _repo(tmp_path)
    checked = _child_commit(repo, base, {"src/value.py": "VALUE = 2\n"})
    git(repo, "checkout", "-q", "child")
    (repo / "src" / "value.py").write_text("VALUE = 3  # after the check\n")
    git(repo, "commit", "-qam", "later")
    git(repo, "checkout", "-q", "main")

    tg = TreeGit.start(repo, "tree-abcd1234", check="")
    a = Attempt("attempt", 1, "child", repo, base, repo, head=checked,
                check={"ok": True, "at_sha": checked})
    assert tg.merge(a)
    merged = (tg.path / "src" / "value.py").read_text()
    assert merged == "VALUE = 2\n"


def test_check_of_names_the_commit_it_ran_at() -> None:
    out = check_of("pytest -q", "3 passed", failed=False, at_sha="abc123")
    assert out["at_sha"] == "abc123"
    assert "at_sha" not in check_of("pytest -q", "3 passed", failed=False)


@pytest.mark.parametrize("accept", [
    {"command": ""},
    {"command": "pytest", "on_reject": "merge_anyway"},
    {"command": "pytest", "eval_files": ["../outside"]},
    {"command": "pytest", "surprise": 1},
    "pytest",
])
def test_a_bad_accept_is_refused(accept) -> None:
    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "nodes": {"w": {"agent": "claude-code", "accept": accept}}})


def test_accept_needs_a_write_node() -> None:
    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "nodes": {"r": {"agent": "claude-code", "access": "read",
                                                 "accept": {"command": "pytest"}}}})
    spec = parse_tree({"task": "t", "nodes": {"w": {"agent": "claude-code",
                                                    "accept": {"command": "pytest -q"}}}})
    assert spec.nodes[0].accept == {"command": "pytest -q"}


# ── the ways a child could still steer it (review of G2) ──────────────────────

RUNNER = f"{_q(sys.executable)} tests/run.py"


def _repo_with_tests(tmp: Path) -> tuple[Path, str]:
    """tests/test_a.py fails until VALUE == 2; tests/run.py runs every test file
    and fails when there is none."""
    repo, _ = _repo(tmp)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text(
        "import sys\nsys.path.insert(0, 'src')\nimport value\nassert value.VALUE == 2\n")
    (repo / "tests" / "run.py").write_text(
        "import pathlib, runpy, sys\n"
        "files = sorted(pathlib.Path('tests').glob('test_*.py'))\n"
        "if not files: sys.exit(2)\n"
        "for f in files: runpy.run_path(str(f))\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    return repo, git(repo, "rev-parse", "HEAD")


def _child(repo: Path, base: str, *commands: list[str], files: dict | None = None) -> str:
    git(repo, "checkout", "-q", "-b", "child", base)
    for cmd in commands:
        git(repo, *cmd)
    for name, text in (files or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "child")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_renaming_a_failing_test_out_of_the_eval_folder_does_not_hide_it(tmp_path) -> None:
    repo, base = _repo_with_tests(tmp_path)
    sha = _child(repo, base, ["mv", "tests/test_a.py", "src/helper.py"],
                 files={"tests/test_ok.py": "pass\n"})
    result = asyncio.run(run_accept(repo, sha, base, RUNNER))
    assert not result["ok"]
    assert "tests/test_a.py" in result["touched_eval_files"]


def test_deleting_the_whole_eval_folder_does_not_hide_it(tmp_path) -> None:
    repo, base = _repo_with_tests(tmp_path)
    sha = _child(repo, base, ["rm", "-rq", "tests"], files={"t/test_ok.py": "pass\n"})
    result = asyncio.run(run_accept(repo, sha, base, RUNNER))
    assert not result["ok"]
    assert {"tests/test_a.py", "tests/run.py"} <= set(result["touched_eval_files"])


def test_an_eval_file_under_an_unusual_path_is_still_caught(tmp_path) -> None:
    repo, base = _repo_with_tests(tmp_path)
    sha = _child(repo, base, files={"é dir/conftest.py": "x = 1\n",
                                    "src/value.py": "VALUE = 2\n"})
    result = asyncio.run(run_accept(repo, sha, base, RUNNER))
    assert result["touched_eval_files"] == ["é dir/conftest.py"]
    assert result["ok"]                                    # the real fix still passes


def test_a_git_failure_is_a_rejection_not_a_crash(tmp_path) -> None:
    repo, base = _repo(tmp_path)
    result = asyncio.run(run_accept(repo, "0" * 40, base, CHECK))
    assert not result["ok"] and "clean checkout" in result["tail"]


def test_tests_in_a_sub_folder_are_part_of_the_eval_ref(tmp_path) -> None:
    from axor_wrap.agents.worktrees import is_eval_path

    assert is_eval_path("pkg/sub/tests/test_x.py", ("tests",))
    assert is_eval_path("a/b/conftest.py", ("conftest.py",))
    assert not is_eval_path("src/testsuite.py", ("tests",))
    repo, _ = _repo(tmp_path)
    (repo / "pkg" / "tests").mkdir(parents=True)
    (repo / "pkg" / "tests" / "test_x.py").write_text("assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "sub tests")
    one = git(repo, "rev-parse", "HEAD")
    (repo / "pkg" / "tests" / "test_x.py").write_text("assert False\n")
    git(repo, "commit", "-qam", "changed")
    two = git(repo, "rev-parse", "HEAD")
    assert eval_ref(repo, one, CHECK) != eval_ref(repo, two, CHECK)
