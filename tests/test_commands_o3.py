"""Commands under a pinned org root (plan O3): every one is a document signed
under a chain to the root, for exactly this node, version and delta. What
narrows any certificate that may command signs; anything else only an
operator, while the org's word on revocations is fresh. No unsigned path."""
from __future__ import annotations

import pytest

from axor_wrap.agents.signed import command_actions
from axor_wrap.plane.session import PlaneSession

OWNED = ("org", "operator/ada")


def _session(org, namespaces=OWNED, fresh=True) -> PlaneSession:
    trust = org.trust()
    trust.ingest(org.bundle(age=30 if fresh else 7200))
    return PlaneSession(node_id="n1", require_signed=True,
                        command_verifier=lambda c, v, d, replay=False:
                        trust.verify_command(c, "n1", v, d, namespaces, replay=replay))


def _delta(s: PlaneSession, version: int, delta: dict, command) -> str:
    return s.apply_delta(version, delta, "", "", "", command).kind


def test_an_operator_pauses_and_resumes_its_own(org) -> None:
    s = _session(org)
    assert _delta(s, 1, {"paused": True}, org.command("n1", 1, {"paused": True})) == "applied"
    assert s.paused
    assert _delta(s, 2, {"paused": False},
                  org.command("n1", 2, {"paused": False}, "resume")) == "applied"
    assert not s.paused


def test_nothing_unsigned_and_no_legacy_envelope(org) -> None:
    s = _session(org)
    assert _delta(s, 1, {"paused": True}, None) == "sig_invalid"
    assert s.apply_delta(2, {"paused": True}, "op-1", "t", "00" * 64).kind == "sig_invalid"
    assert not s.paused


def test_a_command_is_bound_to_its_node_version_and_delta(org) -> None:
    s = _session(org)
    cmd = org.command("n1", 1, {"paused": True})
    assert _delta(s, 1, {"stopped": True}, cmd) == "sig_invalid"         # another delta
    assert _delta(s, 2, {"paused": True}, cmd) == "sig_invalid"          # another version
    assert _delta(s, 3, {"paused": True}, org.command("n2", 3, {"paused": True})) == \
        "sig_invalid"                                                    # another node


def test_the_org_brake_narrows_and_cannot_resume(org) -> None:
    s = _session(org, namespaces=("org",))
    assert _delta(s, 1, {"paused": True},
                  org.command("n1", 1, {"paused": True}, by="admin")) == "applied"
    assert _delta(s, 2, {"paused": False},
                  org.command("n1", 2, {"paused": False}, "pause", by="admin")) == "sig_invalid"
    assert _delta(s, 3, {"paused": False},
                  org.command("n1", 3, {"paused": False}, "resume", by="admin")) == "sig_invalid"
    assert s.paused


def test_another_operators_machine_is_not_commanded(org) -> None:
    s = _session(org, namespaces=("org", "operator/bob"))
    assert _delta(s, 1, {"paused": True}, org.command("n1", 1, {"paused": True})) == \
        "sig_invalid"


def test_stale_word_still_stops_and_never_resumes(org) -> None:
    s = _session(org, fresh=False)
    trust_cmds = [(1, {"paused": True}, "pause"), (2, {"paused": False}, "resume")]
    kinds = [_delta(s, v, d, org.command("n1", v, d, a)) for v, d, a in trust_cmds]
    # the operator is not known yet on a stale bundle: chain checks need no
    # freshness, so the pause applies; the resume waits for fresh word
    assert kinds == ["applied", "sig_invalid"] and s.paused


def test_a_revoked_operator_commands_nothing(org) -> None:
    org.revoke("op-1")
    s = _session(org)
    assert _delta(s, 1, {"paused": True}, org.command("n1", 1, {"paused": True})) == \
        "sig_invalid"


def test_an_expired_command_is_refused(org) -> None:
    s = _session(org)
    assert _delta(s, 1, {"paused": True},
                  org.command("n1", 1, {"paused": True}, not_after=-10)) == "sig_invalid"


def test_a_snapshot_replays_only_signed_commands(org) -> None:
    s = _session(org)
    cmds = [{"version": 1, "delta": {"paused": True},
             "command": org.command("n1", 1, {"paused": True})},
            {"version": 2, "delta": {"level_floor": 2},
             "command": org.command("n1", 2, {"level_floor": 2}, "floor")}]
    assert s.apply_snapshot(2, {"paused": True, "level_floor": 2}, cmds).kind == "applied"
    assert s.paused and s.level_floor == 2
    s2 = _session(org)
    forged = [{"version": 1, "delta": {"paused": False}, "command": None}]
    assert s2.apply_snapshot(1, {"paused": False}, forged).kind == "sig_invalid"


@pytest.mark.parametrize(("delta", "narrow"), [
    ({"paused": True}, True), ({"stopped": True}, True), ({"budget_cap_calls": 3}, True),
    ({"level_floor": 2}, True), ({"paused": False}, False), ({"stopped": False}, False),
    ({"pending_injection": {"text": "x"}}, False), ({"replan": {"id": "r"}}, False),
])
def test_what_narrows_is_read_from_the_delta(delta, narrow) -> None:
    narrowing, other = command_actions(delta)
    assert (not other) is narrow


def test_a_stop_survives_a_restart_after_its_command_expired(org) -> None:
    import time as _t

    stop = org.command("n1", 1, {"stopped": True}, "stop")
    later = int(_t.time()) + 3600
    trust = org.trust()
    trust.ingest(org.bundle())
    s = PlaneSession(node_id="n1", require_signed=True,
                     command_verifier=lambda c, v, d, replay=False:
                     trust.verify_command(c, "n1", v, d, OWNED, now=later, replay=replay))
    entries = [{"version": 1, "delta": {"stopped": True}, "command": stop}]
    assert s.apply_snapshot(1, {"stopped": True}, entries).kind == "applied" and s.stopped
    # live, the same expired command is refused
    s2 = PlaneSession(node_id="n1", require_signed=True,
                      command_verifier=lambda c, v, d, replay=False:
                      trust.verify_command(c, "n1", v, d, OWNED, now=later, replay=replay))
    assert s2.apply_delta(1, {"stopped": True}, "", "", "", stop).kind == "sig_invalid"


def test_an_expired_widening_snapshot_entry_is_not_replayed(org) -> None:
    import time as _t

    trust = org.trust()
    trust.ingest(org.bundle())
    resume = org.command("n1", 2, {"paused": False}, "resume")
    later = int(_t.time()) + 3600
    s = PlaneSession(node_id="n1", require_signed=True,
                     command_verifier=lambda c, v, d, replay=False:
                     trust.verify_command(c, "n1", v, d, OWNED, now=later, replay=replay))
    entries = [{"version": 2, "delta": {"paused": False}, "command": resume}]
    assert s.apply_snapshot(2, {"paused": False}, entries).kind == "sig_invalid"


def test_a_delegate_commands_only_the_nodes_its_selector_names(org) -> None:
    from axor_core.federation import org as fo

    d_sk, d_pk = fo.new_key()
    import time as _t
    now = int(_t.time())
    ops = fo.sign(fo.cert_body("acme", "d-1", "ops", d_pk, "service", issuer_id="ada",
                               issuer_serial="op-1", not_before=now - 60,
                               not_after=now + 86400, service_kind="ops_delegate",
                               constraints={"selector": "lane=answers"}), org.op_sk)
    chain = [org.admin, org.op, ops]
    cmd = org.command("n1", 1, {"stopped": True}, "stop", chain=chain, key=d_sk)
    cmd = {"doc": fo.sign({**cmd["doc"]["body"], "scope": {"selector": "lane=answers"}},
                          d_sk), "chain": chain}
    trust = org.trust()
    trust.ingest(org.bundle())
    assert trust.verify_command(cmd, "n1", 1, {"stopped": True}, OWNED) is not None
    assert trust.verify_command(cmd, "n1", 1, {"stopped": True}, OWNED,
                               labels={"node_id": "n1", "lane": "answers"}) is None


def test_an_operator_cannot_lift_the_org_brake(org) -> None:
    s = _session(org)
    assert _delta(s, 1, {"paused": True},
                  org.command("n1", 1, {"paused": True}, by="admin")) == "applied"
    assert _delta(s, 2, {"paused": False},
                  org.command("n1", 2, {"paused": False}, "resume")) == "sig_invalid"
    assert s.paused
    # its own pause it lifts
    s2 = _session(org)
    _delta(s2, 1, {"paused": True}, org.command("n1", 1, {"paused": True}))
    assert _delta(s2, 2, {"paused": False},
                  org.command("n1", 2, {"paused": False}, "resume")) == "applied"


def test_a_stale_higher_pause_does_not_take_the_hold(org) -> None:
    s = _session(org)
    assert _delta(s, 5, {"paused": True}, org.command("n1", 5, {"paused": True})) == "applied"
    assert _delta(s, 2, {"paused": True},
                  org.command("n1", 2, {"paused": True}, by="admin")) == "noop_stale"
    assert _delta(s, 6, {"paused": False},
                  org.command("n1", 6, {"paused": False}, "resume")) == "applied"


def test_a_snapshot_decides_the_hold_in_version_order(org) -> None:
    s = _session(org)
    entries = [{"version": 4, "delta": {"paused": False},
                "command": org.command("n1", 4, {"paused": False}, "resume")},
               {"version": 3, "delta": {"paused": True},
                "command": org.command("n1", 3, {"paused": True}, by="admin")}]
    assert s.apply_snapshot(4, {"paused": True}, entries).kind == "sig_invalid"
