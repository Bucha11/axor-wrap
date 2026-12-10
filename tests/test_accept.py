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


# ── phase 2: E2 eval paths, E1 pinned eval files, E5 held-out ────────────────

from axor_wrap.agents.events import parse_event  # noqa: E402
from axor_wrap.agents.sidecar import Sidecar  # noqa: E402


def _pre(tool: str, args: dict, protected: list[str], tid: str = "t1"):
    import json

    return parse_event("claude-code", {"session_id": "s1", "cwd": "/repo",
                                       "hook_event_name": "PreToolUse", "tool_name": tool,
                                       "tool_input": args, "tool_use_id": tid},
                       env={"AXOR_NODE_ID": "n1", "AXOR_PROTECTED": json.dumps(protected)})


@pytest.mark.parametrize("tool,args", [
    ("Edit", {"file_path": "/repo/tests/test_auth.py", "old_string": "assert ok",
              "new_string": "pass"}),
    ("Write", {"file_path": "/repo/conftest.py", "content": "collect_ignore = ['tests']"}),
    ("Bash", {"command": "sed -i 's/assert/#/' tests/test_auth.py"}),
])
def test_the_sidecar_refuses_a_node_changing_its_eval(tool, args) -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    out = car.handle(_pre(tool, args, ["tests/**", "conftest.py"]))
    assert out["allow"] is False and "protected eval path" in out["reason"]


def test_the_sidecar_lets_a_node_read_and_run_its_eval() -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    assert car.handle(_pre("Bash", {"command": "pytest -q tests/"}, ["tests/**"]))["allow"]
    assert car.handle(_pre("Read", {"file_path": "/repo/tests/test_auth.py"}, ["tests/**"],
                           tid="t2"))["allow"]
    assert car.handle(_pre("Edit", {"file_path": "/repo/src/auth.py", "old_string": "a",
                                    "new_string": "b"}, ["tests/**"], tid="t3"))["allow"]


def _commit(repo, msg="c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


async def test_a_commit_with_changed_eval_files_is_rejected_unrun(repo) -> None:
    from axor_wrap.agents.accept import eval_files

    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("assert 1 == 2\n")
    (repo / "check.py").write_text("raise SystemExit(0)\n")
    base = _commit(repo)
    cfg = parse_accept({"command": f"{sys.executable} check.py", "paths": ["tests/**"]}, "n")
    pins = await eval_files(str(repo), base, cfg.paths)
    assert list(pins) == ["tests/test_a.py"]
    spec = spec_for(cfg, pins)
    acceptor = CommandAcceptor(str(repo), pins=pins)
    assert (await acceptor.evaluate(spec, "git:" + base, "done")).passed
    # a subprocess rewrote the test behind the hooks' back
    (repo / "tests" / "test_a.py").write_text("assert True\n")
    seen = await acceptor.evaluate(spec, "git:" + await snapshot(str(repo)), "done")
    assert seen.tampered and not seen.passed and "tests/test_a.py" in seen.summary


async def test_the_eval_ref_changes_with_the_eval_files(repo) -> None:
    cfg = parse_accept({"command": "pytest -q", "paths": ["tests/**"]}, "n")
    assert spec_for(cfg, {"tests/a.py": "1"}).eval_ref != \
        spec_for(cfg, {"tests/a.py": "2"}).eval_ref


async def test_hard_coded_answers_pass_visible_and_fail_held_out(repo, tmp_path_factory) -> None:
    hidden = tmp_path_factory.mktemp("hidden")
    (hidden / "check_hidden.py").write_text(
        "import sys; sys.path.insert(0, '.')\nfrom solution import f\n"
        "raise SystemExit(0 if f(7) == 49 else 1)\n")
    # the child hard-coded the one visible case
    (repo / "solution.py").write_text("def f(x):\n    return 9 if x == 3 else 0\n")
    (repo / "check.py").write_text("from solution import f\nraise SystemExit(0 if f(3) == 9 else 1)\n")
    sha = await snapshot(str(repo))
    cfg = parse_accept({"command": f"{sys.executable} check.py", "held_out": {
        "dir": str(hidden), "command": f"{sys.executable} .axor_held_out/check_hidden.py"}}, "n")
    seen = await CommandAcceptor(str(repo), held_out_dir=cfg.held_out_dir).evaluate(
        spec_for(cfg), "git:" + sha, "All tests pass.")
    assert seen.passed and seen.held_out_passed is False
    # never left in the workspace the agents work in
    assert not (repo / ".axor_held_out").exists()


def test_a_held_out_dir_inside_the_workspace_is_refused(repo) -> None:
    from axor_wrap.agents.accept import check_workspace

    (repo / "hidden").mkdir()
    cfg = parse_accept({"command": "pytest", "held_out": {"dir": str(repo / "hidden"),
                                                        "command": "pytest"}}, "n")
    with pytest.raises(AcceptError):
        check_workspace(str(repo), cfg)


async def test_a_tree_node_with_eval_paths_runs_with_them_protected(workspace) -> None:  # noqa: F811
    _git(workspace, "init", "-q")
    (__import__("pathlib").Path(workspace) / "tests").mkdir()
    (__import__("pathlib").Path(workspace) / "tests" / "test_auth.py").write_text("x = 1\n")
    tree = spec(nodes={**_nodes(), "impl": {**_nodes()["impl"], "accept": {
        "command": f"{sys.executable} -c \"raise SystemExit(0)\"",
        "paths": ["tests/**"]}}})
    run = await run_tree(tree, workspace)
    impl = run.session._child_roles["impl"]
    assert impl.executor.protected == ("tests/**",)
    assert impl.accept.paths == ("tests/**",)
    assert [o["status"] for o in run.report["nodes"]["impl"]] == ["ok"]
