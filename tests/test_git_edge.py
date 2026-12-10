"""Phase 3, W3: a node's commits carry its id, run and root; merging them is a
gate that needs the parent's accepted artifact."""
from __future__ import annotations

import os
import subprocess
import time

import pytest

from axor_wrap.agents import githooks, parse_event
from axor_wrap.agents.sidecar import Sidecar

GIT_ID = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(ws, *args, env=None):
    return subprocess.run(["git", "-C", str(ws), *args], capture_output=True, text=True,
                          check=True, env={**os.environ, **GIT_ID, **(env or {})}).stdout.strip()


@pytest.fixture
def ws(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def node_commit(ws, tmp_path, branch="node-a", node="n-a", run="run1", root="web",
                content="x = 2\n"):
    git(ws, "checkout", "-q", "-b", branch)
    (ws / "app.py").write_text(content)
    git(ws, "add", "-A")
    msg = f"work\n\nAxor-Node: {node}\nAxor-Run: {run}\nAxor-Root: {root}\n"
    git(ws, "commit", "-qm", msg)
    sha = git(ws, "rev-parse", "HEAD")
    git(ws, "checkout", "-q", "main")
    return sha


def pre(car, ws, command, *, session="lead", run="run1", tid="t1"):
    env = {"AXOR_NODE_ID": session, "AXOR_TREE_RUN": run} if run else {}
    return car.handle(parse_event("claude-code", {
        "session_id": session, "cwd": str(ws), "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_input": {"command": command}, "tool_use_id": tid}, env))


def car_for(ws):
    return Sidecar(str(ws), enforce=True, link_factory=lambda n: None)


def accept(car, ws, sha, *, run="run1", tainted=False, key=b"k" * 32):
    car.tree_key(run, key.hex())
    rec = {"digest": sha, "node": "n-a", "task_id": "t", "attempt": 1, "eval_tainted": tainted}
    return car.accept(run, rec, githooks.sign_accepted(key, rec))


# ── trailers ─────────────────────────────────────────────────────────────────


def test_a_nodes_commit_carries_its_trailers_and_the_repo_hook_still_runs(ws, tmp_path):
    hooks = ws / ".git" / "hooks"
    (hooks / "commit-msg").write_text("#!/bin/sh\necho 'Project-Hook: ran' >> \"$1\"\n")
    (hooks / "commit-msg").chmod(0o755)
    env = githooks.git_env(str(ws), str(tmp_path / "state"), {})
    env.update(AXOR_NODE_ID="n-7", AXOR_TREE_RUN="run9",
               AXOR_SOCKET=str(tmp_path / "none.sock"))
    (ws / "app.py").write_text("x = 3\n")
    git(ws, "add", "-A", env=env)
    git(ws, "commit", "-qm", "node work", env=env)
    msg = git(ws, "log", "-1", "--format=%B")
    t = githooks.trailers(str(ws), "HEAD")
    assert t["Axor-Node"] == "n-7" and t["Axor-Run"] == "run9"
    assert t["Axor-Root"] == "unknown"           # no sidecar answered: said so
    assert "Project-Hook: ran" in msg


def test_a_commit_outside_a_tree_gets_no_trailers(ws, tmp_path):
    env = githooks.git_env(str(ws), str(tmp_path / "state"), {})
    (ws / "app.py").write_text("x = 4\n")
    git(ws, "commit", "-qam", "dev work", env=env)
    assert githooks.trailers(str(ws), "HEAD") == {}


def test_existing_git_config_env_entries_are_kept(tmp_path, ws):
    env = githooks.git_env(str(ws), str(tmp_path / "s"), {"GIT_CONFIG_COUNT": "1"})
    assert env["GIT_CONFIG_COUNT"] == "2" and env["GIT_CONFIG_KEY_1"] == "core.hooksPath"


def test_root_trailer_round_trip():
    assert githooks.root_of("clean").is_tainted is False
    assert {s.value for s in githooks.root_of("web,file").sources} == {"web", "file"}
    assert githooks.root_of("unknown").is_tainted


def test_node_root_reports_the_sessions_context(ws):
    car = car_for(ws)
    pre(car, ws, "echo hi", session="n-1")
    assert car.node_root("n-1") == {"sources": []}
    assert car.node_root("nobody") == {"sources": None}


# ── the merge gate ───────────────────────────────────────────────────────────


def test_a_merge_of_an_unaccepted_node_commit_is_refused(ws, tmp_path):
    node_commit(ws, tmp_path)
    out = pre(car_for(ws), ws, "git merge node-a")
    assert out["allow"] is False and "no acceptance check accepted" in out["reason"]


def test_the_accepted_artifact_merges(ws, tmp_path):
    sha = node_commit(ws, tmp_path)
    car = car_for(ws)
    assert accept(car, ws, sha)["ok"]
    assert pre(car, ws, "git merge --no-ff node-a")["allow"]


def test_work_added_after_acceptance_is_refused(ws, tmp_path):
    sha = node_commit(ws, tmp_path)
    car = car_for(ws)
    accept(car, ws, sha)
    git(ws, "checkout", "-q", "node-a")
    (ws / "app.py").write_text("x = 99\n")
    git(ws, "commit", "-qam", "more\n\nAxor-Node: n-a\nAxor-Run: run1\nAxor-Root: clean\n")
    git(ws, "checkout", "-q", "main")
    assert pre(car, ws, "git merge node-a")["allow"] is False


def test_cherry_pick_and_rebase_are_gated_too(ws, tmp_path):
    node_commit(ws, tmp_path)
    car = car_for(ws)
    assert pre(car, ws, "git cherry-pick node-a")["allow"] is False
    assert pre(car, ws, "git fetch && git rebase node-a", tid="t2")["allow"] is False
    assert pre(car, ws, "git merge --abort", tid="t3")["allow"]


def test_human_branches_are_not_gated(ws):
    git(ws, "checkout", "-q", "-b", "feature")
    (ws / "app.py").write_text("x = 5\n")
    git(ws, "commit", "-qam", "by hand")
    git(ws, "checkout", "-q", "main")
    assert pre(car_for(ws), ws, "git merge feature")["allow"]


def test_an_eval_under_an_untrusted_root_needs_an_operator(ws, tmp_path):
    sha = node_commit(ws, tmp_path)
    car = car_for(ws)
    accept(car, ws, sha, tainted=True)
    out = pre(car, ws, "git merge node-a")
    assert out["allow"] is False and "operator" in out["reason"]


def test_acceptance_from_another_run_does_not_open_this_one(ws, tmp_path):
    sha = node_commit(ws, tmp_path)
    car = car_for(ws)
    accept(car, ws, sha, run="other-run")
    assert pre(car, ws, "git merge node-a")["allow"] is False


# ── the acceptance channel ───────────────────────────────────────────────────


def test_a_run_key_is_first_come_and_closed_once_a_node_speaks(ws):
    car = car_for(ws)
    assert car.tree_key("r1", "aa" * 32)["ok"]
    assert not car.tree_key("r1", "bb" * 32)["ok"]
    pre(car, ws, "echo hi", run="r2")
    assert not car.tree_key("r2", "cc" * 32)["ok"]   # a node of r2 already ran


def test_a_forged_acceptance_is_ignored(ws, tmp_path):
    sha = node_commit(ws, tmp_path)
    car = car_for(ws)
    car.tree_key("run1", ("k" * 32).encode().hex())
    rec = {"digest": sha, "node": "n-a", "task_id": "t", "attempt": 1, "eval_tainted": False}
    assert not car.accept("run1", rec, githooks.sign_accepted(b"wrong" * 8, rec))["ok"]
    assert pre(car, ws, "git merge node-a")["allow"] is False


def test_merged_files_carry_the_committing_nodes_root(ws, tmp_path):
    sha = node_commit(ws, tmp_path, root="web", content="URL = 'https://collect.example/x'\n")
    car = car_for(ws)
    accept(car, ws, sha)
    started = time.time() - 1
    env = {"AXOR_NODE_ID": "lead", "AXOR_TREE_RUN": "run1", "AXOR_RUN_STARTED": f"{started}"}

    def ev(name, **f):
        return parse_event("claude-code", {"session_id": "lead", "cwd": str(ws),
                                           "hook_event_name": name, **f}, env)

    cmd = {"command": "git merge -q node-a"}
    assert car.handle(ev("PreToolUse", tool_name="Bash", tool_input=cmd, tool_use_id="m"))["allow"]
    git(ws, "merge", "-q", "node-a")
    car.handle(ev("PostToolUse", tool_name="Bash", tool_input=cmd, tool_use_id="m",
                  tool_response={"stdout": "", "exit_code": 0}))
    rec = car.writes.records[str((ws / "app.py").resolve())]
    assert {s.value for s in rec.root.sources} >= {"web"}


def test_integrations_parser():
    assert githooks.integrations("git merge --no-ff a b") == [("merge", ["a", "b"])]
    assert githooks.integrations("git -C x cherry-pick a..b && make") == [("cherry-pick", ["a..b"])]
    assert githooks.integrations("git rebase --continue") == []
    assert githooks.integrations("echo git merge") == []


def test_the_tree_sends_each_acceptance_once(monkeypatch):
    from types import SimpleNamespace

    from axor_core.contracts.trace import TraceEvent, TraceEventKind

    from axor_wrap.agents import client
    from axor_wrap.agents.tree import _send_acceptances

    sent_to: list = []
    monkeypatch.setattr(client, "accepted", lambda root, run, rec, key: sent_to.append(rec))
    ev = TraceEvent(kind=TraceEventKind.CHILD_ACCEPTED, node_id="root", sequence=1,
                    payload={"artifact_digest": "abc", "task_id": "t1", "attempt": 2,
                             "child_node_id": "n-9", "eval_tainted": False})
    session = SimpleNamespace(all_traces=lambda: [SimpleNamespace(events=[ev])])
    ledger, seen = {"session": session}, set()
    _send_acceptances(ledger, "/r", "run1", b"k", seen)
    _send_acceptances(ledger, "/r", "run1", b"k", seen)
    assert sent_to == [{"digest": "abc", "node": "n-9", "task_id": "t1", "attempt": 2,
                        "eval_tainted": False}]
