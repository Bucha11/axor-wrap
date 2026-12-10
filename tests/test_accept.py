"""The parent's own check of a tree node's work (axor-core plan G2)."""
from __future__ import annotations

import subprocess
import sys

import pytest

from axor_wrap.agents.accept import (
    AcceptError,
    CommandAcceptor,
    parse_accept,
    snapshot,
    spec_for,
)
from axor_wrap.agents.tree import TreeSpecError, parse_tree, run_tree
from tests.test_tree import spec, workspace  # noqa: F401 - fixture


def _git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "base")
    return tmp_path


def _check(code: str):
    return spec_for(parse_accept({"command": f"{sys.executable} check.py",
                                  "on_reject": "drop"}, "impl")), code


async def test_snapshot_takes_untracked_work_and_moves_nothing(repo) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "new.py").write_text("x = 1\n")
    sha = await snapshot(str(repo))
    assert _git(repo, "rev-parse", "HEAD") == head          # HEAD did not move
    assert _git(repo, "status", "--porcelain") == "?? new.py"  # index untouched
    assert "new.py" in _git(repo, "ls-tree", "--name-only", sha)


async def test_the_check_runs_on_the_snapshot_not_the_live_workspace(repo) -> None:
    (repo / "check.py").write_text("raise SystemExit(0)\n")
    sha = await snapshot(str(repo))
    # the agent "fixes" the workspace after returning: the verdict must not move
    (repo / "check.py").write_text("raise SystemExit(1)\n")
    spec = spec_for(parse_accept(f"{sys.executable} check.py", "impl"))
    seen = await CommandAcceptor(str(repo)).evaluate(spec, "git:" + sha, "done")
    assert seen.passed and seen.output_digest.startswith("sha256:")
    later = await snapshot(str(repo))
    seen = await CommandAcceptor(str(repo)).evaluate(spec, "git:" + later, "all tests pass")
    assert not seen.passed
    assert "axor-accept" not in _git(repo, "worktree", "list")  # cleaned up


async def test_no_commit_means_nothing_is_accepted(repo) -> None:
    spec = spec_for(parse_accept("pytest -q", "impl"))
    seen = await CommandAcceptor(str(repo)).evaluate(spec, "value:abc", "done")
    assert not seen.passed


def test_accept_config_is_checked() -> None:
    assert parse_accept(None, "n") is None
    for bad in ({}, {"command": ""}, {"command": "x", "runner": "cloud"},
                {"command": "x", "on_reject": "merge"}, {"command": "x", "extra": 1}):
        with pytest.raises((AcceptError, ValueError)):
            parse_accept(bad, "n")
    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "nodes": {"impl": {"agent": "claude-code",
                                                     "accept": {"runner": "parent"}}}})


def test_the_eval_is_pinned_by_its_content() -> None:
    a = spec_for(parse_accept("pytest -q", "n"))
    b = spec_for(parse_accept("pytest -q -k smoke", "n"))
    assert a.eval_ref.startswith("sha256:") and a.eval_ref != b.eval_ref


async def test_a_failing_check_rejects_the_node(workspace) -> None:  # noqa: F811
    _git(workspace, "init", "-q")
    tree = spec(nodes={**_nodes(), "impl": {**_nodes()["impl"], "accept": {
        "command": f"{sys.executable} -c \"raise SystemExit(1)\""}}})
    run = await run_tree(tree, workspace)
    assert [o["status"] for o in run.report["nodes"]["impl"]] == ["rejected"]
    kinds = [e.kind.value for t in run.session.all_traces() for e in t.events]
    assert "child_rejected" in kinds


async def test_a_passing_check_accepts_the_node(workspace) -> None:  # noqa: F811
    _git(workspace, "init", "-q")
    tree = spec(nodes={**_nodes(), "impl": {**_nodes()["impl"], "accept": {
        "command": f"{sys.executable} -c \"raise SystemExit(0)\""}}})
    run = await run_tree(tree, workspace)
    assert [o["status"] for o in run.report["nodes"]["impl"]] == ["ok"]
    accepted = [e for t in run.session.all_traces() for e in t.events
                if e.kind.value == "child_accepted"]
    assert accepted and accepted[0].payload["artifact_digest"].startswith("git:")


def _nodes() -> dict:
    cmd = [sys.executable, str(__import__("tests.test_tree", fromlist=["FAKE"]).FAKE),
           "{prompt}"]
    return {
        "plan": {"agent": "claude-code", "model": "claude-fable-5-2", "out": "plan",
                 "command": cmd},
        "read": {"agent": "codex", "model": "luna", "count": 5, "access": "read",
                 "shard": "plan.questions", "out": "findings", "command": cmd},
        "impl": {"agent": "claude-code", "model": "claude-opus-5-5", "command": cmd},
    }
