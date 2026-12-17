"""Plan U0, minimal axor Keys: an org made on this machine, a spec and a
command shown in words, signed, and taken by the client's signer through the
plane."""
from __future__ import annotations

import stat
import time

import pytest
from axor_core.federation import org as fo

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
    assert signer.effective.lanes["answers"].paused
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


def test_changes_in_words():
    old = {"swarm": "bot", **SPEC}
    new = {"swarm": "bot", **SPEC, "lanes": {"answers": {"replicas": 3},
                                            "review": {"replicas": 1}}, "pools": ["ci"]}
    assert keys.describe_spec(old, new) == [
        "answers: 2 → 3 agents", "lane review added: 1 agent",
        'pools: ["laptops"] → ["ci"]']
    assert keys.describe_spec(None, old) == ["a new swarm", "lane answers: 2 agents (default 2)"]
    slots = [{"state": "signed", "labels": {"lane": "answers"}},
             {"state": "signed", "labels": {"lane": "review"}},
             {"state": "fenced", "labels": {"lane": "answers"}}]
    assert keys.describe_command("pause", {"lane": "answers"}, None, slots) == \
        "pause on lane=answers: reaches 1 of 2 agents running"
    assert keys.describe_command("stop", {}, None, slots).endswith("reaches 2 of 2 agents running")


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
