"""A recipe drafted from words (the console's "describe it"): the agent's
answer read as a recipe and checked, and the recipe_draft job on a laptop
that has no default folder."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from axor_wrap import worker as w
from axor_wrap.agents import recipe_draft
from axor_wrap.agents.recipe_draft import DraftError, read_draft

from .test_worker import FakePlane, _agents_here, _machine  # noqa: F401

NODES = {"plan": {"agent": "claude-code", "access": "read", "out": "plan"},
         "build": {"agent": "codex", "fallback": "claude-code"}}


@pytest.mark.parametrize("answer", [
    json.dumps({"name": "plan then codex", "about": "x", "nodes": NODES}),
    "Here it is:\n```json\n" + json.dumps({"name": "plan then codex", "nodes": NODES}) + "\n```",
    "Sure. " + json.dumps({"name": "plan then codex", "nodes": NODES}) + " Done.",
])
def test_the_recipe_is_read_from_the_answer_however_it_is_wrapped(answer: str) -> None:
    draft = read_draft(answer)
    assert draft["nodes"] == NODES and draft["name"] == "plan then codex"


@pytest.mark.parametrize(("answer", "said"), [
    ("I can't do that", "did not answer with a recipe"),
    (json.dumps({"name": "x", "nodes": {}}), "no nodes"),
    (json.dumps({"nodes": {"a": {"agent": "claude-code", "command": ["rm", "-rf", "/"]}}}),
     "not an agent"),
    (json.dumps({"nodes": {"a": {"agent": "gpt"}}}), "does not hold together"),
    (json.dumps({"nodes": {"b": {"agent": "codex", "after": ["a"]}}}), "does not hold together"),
])
def test_an_answer_that_is_no_recipe_is_said_so(answer: str, said: str) -> None:
    with pytest.raises(DraftError, match=said):
        read_draft(answer)


def test_a_recipe_draft_job_runs_without_a_folder_and_posts_the_recipe(
        tmp_path: Path, _agents_here: set,  # noqa: F811 - the fixture
        monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def draft(text, *, agent):  # noqa: ANN001, ANN202
        asked.append((text, agent))
        if agent == "codex":
            raise DraftError("The agent did not answer with a recipe — describe it again")
        return {"name": "n", "about": "", "nodes": NODES, "agent": agent}

    monkeypatch.setattr(recipe_draft, "draft_recipe", draft)
    plane = FakePlane([
        {"job_id": "job-1", "kind": "recipe_draft", "spec": {"text": "plan, then codex builds"}},
        {"job_id": "job-2", "kind": "recipe_draft", "spec": {"text": "x", "agent": "codex"}}])
    _machine(plane, tmp_path, [], None).loop(once=True)
    assert asked == [("plan, then codex builds", "claude-code"), ("x", "codex")]
    ok, failed = plane.completed
    assert ok["state"] == "done" and ok["result"]["nodes"] == NODES
    assert failed == {"state": "failed",
                      "error": "The agent did not answer with a recipe — describe it again"}


def test_a_recipe_draft_says_its_agent_is_missing(
        tmp_path: Path, _agents_here: set) -> None:  # noqa: F811 - the fixture
    _agents_here.discard("claude")
    plane = FakePlane([{"job_id": "job-1", "kind": "recipe_draft", "spec": {"text": "x"}}])
    _machine(plane, tmp_path, [], None).loop(once=True)
    assert plane.completed[0]["state"] == "failed"
    assert "Claude Code is not installed" in plane.completed[0]["error"]
    assert "recipe_draft" in w.KINDS


def test_the_drafts_own_agent_session_is_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    # the agent's hooks record its session, in the scratch folder the draft runs in
    import subprocess

    from axor_wrap.remote import registry

    def run(argv: list[str], *, cwd: Path, env: dict, **_: object) -> subprocess.CompletedProcess:
        for sid, folder in (("s-draft", str(cwd)), ("s-mine", "/home/ada/api")):
            path = registry.sessions_dir() / f"claude-code-{sid}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id": f"claude-code:{sid}", "agent": "claude-code",
                                        "session_id": sid, "cwd": folder, "status": "ended",
                                        "started": 0, "updated": __import__("time").time()}))
        return subprocess.CompletedProcess(argv, 0, '{"result": "{}"}', "")

    monkeypatch.setattr(recipe_draft.subprocess, "run", run)
    monkeypatch.setattr("axor_wrap.agents.client.ensure_sidecar", lambda *_: None)
    monkeypatch.setattr("axor_wrap.agents.client.workspace_root", lambda folder: folder)
    with pytest.raises(DraftError):
        recipe_draft.draft_recipe("x")           # "{}" is no recipe: the record goes all the same
    assert [r["session_id"] for r in registry.load_all()] == ["s-mine"]
