"""Plan U0, minimal axor Keys: an org made on this machine, a spec and a
command shown in words, signed, and taken by the client's signer through the
plane."""
from __future__ import annotations

import os
import stat
import time

import pytest
from axor_core.federation import org as fo
from axor_core.kernel import swarm as sw

from axor_wrap import keys
from axor_wrap.agents.signed import OrgTrust
from axor_wrap.agents.swarm_pump import pump
from axor_wrap.agents.swarm_signer import HostInfo, SwarmSigner

SPEC = {"lanes": {"answers": {"replicas": 2}}, "template": {"id": "worker", "version": "7"},
        "pools": ["laptops"]}


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return keys.init("acme", "ada")


def _signer(owner, tmp_path) -> SwarmSigner:
    now = int(time.time())
    sk, pk = fo.new_key()
    cert = fo.sign(fo.cert_body("acme", "signer-1", "signer", pk, "service", issuer_id="ada",
                                issuer_serial="op-1", not_before=now - 60,
                                not_after=now + 86_400, service_kind="signer"),
                   owner["sk"]["operator"])
    trust = OrgTrust(owner["pinned"], tmp_path / "trust.json")
    return SwarmSigner(trust, "bot", keys.namespace(owner, "bot"), signer_sk=sk,
                       signer_chain=[owner["certs"]["admin"], owner["certs"]["operator"], cert],
                       repo="acme/bot", hosts={"h1": HostInfo("laptops")},
                       main_sha=lambda: "a" * 40)


def test_init_keeps_the_keys_to_this_user_and_never_overwrites(owner):
    if os.name == "posix":                      # Windows: an ACL (windows.write_private)
        assert stat.S_IMODE(keys.path().stat().st_mode) == 0o600
    assert keys.load()["pinned"] == owner["pinned"].strip()
    with pytest.raises(SystemExit, match="not overwriting"):
        keys.init("acme", "ada")


def test_a_spec_and_a_command_reach_the_signer_through_the_plane(owner, tmp_path):
    signer = _signer(owner, tmp_path)
    spec = keys.sign_spec(owner, "bot", SPEC, 1)
    plane = {"spec": {"doc": spec["doc"], "chain": spec["chain"]}, "org": spec["org"],
             "commands": [], "orders": []}
    pump(signer, lambda _p: plane, lambda *_: None)
    assert signer.effective is not None and signer.effective.spec.seq == 1

    pause = keys.sign_command(owner, "bot", 1, "pause", {"lane": "answers"})
    plane["commands"] = [pause]
    pump(signer, lambda _p: plane, lambda *_: None)
    pump(signer, lambda _p: plane, lambda *_: None)        # taken once
    assert "pause" in signer.effective.lanes["answers"].held
    assert signer.effective.applied == [pause["doc"]["body"]["doc_id"]]

    # a wider version is taken on the org's word that it is the current one
    two = keys.sign_spec(owner, "bot", {**SPEC, "lanes": {"answers": {"replicas": 3}}}, 2,
                         now=int(time.time()) + 1)    # its word is newer than the last
    plane.update(spec={"doc": two["doc"], "chain": two["chain"]}, org=two["org"], commands=[])
    pump(signer, lambda _p: plane, lambda *_: None)
    assert signer.effective.spec.seq == 2
    assert signer.effective.lanes["answers"].replicas == {"default": 3}


def test_a_spec_without_the_org_s_word_naming_it_is_not_taken(owner, tmp_path):
    signer = _signer(owner, tmp_path)
    one = keys.sign_spec(owner, "bot", SPEC, 1)
    stale = keys.sign_spec(owner, "bot", {**SPEC, "lanes": {"answers": {"replicas": 9}}}, 1)
    plane = {"spec": {"doc": stale["doc"], "chain": stale["chain"]}, "org": one["org"]}
    pump(signer, lambda _p: {**plane, "orders": []}, lambda *_: None)
    assert signer.effective is None


# what a lane that names neither has: an axor-core before 0.14 read them as 0 and 1
NO_LIMIT = "open_prs no limit, open_prs_per_agent no limit" if hasattr(sw, "not_enforced") \
    else "open_prs 0, open_prs_per_agent 1"


def test_changes_in_words():
    old = {"swarm": "bot", **SPEC}
    new = {"swarm": "bot", **SPEC, "lanes": {"answers": {"replicas": 3},
                                            "review": {"replicas": 1}}, "pools": ["ci"]}
    assert keys.describe_spec(old, new) == [
        "answers: 2 → 3 agents",
        f"lane review added: 1 agent (default 1), {NO_LIMIT}",
        'pools: ["laptops"] → ["ci"]']
    # a new swarm: everything it signs is shown
    assert keys.describe_spec(None, {**old, "budgets": {"usd_total": 5}}) == [
        "a new swarm",
        f"lane answers: 2 agents (default 2), {NO_LIMIT}",
        'budgets: {"usd_total": 5}', 'pools: ["laptops"]',
        'template: {"id": "worker", "version": "7"}']
    # a lane's task, and the commands a new version ends
    focused = {**old, "lanes": {"answers": {"replicas": 2, "focus": "fix flaky tests"}}}
    pause = {"doc": {"body": {"action": "pause", "selector": {"lane": "answers"}}}}
    assert keys.describe_spec(old, focused, [pause]) == [
        'lane answers focus: "" → "fix flaky tests"',
        "ends the command in force: pause on lane=answers"]
    slots = [{"state": "signed", "labels": {"lane": "answers"}},
             {"state": "signed", "labels": {"lane": "review"}},
             {"state": "fenced", "labels": {"lane": "answers"}}]
    assert keys.describe_command("pause", {"lane": "answers"}, None, slots) == \
        "pause on lane=answers: reaches 1 of 2 agents running"
    assert keys.describe_command("stop", {}, None, slots).endswith("reaches 2 of 2 agents running")


CLAUDE, CODEX = {"runtime": "claude-code", "provider": "anthropic"}, {"runtime": "codex", "provider": "openai", "model": "g"}
LED = {"swarm": "bot", "pools": ["laptop"], "agents": 10, "run_tokens": 1_000_000, "lead": "lead@1", "templates": {"lead@1": CLAUDE, "codex@1": CODEX},
       "lanes": {"api": {"template": "codex@1", "share": 60, "tokens": 40, "paths": ["api/**"], "hosts": ["self", "bob"]},
                 "web": {"template": "lead@1", "share": 60, "tokens": 40}}}


def test_a_new_version_of_the_lanes_says_what_of_each_changes():
    new = {**LED, "agents": 20, "lanes": {"api": {**LED["lanes"]["api"], "share": 30, "tokens": 45}, "docs": {"template": "lead@1", "share": 10, "tokens": 5}},
           "assign": [{"paths": ["api/v1/**"], "lane": "api"}]}
    assert keys.describe_spec(LED, new) == [
        "at once: 10 agents with the one that leads → 20 agents with the one that leads; 60 starts at most → 120 starts at most",
        "lane api: up to 6 at once (60% of 10) → up to 6 at once (30% of 20); 400,000 tokens (40%) → 450,000 tokens (45%)",
        "lane web removed: its agents stop",
        "lane docs added: claude-code; up to 2 at once (10% of 20); 50,000 tokens (5%); on this computer; writes in **",
        "by rule added: api/v1/** only to lane api"]
    assert keys.describe_spec(LED, LED) == ["no change"]


def test_a_command_on_the_lanes_is_said_by_what_comes_of_it():
    old = {**LED, "seq": 3}
    before = [{"doc": {"body": {"action": "scale_down", "swarm": "bot", "spec_seq": 3, "selector": {"lane": "api"}, "params": {"share": 50}}}}]
    say = lambda action, selector, params=None: keys._describe_on_lanes(old, before, action, selector, params)  # noqa: E731
    assert say("scale_down", {"lane": "api"}, {"share": 20, "hosts": ["self"]})[1:] == [
        "  lane api: up to 5 at once (50% of 10) → up to 2 at once (20% of 10); on this computer, else bob → on this computer"]
    assert say("throttle", {}, {"run_tokens": 500_000})[1].startswith("  at once: 1,000,000 tokens at most → 500,000 tokens at most")
    assert say("pause", {"lane": "api"}) == ["pause on lane api: nothing new begins; who runs goes on"]
    assert "who runs stops" in say("stop", {})[0] and say("recycle", {}) is None
    for action, selector, params in (("scale_down", {"lane": "api"}, {"share": 55}), ("scale_down", {"lane": "gone"}, {"share": 5}), ("throttle", {}, {"agents": 2})):
        with pytest.raises(SystemExit, match="not signed"):
            say(action, selector, params)
    assert keys._describe_on_lanes({"swarm": "bot", **SPEC, "seq": 1}, [], "pause", {}, None) is None


def test_a_lane_s_computers_and_files_are_said_as_lists():
    assert [keys._param(k, v) for k, v in (("hosts", "self, bob"), ("paths", "api/**"), ("share", "20%"), ("agents", "4"))] == [["self", "bob"], ["api/**"], 20, 4]


def test_signing_one_swarm_never_makes_another_out_of_date(owner, tmp_path):
    now = int(time.time())
    a = keys.sign_spec(owner, "bot", SPEC, 1, now=now)
    b = keys.sign_spec(owner, "other", SPEC, 1, now=now + 1)
    signer = _signer(owner, tmp_path)
    signer.trust.ingest(b["org"])                 # the other swarm's word came first
    pump(signer, lambda _p: {"spec": {"doc": a["doc"], "chain": a["chain"]}, "org": a["org"],
                             "orders": []}, lambda *_: None)
    assert signer.effective is not None and signer.effective.spec.seq == 1


def test_keys_spec_signs_the_file_for_the_swarm_named_and_counts_on(owner, tmp_path,
                                                                    monkeypatch):
    import argparse
    import json

    posted = []

    def call(method, path, body):
        if method == "GET":
            return {"spec": posted[-1][1]} if posted else {}
        posted.append((path, body))
        return {}

    monkeypatch.setattr(keys, "_plane", lambda: call)
    f = tmp_path / "spec.json"
    f.write_text(json.dumps(SPEC))                     # no "swarm" in the file
    args = argparse.Namespace(keys_command="spec", swarm="bot", file=f, yes=True)
    assert keys.run(args) == 0 and keys.run(args) == 0
    (_, one), (path, two) = posted
    assert path == "/v1/swarms/bot/spec" and one["doc"]["body"]["swarm"] == "bot"
    assert two["doc"]["body"]["seq"] == 2
    assert two["org"]["freshness"][1]["statement"]["body"]["issued_at"] > \
        one["org"]["freshness"][1]["statement"]["body"]["issued_at"]


def test_keys_signs_what_the_console_asked_or_declines_it(owner, monkeypatch):
    import argparse

    one = keys.sign_spec(owner, "bot", SPEC, 1)
    posted = []
    waiting = [{"id": "r1", "kind": "command", "action": "pause",
                "selector": {"lane": "answers"}, "params": {}},
               {"id": "r2", "kind": "spec", "spec": {**SPEC, "lanes": {"answers": {"replicas": 9}}}}]

    def call(method, path, body):
        if path.endswith("/documents"):
            return {"spec": one}
        if method == "GET":
            return {"slots": [{"state": "signed", "labels": {"lane": "answers"}}],
                    "requests": waiting}
        posted.append((path, body))
        return {}

    monkeypatch.setattr(keys, "_plane", lambda: call)
    shown = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: shown.append(" ".join(map(str, a))))
    answers = iter(["y", "n"])
    monkeypatch.setattr("builtins.input", lambda _q: next(answers))
    assert keys.run(argparse.Namespace(keys_command="sign", swarm="bot", id="r1", yes=False)) == 0
    assert keys.run(argparse.Namespace(keys_command="sign", swarm="bot", id="r2", yes=False)) == 1
    assert any("reaches 1 of 1 agent running" in line for line in shown)
    assert any("answers: 2 → 9 agents" in line for line in shown)       # Keys' own words
    (cmd_path, cmd), (close1, done), (close2, declined) = posted
    assert cmd_path == "/v1/swarms/bot/commands" and cmd["doc"]["body"]["spec_seq"] == 1
    assert (close1, done) == ("/v1/swarms/bot/requests/r1/close", {"status": "done"})
    assert (close2, declined) == ("/v1/swarms/bot/requests/r2/close", {"status": "declined"})


def test_a_ceiling_reaches_every_swarm_that_takes_it(owner, capsys):
    """One of another org in the same workspace refuses it: the rest still get it."""
    from axor_wrap.worker import WorkerError

    took = []

    def call(method, path, body):
        if method == "GET":
            return {"swarms": ["a", "b", "c"]}
        if path == "/v1/swarms/b/ceiling":
            raise WorkerError("HTTP 409 the statement is for another org", status=409)
        took.append(path)
        return {}

    assert keys._post_ceiling(call, owner, {"max_replicas_per_lane": 2}, True)
    assert took == ["/v1/swarms/a/ceiling", "/v1/swarms/c/ceiling"]
    assert "swarm b did not take it" in capsys.readouterr().out

    def away(method, path, body):
        if method == "GET":
            return {"swarms": ["a"]}
        raise WorkerError("not reached")

    with pytest.raises(WorkerError):                 # any other failure is one
        keys._post_ceiling(away, owner, {"max_replicas_per_lane": 1}, True)


def test_a_program_goes_to_the_plane_with_its_org_s_root(owner):
    """The plane checks its signature; a program may have no swarm there."""
    posted = []
    signed = keys.sign_program(owner, {"program": {"id": "auth"}}, 1)
    keys.post_program(lambda *a: posted.append(a), owner, signed)
    (method, path, body), = posted
    assert (method, path) == ("POST", "/v1/programs/auth")
    assert body == {**signed, "org": {"root": [owner["genesis"]]}}
