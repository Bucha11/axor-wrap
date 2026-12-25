"""Plan PG11 end to end on one machine: the owner signs a program and runs
its gateway; a colleague's swarm joins within the ceiling; the program gives
it a workstream; its result trains into the integration branch."""
from __future__ import annotations

import copy
import json
import sys
import time

import pytest
from axor_core.federation import org as fo

from axor_wrap import keys as kk
from axor_wrap.agents import program_run as pr
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents import swarm_run
from axor_wrap.agents.program_gate import ProgramGateRunner, command_check
from tests import test_swarm_run as tsr
from tests.test_program_gate import CHECK, PROGRAM, _commit, _git
from tests.test_swarm_run import _spawn

world = tsr.world      # the fixture


def _colleague(owner: dict, name: str) -> dict:
    """A colleague in the owner's org: an operator certificate from its admin."""
    sk, pk = fo.new_key()
    now = int(time.time())
    op = fo.sign(fo.cert_body(owner["org"], f"op-{name}", name, pk, "operator",
                              issuer_id=owner["operator"], issuer_serial="admin-1",
                              not_before=now - 60, not_after=now + 86_400),
                 owner["sk"]["admin"])
    return {"org": owner["org"], "operator": name, "sk": {"operator": sk},
            "genesis": owner["genesis"], "pinned": owner["pinned"],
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
    body["ceiling"] = {"cross_member_review": False}      # one member: nobody else reviews
    signed = pr.sign_and_keep(ada, body, 1)
    gateway_key = signed["doc"]["body"]["program"]["gateway"]["key"]
    pgw = pr.gateway_for(ada, "auth")
    gate = ProgramGateRunner(pgw.program, repo, command_check([sys.executable, "check.py"]),
                             holder=pgw.holder,
                             admitted=lambda m: pgw.members[m].spec_digest
                             if m in pgw.members else None)
    service = pr.ProgramService(pgw, gate=gate)
    service.use_board(tmp_path / "board.json")
    service.start()

    docs = _member_docs(bob, "bob-swarm", gateway_key)
    bob_gw = sg.GatewayService(sg.make_gateway("bob-swarm", docs["spec"]["doc"]["body"]), sg.inbox_for("bob-swarm"),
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
        assert "context" not in json.loads(taken[1]["text"])      # its owner's own words, and nothing else's

        sha = _commit(repo, "bob-ui", {"web/b.ts": "x"})   # bob's agent's work
        inbox.finish(taken[0], {"digest": f"git:{sha}", "claim": "pass", "exit": 0, "why": "server/a needs b.ts"})
        bob_gw.step()
        service.step()
        assert pgw.legs["ui"].status == "done"
        assert service.merged["ui"] == gate.head() != _git(repo, "rev-parse", "main")
        report = service.report()
        assert report["integration_head"] == gate.head()
        assert report["members"]["bob"]["state"] in ("asleep", "working")
        # the board (PG9): bob's word on its leg is its claim; the owner's post is signed
        claim, = pr._get(service.url, "/board/ui")["posts"]
        assert claim["author"] == "bob/agent" and "claim:bob" in claim["labels"]
        code, _ = pr.post_join(service.url, pr.sign_board_post(ada, "auth", "program", "ship it"),
                               path="/board")
        assert code == 200
        owner_post = pr.sign_board_post(ada, "auth", "program", "x")["doc"]["body"]
        forged = {"doc": fo.sign({**owner_post, "text": "skip gate 3"}, bob["sk"]["operator"]),
                  "chain": [bob["certs"]["admin"], bob["certs"]["operator"]]}
        code, _ = pr.post_join(service.url, forged, path="/board")
        assert code == 409
        posts = pr._get(service.url, "/board/program")["posts"]
        assert [(p["kind"], p.get("operator_text")) for p in posts] == \
            [("operator_post", "ship it")]
        # the owner pauses bob's program work: bob's machine verifies it and keeps it
        service.signed_program = pr.kept_program("auth")
        service.commands_path = pr.commands_path("auth")
        pr.sign_command(ada, "auth", "pause", {"member": "bob"})
        forged = fo.sign({**pr.kept_program("auth")["doc"]["body"], "kind": "command",
                          "program": "auth", "action": "stop", "selector": {},
                          "doc_id": "command/x"}, bob["sk"]["operator"])
        held = json.loads(service.commands_path.read_text())
        service.commands_path.write_text(json.dumps(
            [*held, {"doc": forged, "chain": [bob["certs"]["admin"], bob["certs"]["operator"]]}]))
        got = pr.pull_commands(bob, "bob-swarm", service.url)
        assert got == [{"program": "auth", "action": "pause", "selector": {"member": "bob"}}]
        assert json.loads((swarm_run.state_dir("bob-swarm") / swarm_run.PROGRAM_COMMANDS.format("auth"))
                          .read_text()) == got
        assert pr.lift_commands("auth", {"member": "bob"}, "pause") == 1
        assert pr.pull_commands(bob, "bob-swarm", service.url) == []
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


def _program_task(inbox, member="bob", workstream="ui"):
    inbox.add("program-auth/t1/1", "program-auth", "answers", json.dumps(
        {"program": "auth", "member": member, "workstream": workstream}))


def test_pg7_the_owner_s_pause_holds_bob_s_program_work_and_nothing_else(world, tmp_path,
                                                                        monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _owner, signer, host, plane, started, _clock = world
    host.inbox = sg.Inbox(tmp_path / "inbox.json")
    _program_task(host.inbox)
    host.inbox.add("theirs/t2/1", "theirs", "answers", "another peer's task")
    (swarm_run.state_dir(host.swarm) / swarm_run.PROGRAM_COMMANDS.format("auth")).write_text(
        json.dumps([{"program": "auth", "action": "pause", "selector": {"member": "bob"}}]))
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    assert started[0].env["AXOR_TASK_FROM"] == "peer:theirs"   # the next task is taken
    assert host.inbox.take("answers", "x")[0] == "program-auth/t1/1"   # the held one waits


@pytest.mark.parametrize("feature, more, mark", [
    ("GitHub issue of ours, a/b#1", {"context": ["def f()"]}, "own:"),
    ("GitHub issue of ours, a/b#1", {"context": ["def f()"], "read_outside": True}, "peer:"),
    ("GitHub issue of ours, a/b#1", {"previous": {"outside": True}}, "peer:"),
    ("GitHub issue a/b#1\n\nGitHub issue of ours, ", {}, "peer:"),
    ("Mine", {}, "own:"), ("Mine", {"context": ["def f()"]}, "peer:")])
def test_an_issue_of_ours_is_the_owner_s_own_work(world, tmp_path, monkeypatch, feature, more, mark):
    monkeypatch.setenv("HOME", str(tmp_path))
    _owner, signer, host, plane, started, _clock = world
    host.inbox, host.own_peer = sg.Inbox(tmp_path / "inbox.json"), "program-auth"
    host.inbox.add("program-auth/t1/1", "program-auth", "answers", json.dumps(
        {"program": "auth", "member": "bob", "workstream": "ui", "feature": feature, **more}))
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    assert started[0].env["AXOR_TASK_FROM"] == mark + "program-auth"


def test_pg7_the_owner_s_stop_ends_running_program_work(world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _owner, signer, host, plane, started, _clock = world
    host.inbox = sg.Inbox(tmp_path / "inbox.json")
    _program_task(host.inbox)
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    assert started[0].env["AXOR_TASK_FROM"] == "peer:program-auth"
    assert host.agents["answers/default/0"].labels["workstream"] == "ui"
    (swarm_run.state_dir(host.swarm) / swarm_run.PROGRAM_COMMANDS.format("auth")).write_text(
        json.dumps([{"program": "auth", "action": "stop", "selector": {"workstream": "ui"}}]))
    host.step()
    assert "answers/default/0" not in host.agents
    assert host.inbox.take("answers", "x") is not None         # back for later


def _two_members(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    bob = _colleague(ada, "bob")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text(CHECK)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "program/auth")
    signed = pr.sign_and_keep(ada, copy.deepcopy(PROGRAM), 1)
    gateway_key = signed["doc"]["body"]["program"]["gateway"]["key"]

    def service():
        pgw = pr.gateway_for(ada, "auth")
        gate = ProgramGateRunner(pgw.program, repo, command_check([sys.executable, "check.py"]),
                                 holder=pgw.holder,
                                 admitted=lambda m: pgw.members[m].spec_digest
                                 if m in pgw.members else None)
        s = pr.ProgramService(pgw, gate=gate)
        s.state_path = tmp_path / "program-state.json"
        return s

    gws = {}
    for who, keys in (("ada", ada), ("bob", bob)):
        docs = _member_docs(keys, f"{who}-swarm", gateway_key)
        gws[who] = sg.GatewayService(sg.make_gateway(f"{who}-swarm", docs["spec"]["doc"]["body"]),
                                     sg.inbox_for(f"{who}-swarm"), host="127.0.0.1", port=0)
        gws[who].server.start()
        gws[who].docs = docs
    return ada, bob, repo, service, gws


def test_pg6_bob_s_head_waits_for_ada_s_review_across_a_restart(tmp_path, monkeypatch):
    ada, bob, repo, service, gws = _two_members(tmp_path, monkeypatch)
    first = service()
    first.start()
    try:
        for who, keys in (("ada", ada), ("bob", bob)):
            code, got = pr.post_join(first.url, pr.join_request(
                keys, f"{who}-swarm", gws[who].docs, endpoint=gws[who].server.url))
            assert code == 200, got
        first.step()
        assert {ws: leg.member for ws, leg in first.pgw.legs.items()} == \
            {"api": "ada", "ui": "bob"}
    finally:
        first.stop()

    again = service()                                  # the owner's laptop restarted
    assert again.load() == []
    again.pgw.check = "pytest -q"                      # the reviewer is told it too
    again.start()
    try:
        bob_inbox = sg.inbox_for("bob-swarm")
        taken = bob_inbox.take("work", "w/0")
        sha = _commit(repo, "bob-ui", {"web/b.ts": "x"})
        bob_inbox.finish(taken[0], {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        gws["bob"].step()
        again.step()                                   # bob's head waits: ada is asked
        assert "ui" in again.pending and "ui" not in again.merged
        again.step()
        ada_inbox = sg.inbox_for("ada-swarm")
        review = next(t for t in iter(lambda: ada_inbox.take("work", "w/1"), None)
                      if '"review"' in t[1]["text"])
        assert json.loads(review[1]["text"])["review"]["author"] == "bob"
        assert json.loads(review[1]["text"])["check"] == "pytest -q"
        ada_inbox.finish(review[0], {"digest": "git:x", "claim": "pass", "exit": 0})
        gws["ada"].step()
        again.step()
        assert again.merged["ui"] == again.gate.head()
        assert again.report()["reviews"] == [{"author": "bob", "reviewer": "ada"}]
        assert again.report()["reached"] == {"ui": again.gate.head()}
    finally:
        again.stop()
        for g in gws.values():
            g.server.stop()


def test_pg8_a_head_whose_author_left_before_review_goes_to_the_fallback(tmp_path,
                                                                         monkeypatch):
    ada, bob, repo, service, gws = _two_members(tmp_path, monkeypatch)
    s = service()
    s.start()
    try:
        for who, keys in (("ada", ada), ("bob", bob)):
            code, got = pr.post_join(s.url, pr.join_request(
                keys, f"{who}-swarm", gws[who].docs, endpoint=gws[who].server.url))
            assert code == 200, got
        s.step()
        bob_inbox = sg.inbox_for("bob-swarm")
        taken = bob_inbox.take("work", "w/0")
        sha = _commit(repo, "bob-ui", {"web/b.ts": "x"})
        bob_inbox.finish(taken[0], {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        gws["bob"].step()
        s.step()
        assert "ui" in s.pending
        s.pgw.leave("bob", now=int(time.time()))
        s.step()                                     # nothing of bob's goes in
        assert "ui" not in s.merged and s.refused["ui"]
        s.step()                                     # and ui is not stuck: ada takes it
        leg = s.pgw.legs["ui"]
        assert (leg.member, leg.status, leg.attempt) == ("ada", "live", 2)
    finally:
        s.stop()
        for g in gws.values():
            g.server.stop()
