"""Plan PG11 end to end on one machine: the owner signs a program and runs
its gateway; a colleague's swarm joins within the ceiling; the program gives
it a workstream; its result trains into the integration branch."""
from __future__ import annotations

import copy
import sys
import time

from axor_core.federation import org as fo

from axor_wrap import keys as kk
from axor_wrap.agents import program_run as pr
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents.program_gate import ProgramGateRunner, command_check
from tests.test_program_gate import CHECK, PROGRAM, _commit, _git


def _colleague(owner: dict, name: str) -> dict:
    """A colleague in the owner's org: an operator certificate from its admin."""
    sk, pk = fo.new_key()
    now = int(time.time())
    op = fo.sign(fo.cert_body(owner["org"], f"op-{name}", name, pk, "operator",
                              issuer_id=owner["operator"], issuer_serial="admin-1",
                              not_before=now - 60, not_after=now + 86_400),
                 owner["sk"]["admin"])
    return {"org": owner["org"], "operator": name, "sk": {"operator": sk},
            "certs": {"admin": owner["certs"]["admin"], "operator": op}}


def _member_docs(member: dict, swarm: str, gateway_key: str, **over) -> dict:
    spec = {"lanes": {"work": {"replicas": 1}}, "template": {"id": "w", "version": "1"},
            "pools": ["laptop"], "peers": {"program-auth": {
                "level": "L2", "public_key": gateway_key, "receive_lanes": ["work"]}}, **over}
    now = int(time.time())
    body = {**spec, "kind": "spec", "org": member["org"], "swarm": swarm,
            "doc_id": f"spec/{swarm}", "seq": 1, "issued_at": now, "not_after": now + 86_400,
            "namespace": kk.namespace(member, swarm)}
    doc = fo.sign(body, member["sk"]["operator"])
    return {"spec": {"doc": doc, "seq": 1,
                     "chain": [member["certs"]["admin"], member["certs"]["operator"]]}}


def test_pg11_a_colleague_joins_takes_a_workstream_and_its_head_trains_in(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    bob = _colleague(ada, "bob")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text(CHECK)
    for d in ("server", "web"):
        (repo / d).mkdir()
        (repo / d / "a").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "program/auth")

    body = copy.deepcopy(PROGRAM)
    body["members"]["bob"]["caps"] = {"max_replicas_total": 2}
    signed = pr.sign_and_keep(ada, body, 1)
    gateway_key = signed["doc"]["body"]["program"]["gateway"]["key"]
    pgw = pr.gateway_for(ada, "auth")
    gate = ProgramGateRunner(pgw.program, repo, command_check([sys.executable, "check.py"]),
                             holder=pgw.holder,
                             admitted=lambda m: pgw.members[m].spec_digest
                             if m in pgw.members else None)
    service = pr.ProgramService(pgw, gate=gate)
    service.start()

    docs = _member_docs(bob, "bob-swarm", gateway_key)
    bob_gw = sg.GatewayService(sg.make_gateway("bob-swarm", docs), sg.inbox_for("bob-swarm"),
                               host="127.0.0.1", port=0)
    bob_gw.server.start()
    try:
        code, got = pr.post_join(service.url, pr.join_request(
            bob, "bob-swarm", docs, endpoint=bob_gw.server.url))
        assert code == 200, got
        assert got["member"] == "bob"

        service.step()                                    # ui goes to bob
        leg = pgw.legs["ui"]
        assert (leg.member, leg.attempt) == ("bob", 1)
        inbox = sg.inbox_for("bob-swarm")
        taken = inbox.take("work", "work/default/0")
        assert taken is not None and '"workstream": "ui"' in taken[1]["text"]

        sha = _commit(repo, "bob-ui", {"web/b.ts": "x"})   # bob's agent's work
        inbox.finish(taken[0], {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        bob_gw.step()
        service.step()
        assert pgw.legs["ui"].status == "done"
        assert service.merged["ui"] == gate.head() != _git(repo, "rev-parse", "main")
        report = service.report()
        assert report["integration_head"] == gate.head()
        assert report["members"]["bob"]["state"] in ("asleep", "working")
        # a swarm over the member's caps is refused, every key named
        pgw.leave("bob", now=int(time.time()))
        wide = _member_docs(bob, "bob-swarm", gateway_key,
                            lanes={"work": {"replicas": 9}})
        code, got = pr.post_join(service.url, pr.join_request(
            bob, "bob-swarm", wide, endpoint=bob_gw.server.url))
        assert code == 409 and any("replicas" in r for r in got["refused"]), got
    finally:
        bob_gw.server.stop()
        service.stop()



def test_pg11_a_card_without_an_endpoint_is_refused_at_join(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    pr.sign_and_keep(ada, copy.deepcopy(PROGRAM), 1)
    service = pr.ProgramService(pr.gateway_for(ada, "auth"))
    code, got = service.join({"card": {"body": {"endpoint": ""}}})
    assert code == 409 and "endpoint" in got["refused"][0]
    assert pr.post_join("http://127.0.0.1:9", {})[0] == 0        # nobody there: an answer
