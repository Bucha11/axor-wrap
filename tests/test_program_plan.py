"""Checkpoints proposed before a Start: the agent's answer read and checked,
in a worktree of the repository's main that is gone afterwards."""
from __future__ import annotations

import json

import pytest

from axor_wrap.agents import program_plan, try_out
from axor_wrap.agents.recipe_draft import DraftError
from tests.test_program_gate import _git

from .test_worker import FakePlane, _agents_here, _machine  # noqa: F401

SPEC = {"feature": "SSO", "check": "pytest -q", "after": {"ui": ["api"]},
        "workstreams": {"api": ["server/**"], "ui": ["web/**"]}}


def test_only_what_the_form_can_hold_is_taken_from_the_answer():
    got = program_plan.read_plan("Here:\n" + json.dumps({"parts": {
        "api": {"checks": ["python -c 'assert 1'", "echo 'open", "a\nb", 3, "true", "true", "true"],
                "asks": [{"q": " The\nlimit? ", "a": "10"}, {"q": "x"}, "y",
                         {"q": "What is f?", "a": "a => 1"}]},
        "ui": {"checks": "true"}, "other": {"checks": ["true"]}}}), SPEC["workstreams"])
    assert got == {"checks": {"api": ["python -c 'assert 1'", "true", "true"]},
                   "asks": {"api": [{"q": "The limit?", "a": "10"}]}}
    for answer in ("no", json.dumps({"parts": {}}), json.dumps({"parts": []})):
        with pytest.raises(DraftError):
            program_plan.read_plan(answer, SPEC["workstreams"])


@pytest.mark.skipif(not try_out.available(), reason="no sandbox here")
def test_the_agent_sees_what_its_checks_said_and_corrects_them(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    wrong, right = "sh -c 'echo no such tool: Bash; exit 3'", "test -f b"
    answers = [{"checks": [wrong], "asks": [{"q": "x?", "a": "y"}]}, {"checks": [right]}]
    prompts = []

    def ask(agent, prompt, work, *, role):
        prompts.append(prompt)
        got = answers[len(prompts) - 1]
        return json.dumps({"parts": {"api": got}}) if got else "no"

    monkeypatch.setattr(program_plan, "ask_once", ask)
    assert program_plan.draft_plan(SPEC, repo)["checks"] == {"api": [right]}
    assert "exit 3: no such tool: Bash" in prompts[1] and "such tool" not in prompts[0]
    assert program_plan._corrected(
        {"checks": {"api": ["true"], "ui": ["test -f u"]}, "asks": {"api": [{"q": "x?", "a": "y"}]}},
        json.dumps({"parts": {"api": {"checks": [right], "asks": []}}}), SPEC["workstreams"]) == {
            "checks": {"api": [right], "ui": ["test -f u"]}, "asks": {}}
    prompts.clear()
    answers[1] = None                    # the second answer is no plan: the first stays
    assert program_plan.draft_plan(SPEC, repo)["checks"] == {"api": [wrong]}


def test_the_agent_reads_main_in_a_worktree_of_its_own(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("committed")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / ".env").write_text("KEY=1")
    seen = {}

    def ask(agent, prompt, work, *, role):
        seen.update(prompt=prompt, files=sorted(p.name for p in work.iterdir()), work=work)
        return json.dumps({"parts": {"api": {"checks": ["true"]}}})

    monkeypatch.setattr(program_plan, "ask_once", ask)
    got = program_plan.draft_plan(SPEC, repo)
    assert got == {"checks": {"api": ["true"]}, "asks": {}, "agent": "claude-code"}
    assert seen["files"] == [".git", "a"] and not seen["work"].exists()
    assert "- ui: web/** (after api)" in seen["prompt"] and "pytest -q" in seen["prompt"]
    assert f"at most {program_plan.MAX_CHECK} characters" in seen["prompt"]
    assert "without git" in seen["prompt"]           # the gate's sandbox has none
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_a_plan_job_runs_in_the_repository_it_names(
        tmp_path, _agents_here, monkeypatch):  # noqa: F811 - the fixture
    repo = tmp_path / "app"
    repo.mkdir()
    asked = []

    def draft(spec, root, *, agent):
        asked.append((root, agent))
        return {"checks": {}, "asks": {}, "agent": agent}

    monkeypatch.setattr(program_plan, "draft_plan", draft)
    plane = FakePlane([
        {"job_id": "j1", "kind": "program_plan", "spec": {**SPEC, "repo": str(repo), "agent": "codex"}},
        {"job_id": "j2", "kind": "program_plan", "spec": {**SPEC, "repo": "/etc"}}])
    _machine(plane, tmp_path, [repo], None).loop(once=True)
    assert asked == [(repo, "codex")]
    assert [c["state"] for c in plane.completed] == ["done", "failed"]
