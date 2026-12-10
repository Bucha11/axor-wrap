"""Plan O1–O5, W4 and L5 at the adapter.

The org root is pinned in local config; certificates, revocations and admin
signatures come over the plane and are verified here. The org narrows only,
a wide command needs two admins, and the developer is told."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

from axor_core.federation.org import CERT_TAG, COMMAND_TAG, REVOCATION_TAG, signed_bytes
from axor_core.federation.signing import Ed25519Signer, generate_ed25519_keypair
from axor_wrap.agents import parse_event
from axor_wrap.agents.sidecar import Sidecar, claim_federation
from axor_wrap.plane.org import OrgState
from axor_wrap.plane.session import PlaneSession

NOW = 1_000_000


def _keys():
    priv, pub = generate_ed25519_keypair()
    return Ed25519Signer(priv), pub.hex()


ROOT, ROOT_PUB = _keys()
ALICE, ALICE_PUB = _keys()
BOB, BOB_PUB = _keys()
MALLORY, MALLORY_PUB = _keys()


def _cert(pub, operator):
    cert = {"pubkey": pub, "kind": "seat", "operator": operator, "machines": [],
            "role": "org_admin", "not_after": NOW + 3600}
    return {"cert": cert, "sig": ROOT.sign(signed_bytes(CERT_TAG, cert)).hex()}


REVOCATIONS = {"list": {"revoked": [], "issued": NOW - 10},
               "sig": ROOT.sign(signed_bytes(REVOCATION_TAG,
                                             {"revoked": [], "issued": NOW - 10})).hex()}
CERTS = [_cert(ALICE_PUB, "alice"), _cert(BOB_PUB, "bob")]


def _doc(seq, delta, selector=None, signers=(ALICE,), reason="incident 7", **extra):
    payload = {"seq": seq, "selector": selector or {"federation": "fa"},
               "delta": delta, "reason": reason, **extra}
    msg = signed_bytes(COMMAND_TAG, payload)
    pubs = {ALICE: ALICE_PUB, BOB: BOB_PUB, MALLORY: MALLORY_PUB}
    return {"payload": payload, "admin_certs": CERTS, "revocations": REVOCATIONS,
            "signatures": [{"pubkey": pubs[s], "sig": s.sign(msg).hex()} for s in signers]}


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setenv("AXOR_ORG_ROOT", ROOT_PUB)
    monkeypatch.setenv("AXOR_ORG_SEAT", '{"kind": "seat", "team": "core", "federation": "fa"}')
    monkeypatch.setattr("axor_wrap.plane.org.time.time", lambda: NOW)
    s = PlaneSession(node_id="seat-a.impl", local_budget_cap=100)
    s.org = OrgState.from_config("seat-a.impl")
    return s


def test_an_org_stop_by_one_admin_reaches_its_federation(session) -> None:
    effect = session.apply_org(_doc(1, {"stop": True}))
    assert effect.kind == "applied" and session.stopped
    assert session.org.log[0]["signers"] == ["alice"]
    assert session.outbox[-1]["kind"] == "org_ack"
    assert session.apply_org(_doc(1, {"pause": True})).kind == "noop_stale"


def test_a_wide_command_needs_two_admins(session) -> None:
    wide = {"all": True}
    assert session.apply_org(_doc(1, {"pause": True}, wide)).kind == "quorum_insufficient"
    assert not session.paused
    assert session.apply_org(_doc(2, {"pause": True}, wide, signers=(ALICE, BOB))).kind \
        == "applied" and session.paused
    many = _doc(3, {"budget_cap": 50}, reach_nodes=40)
    assert session.apply_org(many).kind == "quorum_insufficient"


def test_the_org_cannot_widen_inject_or_resume(session) -> None:
    for seq, delta in enumerate(({"pending_injection": {"text": "do x"}}, {"stop": False},
                                 {"breaker_reset": "t"}), start=1):
        assert session.apply_org(_doc(seq, delta)).kind == "sig_role_insufficient"
    assert session.apply_org(_doc(9, {"budget_cap": 500})).kind == "rejected_widening"
    assert session.budget_cap_calls == 100


def test_only_certified_admins_sign(session) -> None:
    assert session.apply_org(_doc(1, {"stop": True}, signers=(MALLORY,))).kind == "sig_invalid"
    assert not session.stopped
    bare = PlaneSession(node_id="n")
    assert bare.apply_org(_doc(1, {"stop": True})).kind == "sig_invalid"


def test_a_command_for_another_team_does_not_reach(session) -> None:
    effect = session.apply_org(_doc(1, {"stop": True}, {"federation": "fb"}))
    assert effect.kind == "noop_not_addressed" and not session.stopped


def test_a_ceiling_and_a_revocation_narrow_tools(session) -> None:
    from axor_core.kernel.org import Posture

    session.org.local = Posture(tools=frozenset({"read", "bash", "write"}))
    effect = session.apply_org(_doc(1, {"policy": {"tools": ["read", "write", "webfetch"]}}))
    assert effect.kind == "applied" and "webfetch" in effect.detail   # widening: a no-op
    assert "ceiling" in session.org.tool_refusal("bash")
    session.apply_org(_doc(2, {"revoke_capability": "write"}))
    assert "revoked" in session.org.tool_refusal("write")
    assert session.org.tool_refusal("read") is None


def test_the_developer_sees_what_the_org_did(session) -> None:
    class _Link:
        def __init__(self, s):
            self.session = s

        def posture(self):
            return "running"

        def budget_cap_calls(self):
            return None

        def tool_refusal(self, tool):
            return session.org.tool_refusal(tool)

        def org_log(self):
            return list(session.org.log)

        def submit(self, fn):
            pass

        def close(self):
            pass

    session.apply_org(_doc(1, {"revoke_capability": "bash"}))
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: _Link(session))
    out = car.handle(parse_event("claude-code", {
        "session_id": "s1", "cwd": "/repo", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_use_id": "t1"}))
    assert out["allow"] is False and "revoked" in out["reason"]
    assert "alice" in out.get("user_message", "") and "incident 7" in out["user_message"]


def test_one_federation_per_os_user(tmp_path) -> None:
    other = os.getppid()                                    # alive, not us
    assert claim_federation(str(tmp_path), "aaaa", pid=other) is None
    assert "another federation" in claim_federation(str(tmp_path), "bbbb")
    assert claim_federation(str(tmp_path), "aaaa") is None  # the same federation
    assert claim_federation(str(tmp_path), "") is None      # open posture claims nothing


def test_the_runner_reports_the_exit_it_saw(tmp_path) -> None:
    from axor_wrap.agents.runners import CliAgent

    agent = CliAgent("claude-code", workspace=str(tmp_path), tree_run="", role="impl",
                     command=[sys.executable, "-c", "print('{\"result\": \"ok\"}')"],
                     report=lambda n: {"known": True})

    class _Env:
        node_id, task, lineage = "impl-1", "t", None

    async def run() -> None:
        async for _ in agent.stream(_Env()):
            pass

    asyncio.run(run())
    assert agent.exit_observed("impl-1") == {"returncode": 0, "observed_by": "axor-wrap runner"}
    assert agent.exit_observed("other") is None


def test_a_supervised_exit_rides_as_plane_telemetry() -> None:
    from axor_wrap.plane.client import PlaneClient
    from axor_wrap.plane.session import PlaneSession

    c = PlaneClient.__new__(PlaneClient)
    c._seq, c.session = 0, PlaneSession(node_id="tree")
    line = c._line({"kind": "node_exited", "payload": {"child_node_id": "w1"}})
    assert "schema_version" not in line and line["payload"]["child_node_id"] == "w1"
    assert c._line({"kind": "heartbeat"})["schema_version"] == "1.0"


def test_the_tree_reports_a_child_exit_to_the_plane() -> None:
    from axor_wrap.agents.tree import TreeExecutor

    sent: list = []
    ex = TreeExecutor.__new__(TreeExecutor)
    ex.plane = type("P", (), {"emit": lambda self, lines: sent.extend(lines)})()
    ex.note_exit("w1a", {"returncode": 0, "observed_by": "axor-wrap runner"})
    assert sent == [{"kind": "node_exited", "payload": {
        "child_node_id": "w1a", "returncode": 0, "observed_by": "axor-wrap runner"}}]
