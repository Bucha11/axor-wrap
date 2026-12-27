"""A task between swarms on this machine: whose the other swarm is, how long
its sender stands behind it, and what ends with it (spec v2 Ch.4 §4c)."""
from __future__ import annotations

import json
import time

import pytest
from axor_core.federation import org as fo
from axor_core.federation.peer_http import PeerRefused
from axor_core.federation.swarm_gateway import SwarmGateway

from axor_wrap import cli, connection, keys, worker
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents import swarm_run, taxonomy
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.sidecar import Sidecar
from axor_wrap.agents.signed import OrgTrust
from tests import test_program_train, test_solo
from tests import test_swarm_run as tsr
from tests.test_swarm_run import _spawn

world = tsr.world                                   # the fixtures
solo, run = test_solo.solo, test_program_train.run
leases = pytest.mark.skipif(not hasattr(SwarmGateway, "renewal"), reason="an axor-core from before leases")


class Swarm:
    """One swarm of ``who``, its spec signed and taken as from the plane."""

    def __init__(self, who: dict, name: str, peer: str, **lanes) -> None:  # noqa: ANN003
        self.name = name
        body = {"lanes": {"answers": {"replicas": 1}, "asks": {"replicas": 1}},
                "template": {"id": "worker", "version": "7"}, "pools": ["laptops"],
                "peers": {peer: {"level": "L1", "public_key": fo.public_of(swarm_run.federation_key(peer)), **lanes}}}
        spec = keys.sign_spec(who, name, body, 1)
        self.docs = {"spec": {"doc": spec["doc"], "chain": spec["chain"]}, "org": spec["org"]}
        self.trust = OrgTrust(who["pinned"])
        self.trust.ingest(self.docs["org"])
        self.body = self.trust.spec(name, self.docs)
        self.gateway = sg.make_gateway(name, self.body, self.trust.org(self.body))

    def serve(self) -> sg.GatewayService:
        service = sg.GatewayService(self.gateway, sg.inbox_for(self.name), host="127.0.0.1", port=0,
                                    card=lambda: sg.card_of(self.name, self.docs), org=lambda: self.trust.org(self.body))
        service.server.start()
        return service


@pytest.fixture
def two(tmp_path, monkeypatch):  # noqa: ANN001, ANN201
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = keys.init("acme", "ada")
    ours, theirs = Swarm(ada, "ours", "theirs", send_lanes=["asks"]), Swarm(ada, "theirs", "ours", receive_lanes=["answers"])
    service = theirs.serve()
    yield ours, theirs, service
    service.server.stop()


def _ask(ours: Swarm, service: sg.GatewayService, work, **more) -> dict:  # noqa: ANN001, ANN003
    return sg.ask(ours.gateway, "theirs", service.server.url, from_lane="asks", lane="answers", text="why is it flaky?",
                  sleep=work, poll_s=0, card=sg.card_of("ours", ours.docs), **{"wait_s": 20, **more})


@pytest.mark.parametrize(("result", "marked"), [({"outside": False}, False), ({"outside": True}, True), ({}, True)])
@leases
def test_two_swarms_of_one_operator_know_each_other(two, result, marked):
    ours, theirs, service = two
    seen: list[dict] = []

    def works(_s: float) -> None:
        if (taken := service.inbox.take("answers", "answers/default/0")) is not None:
            seen.append(taken[1])
            service.inbox.finish(taken[0], {"claim": "pass", "digest": "", **result})
        service.step()
    got = _ask(ours, service, works)
    assert ours.gateway.standing("theirs") == theirs.gateway.standing("ours") == "intra"
    assert seen[0]["clean"] is True                                        # its owner's own words
    # and what an agent says is clean only where it is known to have read nothing from outside
    assert got["channel"] == "l2" and got["untrusted"] is marked


def test_without_its_operator_s_key_here_a_swarm_is_any_other_peer(two, monkeypatch):
    ours, theirs, service = two
    assert "chain" in sg.card_of("ours", ours.docs)
    monkeypatch.setattr(keys, "load", lambda: (_ for _ in ()).throw(SystemExit("no keys")))
    assert "chain" not in sg.card_of("ours", ours.docs)

    def works(_s: float) -> None:
        if (taken := service.inbox.take("answers", "s")) is not None:
            assert taken[1]["clean"] is False
            service.inbox.finish(taken[0], {"claim": "pass", "digest": "", "outside": False})
        service.step()
    assert _ask(ours, service, works)["untrusted"] is True and ours.gateway.standing("theirs") is None


def test_a_task_in_its_owner_s_own_words_is_run_as_such(world, tmp_path):
    _owner, signer, host, plane, started, _clock = world
    host.inbox, host.workdir = sg.Inbox(tmp_path / "inbox.json"), tmp_path
    host.inbox.add("theirs/t1/1", "theirs", "answers", "summarise it", clean=True)
    host.inbox.leased("theirs/t1/1", 5.0)
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    assert started[0].env["AXOR_TASK_FROM"] == "own:theirs"
    assert sg.lease_until(started[0].env["AXOR_LEASE"]) == 5.0
    host.inbox.finish("theirs/t1/1", {"claim": "pass"})
    host.inbox.reported("theirs/t1/1")
    assert not host.inbox.lease("theirs/t1/1").exists()


@leases
def test_the_lease_is_kept_before_a_host_may_take_the_task_and_follows_each_renewal(two):
    ours, _theirs, service = two
    left: list[float] = []

    def works(_s: float) -> None:
        [(key, item)] = service.inbox.all()
        if item["status"] == "pending":
            service.inbox.take("answers", "s")
        left.append(sg.lease_until(service.inbox.lease(key)) - time.time())
        if len(left) == 3:
            service.inbox.leased(key, 1.0)                               # as if nobody had been heard since
        if len(left) == 6:
            service.inbox.finish(key, {"claim": "pass", "digest": ""})
        service.step()
    now = [time.time()]

    def clock() -> float:                                                  # half a minute at each look
        now[0] += 15
        return now[0]
    _ask(ours, service, works, clock=clock, wait_s=600)
    assert 800 < left[0] <= 900 and left[-1] > 800


def _call(car: Sidecar, root: str, tool: str, args: dict, env: dict) -> dict:
    return car.handle(parse_event("claude-code", {"session_id": "A", "cwd": root, "hook_event_name": "PreToolUse",
                                                  "tool_name": tool, "tool_input": args, "tool_use_id": "1"}, env))


def test_past_its_lease_an_agent_works_on_and_sends_nothing_out(tmp_path):
    root, lease = str(tmp_path), tmp_path / "lease.json"
    car = Sidecar(root, enforce=True, link_factory=lambda n: None)
    env = {"AXOR_LEASE": str(lease)}
    out = [("WebFetch", {"url": "https://docs.python.org/3/"}), ("Bash", {"command": "git push origin main"}),
           ("Bash", {"command": "gh pr create --fill"}), ("mcp__github__create_issue", {"title": "x"})]
    here = [("Read", {"file_path": f"{root}/a.py"}), ("Write", {"file_path": f"{root}/a.py", "content": "x = 1"}),
            ("Bash", {"command": "pytest -q"}), ("Bash", {"command": "git add -A && git commit -m x"})]
    lease.write_text(json.dumps({"until": time.time() - 1}))
    for tool, args in out:
        got = _call(car, root, tool, args, env)
        assert got["allow"] is False and "was not heard" in got["reason"], (tool, args)
        assert got.get("halt") is not True
    for tool, args in here:
        assert (got := _call(car, root, tool, args, env))["allow"], got
    lease.write_text(json.dumps({"until": time.time() + 60}))              # heard again
    assert all("was not heard" not in str(_call(car, root, t, a, env).get("reason")) for t, a in out)
    lease.write_text("{")                                                   # what cannot be read holds nothing open
    assert _call(car, root, *out[0], env)["allow"] is False
    lease.unlink()                                                          # no lease was given: as before
    assert "was not heard" not in str(_call(car, root, *out[0], env).get("reason"))


@pytest.mark.parametrize(("command", "out"), [
    ("curl https://x.y", True), ("python3 send.py", True), ("npm ci", True), ("git -C a fetch", True), ("ls && gh api x", True),
    ("git add . && git push", True), ("git log $(curl x.y)", True), ("git add -A; git commit -m 'one | two'", True),
    ("git add -A && git commit -m x", False),
    ("git status", False), ("ruff check .", False), ("grep -r push src | head", False)])
def test_what_goes_out(command, out):
    assert taxonomy.goes_out("bash", {"command": command}) is out


@leases
def test_a_part_ends_with_the_task_it_is_a_part_of(two, tmp_path):
    ours, theirs, service = two
    ada = keys.load()
    key: list[str] = []

    def mid() -> tuple[sg.Part, Swarm, sg.GatewayService]:
        # theirs gives a part on to a third swarm
        body = {**{k: v for k, v in theirs.body.items() if k in ("lanes", "template", "pools", "peers")}}
        third = Swarm(ada, "third", "theirs", receive_lanes=["answers"])
        body["peers"] = {**body["peers"], "third": {"level": "L1", "send_lanes": ["answers"], "public_key": fo.public_of(
            swarm_run.federation_key("third"))}}
        spec = keys.sign_spec(ada, "theirs", body, 2)
        docs = {"spec": {"doc": spec["doc"], "chain": spec["chain"]}, "org": spec["org"]}
        gw = sg.make_gateway("theirs", theirs.trust.spec("theirs", docs), theirs.trust.org(theirs.body))
        return sg.Part(gw, service.inbox, key[0]), gw, third.serve()
    asked: dict = {}

    def works(_s: float) -> None:
        if asked:
            return
        [(k, _)] = service.inbox.all()
        with pytest.raises(ValueError, match="no agent here works"):
            sg.Part(theirs.gateway, service.inbox, k)
        service.inbox.take("answers", "s")
        key.append(k)
        part, gw, last = mid()

        def stopped(_s: float) -> None:
            service.inbox.drop(k)                                          # who asked has cancelled it
        try:
            asked.update(sg.ask(gw, "third", last.server.url, from_lane="answers", lane="answers", text="a part",
                                wait_s=20, sleep=stopped, poll_s=0, card=sg.card_of("theirs", theirs.docs), part_of=part))
            last.step()
            [(_, item)] = sg.inbox_for("third").all()
            asked["third"] = item["status"], item["clean"]
            service.inbox.leased(k, 1.0)
            with pytest.raises(PeerRefused, match="cancelled|not heard"):
                sg.ask(gw, "third", last.server.url, from_lane="answers", lane="answers", text="more", wait_s=1, poll_s=0,
                       part_of=part)
        finally:
            last.server.stop()
    sg.ask(ours.gateway, "theirs", service.server.url, from_lane="asks", lane="answers", text="all of it", wait_s=0.5,
           sleep=works, poll_s=0, card=sg.card_of("ours", ours.docs))
    assert asked["cancelled"] is True and asked["result"] is None and asked["third"] == ("cancelled", True)


@leases
def test_a_program_stands_behind_the_work_it_gave_out_beside_its_passes(run, solo, monkeypatch):
    r = run()
    inbox = r.inbox
    [(key, _), *_rest] = [(k, v) for k, v in inbox.all() if v["status"] == "pending"]
    inbox.leased(key, 1.0)
    r.service.renew()
    assert sg.lease_until(inbox.lease(key)) > time.time() + 800
    monkeypatch.setattr(sg, "RENEW_S", 0.01)
    inbox.leased(key, 1.0)
    r.service._over.clear()
    import threading
    threading.Thread(target=r.service._stand, daemon=True).start()
    end = time.time() + 5
    while sg.lease_until(inbox.lease(key)) == 1.0 and time.time() < end:
        time.sleep(0.01)
    r.service._over.set()
    assert sg.lease_until(inbox.lease(key)) > time.time() + 800


def test_the_part_a_task_is_of_is_said_on_the_command_line(two, monkeypatch, capsys):
    ours, _theirs, service = two
    from axor_wrap.agents import signed

    said: dict = {}
    monkeypatch.setattr(signed, "org_root", lambda: ours.trust.pinned)
    monkeypatch.setattr(worker, "http_client", lambda *_a: lambda *_b: ours.docs)
    monkeypatch.setattr(sg, "ask", lambda gw, *a, **k: said.update(k, org=gw) or {})
    monkeypatch.setattr(connection, "plane_url", lambda: "http://127.0.0.1:1")
    monkeypatch.setattr(connection, "ingest_key", lambda: "k")
    code = cli.main(["swarm", "ask", "ours", "x", "--peer", "theirs", "--url", service.server.url, "--lane", "answers",
                     "--from-lane", "asks", "--part-of", "nobody/1/1"])
    assert code == 2 and not said and ("no agent here works" in capsys.readouterr().err or not hasattr(SwarmGateway, "renewal"))
