"""Plan E6 at the parent's runner: the eval is measured, not only run.

A baseline run on the workspace from before the change, and planted defects
(``*.patch`` outside the workspace) applied to the child's commit: the share
the eval catches is ``eval_strength``."""
from __future__ import annotations

import sys

import pytest

from axor_wrap.agents.accept import (
    AcceptError,
    CommandAcceptor,
    check_workspace,
    parse_accept,
    snapshot,
    spec_for,
)
from tests.test_accept import _commit, _git, repo  # noqa: F401 - fixture

SOLUTION = "def f(x):\n    return x * x\n"
# a check that covers one case: it misses a defect that keeps f(3) right
CHECK = "from solution import f\nraise SystemExit(0 if f(3) == 9 else 1)\n"


def _patch(repo, new: str) -> str:  # noqa: F811
    """A planted defect: the diff from SOLUTION to ``new`` in solution.py."""
    (repo / "solution.py").write_text(new)
    diff = _git(repo, "diff", "solution.py") + "\n"
    (repo / "solution.py").write_text(SOLUTION)
    return diff


@pytest.fixture
def setup(repo, tmp_path_factory):  # noqa: F811
    (repo / "check.py").write_text(CHECK)
    (repo / "solution.py").write_text("def f(x):\n    return 0\n")   # before the task
    _commit(repo, "before")
    mutants = tmp_path_factory.mktemp("mutants")
    (repo / "solution.py").write_text(SOLUTION)
    _commit(repo, "solution")
    (mutants / "a.patch").write_text(_patch(repo, "def f(x):\n    return x + 6\n"))
    (mutants / "b.patch").write_text(_patch(repo, "def f(x):\n    return 0\n"))
    (mutants / "c.patch").write_text(_patch(repo, "def f(x):\n    return 3 * x\n"))
    (mutants / "d.patch").write_text(_patch(repo, "def f(x):\n    return -1\n"))
    (mutants / "stale.patch").write_text("--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-a\n+b\n")
    return repo, mutants


async def test_the_kill_rate_on_planted_defects_is_the_eval_strength(setup) -> None:
    repo, mutants = setup  # noqa: F811
    cfg = parse_accept({"command": f"{sys.executable} check.py",
                        "mutants": {"dir": str(mutants), "min": 0.75}}, "n")
    sha = await snapshot(str(repo))
    seen = await CommandAcceptor(str(repo), mutants_dir=cfg.mutants_dir).evaluate(
        spec_for(cfg), "git:" + sha, "done")
    # b and d are caught; a and c keep f(3) == 9; the stale patch is not counted
    assert seen.passed and seen.eval_strength == 0.5
    assert spec_for(cfg).min_strength == 0.75
    assert "axor-accept" not in _git(repo, "worktree", "list")


async def test_the_eval_must_fail_the_workspace_from_before_the_change(setup) -> None:
    repo, _ = setup  # noqa: F811
    before = _git(repo, "rev-parse", "HEAD~1")
    cfg = parse_accept({"command": f"{sys.executable} check.py", "baseline": True}, "n")
    sha = await snapshot(str(repo))
    seen = await CommandAcceptor(str(repo), baseline=before).evaluate(
        spec_for(cfg), "git:" + sha, "done")
    assert seen.passed and seen.baseline_passed is False
    assert spec_for(cfg).baseline_must_fail
    # an eval that passes anything passes the baseline too
    (repo / "check.py").write_text("raise SystemExit(0)\n")
    _commit(repo, "weak check")
    weak = await CommandAcceptor(str(repo), baseline=_git(repo, "rev-parse", "HEAD")).evaluate(
        spec_for(cfg), "git:" + await snapshot(str(repo)), "done")
    assert weak.baseline_passed is True


async def test_nothing_is_measured_when_the_check_already_fails(setup) -> None:
    repo, mutants = setup  # noqa: F811
    (repo / "solution.py").write_text("def f(x):\n    return 1\n")
    cfg = parse_accept({"command": f"{sys.executable} check.py", "baseline": True,
                        "mutants": str(mutants)}, "n")
    seen = await CommandAcceptor(str(repo), baseline="HEAD", mutants_dir=cfg.mutants_dir
                                 ).evaluate(spec_for(cfg), "git:" + await snapshot(str(repo)), "")
    assert not seen.passed and seen.baseline_passed is None and seen.eval_strength is None


def test_mutants_config_is_checked_and_kept_out_of_the_workspace(repo) -> None:  # noqa: F811
    (repo / "m").mkdir()
    with pytest.raises(AcceptError):
        parse_accept({"command": "pytest", "mutants": {"dir": "x", "min": 2}}, "n")
    with pytest.raises(AcceptError):
        parse_accept({"command": "pytest", "baseline": "yes"}, "n")
    with pytest.raises(AcceptError):
        check_workspace(str(repo), parse_accept({"command": "pytest", "mutants": str(repo / "m")},
                                                "n"))
    a = spec_for(parse_accept({"command": "pytest"}, "n")).eval_ref
    b = spec_for(parse_accept({"command": "pytest", "baseline": True}, "n")).eval_ref
    assert a != b
