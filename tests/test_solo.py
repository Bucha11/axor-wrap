"""A single swarm is a program of one member, run in one process: its
workstreams go to the swarm's build lane, each head is reviewed by its review
lane, and the gate trains it into program/<id>."""
from __future__ import annotations

import copy
import json
import sys

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import program_run as pr
from axor_wrap.agents.solo import Solo
from tests.test_program_gate import PROGRAM, _commit, _git
from tests.test_program_run import _member_docs

LANES = {"build": {"replicas": {"claude": 1}}, "review": {"replicas": {"gpt": 1}}}
VARIANTS = {"claude": {"runtime": "claude-code", "provider": "anthropic"},
            "gpt": {"runtime": "codex", "provider": "openai"}}


def _solo_program() -> dict:
    body = copy.deepcopy(PROGRAM)
    body["workstreams"] = {
        "api": {"paths": ["server/**"], "gates": ["api"], "members": ["ada"]},
        "ui": {"paths": ["web/**"], "gates": ["ui"], "members": ["ada"]}}
    body["members"] = {"ada": {"operator": "ada", "workstreams": ["api", "ui"]}}
    body["ceiling"] = {**body["ceiling"], "cross_family_review": True}
    return body


@pytest.fixture
def solo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text("import sys; sys.exit(0)\n")
    for d in ("server", "web"):
        (repo / d).mkdir()
        (repo / d / "a").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    key = pr.sign_and_keep(ada, _solo_program(), 1)["doc"]["body"]["program"]["gateway"]["key"]

    def make(peers=True):
        docs = _member_docs(ada, "ada-swarm", key, lanes=LANES, variants=VARIANTS, peers={
            "program-auth": {"level": "L2", "public_key": key,
                             "receive_lanes": ["build", "review"]}} if peers else {})
        return Solo(ada, "auth", "ada-swarm", call=lambda m, p, b: docs, checkout=repo,
                    check=[sys.executable, "check.py"], start=lambda env: None)
    return make, repo


def test_a_swarm_whose_spec_takes_no_program_tasks_is_told_so(solo):
    make, _ = solo
    with pytest.raises(ValueError, match="peer program-auth"):
        make(peers=False)


def test_a_single_swarm_runs_its_program_build_lane_writes_review_lane_reviews(solo):
    make, repo = solo
    s = make()
    assert _git(repo, "rev-parse", "program/auth") == _git(repo, "rev-parse", "main")
    s.gateway.server.start()
    s.service.start()
    try:
        s.join()
        assert set(s.service.pgw.members) == {"ada"}
        s.service.step()
        inbox = s.gateway.inbox
        tasks = [inbox.take("build", f"build/{i}") for i in range(2)]
        assert all(t is not None for t in tasks) and inbox.take("review", "r") is None
        for key, item in tasks:
            ws = json.loads(item["text"])["workstream"]
            sha = _commit(repo, f"w-{ws}", {f"{'server' if ws == 'api' else 'web'}/on": "x"},
                          start="program/auth")
            inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        s.gateway.step()
        s.service.step()                     # heads in: each goes to review
        s.service.step()
        reviews = [inbox.take("review", f"review/{i}") for i in range(2)]
        assert all(r is not None for r in reviews), "reviews go to the review lane"
        assert inbox.take("build", "b") is None
        for key, _ in reviews:
            inbox.finish(key, {"digest": "git:x", "claim": "pass", "exit": 0})
        s.gateway.step()
        s.service.step()
        assert set(s.service.merged) == {"api", "ui"}
        assert {r["slot"] for r in s.service.reviews} == {"ada-swarm:review"}
    finally:
        s.service.stop()
        s.gateway.server.stop()
