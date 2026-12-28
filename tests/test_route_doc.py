"""A swarm's checkpoints as its owner signs them, and as its keeper walks them."""
from __future__ import annotations

import json

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import checkpoints, lead_files, route_doc

GATES = checkpoints.held([
    {"id": "fails", "goal": "a test shows the bug", "world": [{"kind": "test_fails_at_base", "args": {"test": "$out.proof"}}],
     "outputs": [{"name": "proof", "kind": "test"}],
     "questions": [{"text": "Does an order of exactly 100 get the discount?", "schema": "yesno", "expected": "no", "sure": True}]},
    {"id": "fixed", "goal": "it is fixed", "world": [{"kind": "tests_pass"}, {"kind": "file_exists", "args": {"path": "$out.proof"}}],
     "outputs": [], "attempts": 4,
     "questions": [{"text": "Which rounding?", "schema": "enum", "expected": "down", "choices": ["down", "up"]}]},
    {"id": "docs", "goal": "it is told", "world": [{"kind": "file_exists", "args": {"path": "docs/x.md"}}], "outputs": [],
     "questions": [{"text": "Is it in the docs?", "schema": "yesno", "expected": "yes"}], "ask": False},
])


def test_the_checkpoints_are_the_route_the_kernel_reads_and_come_back_as_they_were():
    assert len(GATES) == 3
    body = route_doc.body("issue-1.acme", 1, GATES, "ada")
    assert body["route_id"] == "issue-1-acme" and [g["id"] for g in body["gates"]] == ["fails", "fixed", "docs", "approved"]
    assert body["gates"][1]["after"] == ["fails"] and body["gates"][1]["world"][1]["args"] == {"path": "{fails.proof}"}
    assert body["gates"][-1]["world"] == [{"kind": "approved_by", "args": {"operator": "ada"}}]
    assert body["gates"][2]["context"] == []                  # only looked at: nobody is asked
    from axor_core.contracts.route import Route

    back = route_doc.gates(Route.from_body(body))
    assert back[0] == {**GATES[0], "attempts": 2} and back[1] == GATES[1]
    assert back[2] == {**{k: v for k, v in GATES[2].items() if k != "questions"}, "questions": [], "attempts": 2}
    with pytest.raises(ValueError):
        route_doc.body("p", 1, [{**GATES[0], "world": []}], "ada")


def test_a_route_holds_when_its_owner_signed_it_and_its_versions_only_over_the_one_in_force(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    keys = kk.init("acme", "ada")
    signed = route_doc.sign(keys, "p1", GATES)
    got = route_doc.pin(signed, genesis=keys["genesis"], pinned_keys=keys["pinned"], run_id="p1/r", base="b0")
    assert not isinstance(got, route_doc.Refusal) and got.route.version == 1
    kept = route_doc.as_kept(got)
    assert route_doc.pinned_of(json.loads(json.dumps(kept))).hash == got.hash
    two = route_doc.sign(keys, "p1", GATES[:2], version=2, run={"run_id": "p1/r", "previous": got.hash})
    assert route_doc.revise(got, two, genesis=keys["genesis"], pinned_keys=keys["pinned"]).route.version == 2
    assert route_doc.run_of(two) == "p1/r" and route_doc.version_of(two) == 2 and route_doc.mark(two) != route_doc.mark(signed)
    forged = {**two, "doc": {**two["doc"], "body": {**two["doc"]["body"], "seq": 3}}}
    assert isinstance(route_doc.revise(got, forged, genesis=keys["genesis"], pinned_keys=keys["pinned"]), route_doc.Refusal)
    assert isinstance(route_doc.pin({"doc": {}, "chain": []}, genesis=keys["genesis"], pinned_keys=keys["pinned"],
                                    run_id="p1/r", base="b0"), route_doc.Refusal)


def test_axor_keys_shows_a_new_version_with_its_answers_and_signs_it_over_the_one_walked(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    keys = kk.init("acme", "ada")
    posted, shown = [], []

    def call(method, path, body):
        posted.append((method, path, body))
        return {}

    with pytest.raises(SystemExit, match="walks no signed checkpoints"):
        kk._post_route(call, keys, "p1", GATES, True)
    first = route_doc.pin(route_doc.sign(keys, "p1", GATES[:1]), genesis=keys["genesis"], pinned_keys=keys["pinned"],
                          run_id="p1/r", base="b0")
    (lead_files.folder("p1")).mkdir(parents=True, exist_ok=True)
    (lead_files.folder("p1") / "state.json").write_text(json.dumps({"pinned": route_doc.as_kept(first)}))
    with pytest.raises(SystemExit, match="do not hold"):
        kk._post_route(call, keys, "p1", [{"id": "x"}], True)
    assert not kk._post_route(call, keys, "p1", GATES, lambda lines: shown.extend(lines) or False) and not posted
    assert shown[0] == "swarm p1: checkpoints, version 2 over 1:"
    assert any("Does an order of exactly 100 get the discount? => no (yesno), confirmed" in x for x in shown)
    assert any("Which rounding? => down (one of down, up)" in x for x in shown) and any("at most 4 times" in x for x in shown)
    assert any("the test output proof fails on the code it began from" in x for x in shown) and "     nobody is asked" in shown
    assert kk._post_route(call, keys, "p1", GATES, True)
    [(method, path, signed)] = posted
    assert (method, path) == ("POST", "/v1/swarms/p1/route")
    assert route_doc.revise(first, signed, genesis=keys["genesis"], pinned_keys=keys["pinned"]).route.version == 2


def test_a_swarm_started_from_the_console_walks_the_checkpoints_its_owner_wrote(tmp_path, monkeypatch):
    from axor_wrap.agents import lead_files as lf

    spec = {"agents": 2, "run_tokens": 100_000, "lead": "lead@1", "templates": {"lead@1": {"runtime": "claude-code", "provider": "anthropic"},
            "w@1": {"runtime": "claude-code", "provider": "anthropic"}}, "lanes": {"w": {"template": "w@1", "share": 100, "tokens": 100}}}
    led = lf.alone(spec, "a discount from 100", "acme/app", route=kk._route_of(GATES[:1]))
    assert led["route"] == GATES[:1] and led["alone"]
    assert lf.alone(spec, "x", "acme/app")["route"] == []          # none: its lead's planner writes them
    with pytest.raises(SystemExit, match="do not hold"):
        kk._route_of([{"id": "x", "goal": "y", "world": []}])
    lines = kk.describe_route(GATES)
    assert lines[0] == "1. fails: a test shows the bug" and any("confirmed" in x for x in lines)
