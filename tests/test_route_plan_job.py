"""Checkpoints suggested for a swarm's task on its owner's computer, for the
console: its lead's planner writes them, a second agent reads the task again."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from axor_wrap.agents import factory_plan

from .test_worker import FakePlane, _agents_here, _machine  # noqa: F401

ROUTE = [{"id": "rule", "goal": "an order from 100 costs 10% less", "world": [{"kind": "tests_pass", "args": {}}],
          "outputs": [], "questions": [{"id": "q0", "text": "Does exactly 100 get it?", "schema": "yesno",
                                        "expected": "yes", "sure": True}]}]


def _repo(at: Path) -> Path:
    at.mkdir()
    for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True)
    return at


def test_the_checkpoints_are_suggested_in_the_repository_named_and_posted_for_the_console(
        tmp_path: Path, _agents_here: set,  # noqa: F811 - the fixture
        monkeypatch: pytest.MonkeyPatch) -> None:
    repo, asked = _repo(tmp_path / "shop"), []
    monkeypatch.setattr(factory_plan, "decide", lambda job: asked.append(job) or {"route": ROUTE, "outside": False})
    plane = FakePlane([{"job_id": "job-1", "kind": "route_plan",
                        "spec": {"repo": str(repo), "text": "discount from 100", "agent": "claude-code", "reader": "codex"}}])
    _machine(plane, repo, [repo], None).loop(once=True)
    [done] = plane.completed
    assert done["state"] == "done" and done["result"] == {"route": ROUTE}
    [job] = asked
    assert (job["checkout"], job["text"], job["agent"], job["reader"]) == (str(repo), "discount from 100", "claude-code", {"runtime": "codex"})
    assert job["ways"] == ["swarm"] and job["base"]


def test_it_says_which_agent_is_missing(tmp_path: Path, _agents_here: set) -> None:  # noqa: F811 - the fixture
    repo = _repo(tmp_path / "shop")
    _agents_here.discard("codex")
    plane = FakePlane([{"job_id": "job-1", "kind": "route_plan",
                        "spec": {"repo": str(repo), "text": "x", "agent": "claude-code", "reader": "codex"}}])
    _machine(plane, repo, [repo], None).loop(once=True)
    [done] = plane.completed
    assert done["state"] == "failed" and "Codex is not installed" in done["error"]
