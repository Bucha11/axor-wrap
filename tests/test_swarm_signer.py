"""Plan M13: the client's signer signs a controller's order only within the
spec an operator signed, merges only on its repository's gate, and keeps
running agents alive through a plane outage only up to offline_grace."""
from __future__ import annotations

import time

import pytest
from axor_core.federation import org as fo
from axor_core.kernel.org import Refusal

from axor_wrap.agents.swarm_pump import take_documents
from axor_wrap.agents.swarm_signer import HostInfo, SwarmSigner
from tests.org_kit import DAY, ORG, OrgKit

NS = "operator/ada/swarm/bot"
SPEC = {"swarm": "bot", "lanes": {"answers": {"replicas": 2}},
        "template": {"id": "worker", "version": "7"}, "pools": ["laptops"]}
REPO = "acme/bot"
MAIN = "a" * 40
HOSTS = {"h1": HostInfo("laptops"), "h2": HostInfo("laptops"),
         "g1": HostInfo("laptops", gate=True), "x1": HostInfo("elsewhere")}


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


def _spec(org: OrgKit, body: dict, seq: int) -> dict:
    now = int(time.time())
    doc = fo.sign({"kind": "spec", "org": ORG, "doc_id": "spec/bot", "seq": seq,
                   "issued_at": now - 60, "not_after": now + 30 * DAY, "namespace": NS,
                   **body}, org.op_sk)
    return {"doc": doc, "chain": [org.admin, org.op]}


def _service(org: OrgKit, serial: str, kind: str, constraints=None):
    sk, pk = fo.new_key()
    now = int(time.time())
    cert = fo.sign(fo.cert_body(ORG, serial, f"{kind}-1", pk, "service", issuer_id="ada",
                                issuer_serial="op-1", not_before=now - DAY,
                                not_after=now + 30 * DAY, service_kind=kind,
                                constraints=constraints), org.op_sk)
    return sk, [org.admin, org.op, cert]


def _gate(org: OrgKit, head: str, base: str = MAIN, *, repo: str = REPO, passed=True,
          gate=None, lane: str = "answers") -> dict:
    sk, chain = gate or _service(org, "gate-1", "gate", {"repo": repo})
    now = int(time.time())
    doc = fo.sign({"kind": "gate_result", "org": ORG, "doc_id": f"gate/{head}", "seq": 1,
                   "issued_at": now - 5, "not_after": now + 3600, "namespace": NS,
                   "scope": {"repo": repo}, "repo": repo, "lane": lane, "head_sha": head,
                   "base_sha": base, "verdict": "pass" if passed else "fail"}, sk)
    return {"doc": doc, "chain": chain}


@pytest.fixture
def setup():
    org = OrgKit()
    clock = Clock()
    trust = org.trust()
    env = _spec(org, SPEC, 1)
    trust.ingest(org.bundle(env))
    sk, chain = _service(org, "signer-1", "signer")
    signer = SwarmSigner(trust, "bot", NS, signer_sk=sk, signer_chain=chain, repo=REPO,
                         hosts=HOSTS, main_sha=lambda: MAIN, clock=clock)
    assert signer.take_spec(env) is None
    return org, trust, signer, clock


def _spawn(slot="answers-default-0", attempt=1, host="h1", **over):
    return {"kind": "spawn_order", "slot": slot, "lane": "answers", "variant": "default",
            "attempt": attempt, "host": host, "template": "worker@7", **over}


def test_m13_spawns_within_replicas_only(setup):
    _org, _trust, signer, _clock = setup
    assert "signed" in signer.sign(_spawn("s0"))
    assert "signed" in signer.sign(_spawn("s1", host="h2"))
    assert "beyond replicas" in signer.sign(_spawn("s2"))["refused"]


@pytest.mark.parametrize("over,why", [({"host": "g1"}, "gate host"),
                                      ({"host": "x1"}, "outside the spec's pools"),
                                      ({"host": "evil"}, "not one this signer knows"),
                                      ({"template": "worker@8"}, "template"),
                                      ({"lane": "safety"}, "no lane"),
                                      ({"attempt": 2}, "attempt 1")])
def test_m13_a_spawn_outside_the_spec_is_refused_and_logged(setup, over, why):
    _org, _trust, signer, _clock = setup
    out = signer.sign(_spawn(**over))
    assert why in out["refused"]
    assert signer.decisions[-1]["ok"] is False


def test_m13_merges_only_on_this_repository_s_gate_for_current_main(setup):
    org, _trust, signer, _clock = setup
    head = "b" * 40
    signer.sign(_spawn("s0"))
    order = {"kind": "merge_order", "repo": REPO, "head_sha": head, "base_sha": MAIN,
             "slot": "s0"}
    assert "signed" in signer.sign({**order, "gate": _gate(org, head)})
    # judged as another lane's PR (its own deck items would count): refused
    assert "another lane" in signer.sign({**order, "gate": _gate(org, head,
                                                                 lane="safety")})["refused"]
    assert "no slot" in signer.sign({**order, "slot": "s9",
                                     "gate": _gate(org, head)})["refused"]
    # a "passed" written by an agent's host daemon: a host key, not the gate's
    host = _service(org, "host-1", "host")
    forged = _gate(org, head, gate=host)
    assert "does not hold" in signer.sign({**order, "gate": forged})["refused"]
    other_repo = _gate(org, head, gate=_service(org, "gate-2", "gate", {"repo": "acme/x"}),
                       repo="acme/x")
    assert "refused" in signer.sign({**order, "gate": other_repo})
    stale = _gate(org, head, base="c" * 40)
    assert "no longer main" in signer.sign({**order, "base_sha": "c" * 40,
                                            "gate": stale})["refused"]
    assert "did not pass" in signer.sign({**order, "gate": _gate(org, head,
                                                                 passed=False)})["refused"]
    assert "another head" in signer.sign({**order, "head_sha": "d" * 40,
                                          "gate": _gate(org, head)})["refused"]


def test_m13_a_lease_only_for_an_attempt_it_spawned_and_ends_after_offline_grace(setup):
    _org, _trust, signer, clock = setup
    assert "signed" in signer.sign(_spawn("s0"))
    lease = {"kind": "lease_order", "slot": "s0", "attempt": 1, "until": clock.t + 600}
    assert "signed" in signer.sign(lease)
    assert "refused" in signer.sign({**lease, "slot": "s9"})
    # the plane goes silent: running agents keep their leases for a while
    clock.t += 1200
    assert "signed" in signer.sign({**lease, "until": clock.t + 300})
    assert "unreachable" in signer.sign(_spawn("s1", host="h2"))["refused"]
    clock.t += 1200          # past offline_grace (1800s) from the plane's last word
    assert "unreachable" in signer.sign({**lease, "until": clock.t + 60})["refused"]
    signer.plane_seen()
    assert "signed" in signer.sign({**lease, "until": clock.t + 60})


def test_m13_a_fenced_attempt_gets_no_lease_and_the_slot_restarts_at_the_next(setup):
    _org, _trust, signer, clock = setup
    signer.sign(_spawn("s0"))
    signer.fenced("s0", 1)
    lease = {"kind": "lease_order", "slot": "s0", "attempt": 1, "until": clock.t + 60}
    assert "refused" in signer.sign(lease)
    assert "signed" in signer.sign(_spawn("s0", attempt=2, host="h2"))


def test_m13_a_narrowing_command_applies_and_a_newer_spec_widens(setup):
    org, trust, signer, _clock = setup
    now = int(time.time())
    cmd = fo.sign({"kind": "command", "org": ORG, "doc_id": "command/1", "seq": 1,
                   "issued_at": now - 5, "not_after": now + 300, "namespace": NS,
                   "action": "pause", "swarm": "bot", "spec_seq": 1,
                   "selector": {"lane": "answers"}}, org.op_sk)
    assert signer.take_command({"doc": cmd, "chain": [org.admin, org.op]}) is None
    assert "held" in signer.sign(_spawn("s0"))["refused"]
    wider = _spec(org, {**SPEC, "lanes": {"answers": {"replicas": 3}}}, 2)
    # not yet named by fresh word: not taken
    assert signer.take_spec(wider) is not None
    trust.ingest(org.bundle(wider))
    assert signer.take_spec(wider) is None
    for i, host in enumerate(("h1", "h2", "h1")):
        assert "signed" in signer.sign(_spawn(f"s{i}", host=host))
    # an older version never comes back
    assert signer.take_spec(_spec(org, SPEC, 1)) is not None


def _command(org: OrgKit, action: str, selector: dict, doc: str, *, ns: str = NS,
             params: dict | None = None) -> dict:
    now = int(time.time())
    body = {"kind": "command", "org": ORG, "doc_id": doc, "seq": 1, "issued_at": now - 5,
            "not_after": now + 300, "namespace": ns, "action": action, "swarm": "bot",
            "spec_seq": 1, "selector": selector}
    if params is not None:
        body["params"] = params
    return {"doc": fo.sign(body, org.op_sk), "chain": [org.admin, org.op]}


def test_m13_a_live_attempt_is_not_respawned_past_replicas(setup):
    _org, _trust, signer, _clock = setup
    signer.sign(_spawn("s0"))
    signer.sign(_spawn("s1", host="h2"))
    assert "fence it first" in signer.sign(_spawn("s0", attempt=2, host="h2"))["refused"]


def test_m13_only_the_checked_fields_are_signed_and_the_labels_are_its_own(setup):
    _org, _trust, signer, clock = setup
    out = signer.sign(_spawn("s0", labels={"lane": "other", "host": "h9"}, env={"X": "1"},
                             scope={"repo": "x"}))
    body = out["signed"]["doc"]["body"]
    assert "env" not in body and "x" not in str(body.get("scope"))
    assert body["labels"]["lane"] == "answers" and body["labels"]["host"] == "h1"
    lease = signer.sign({"kind": "lease_order", "slot": "s0", "attempt": 1,
                         "until": clock.t + 60, "host": "h2"})
    assert lease["signed"]["doc"]["body"]["host"] == "h1"


def test_m13_holds_bind_the_signer_itself(setup):
    org, _trust, signer, clock = setup
    signer.sign(_spawn("s0"))
    assert signer.take_command(_command(org, "stop", {"host": "h2"}, "c1")) is None
    assert "held" in signer.sign(_spawn("s1", host="h2"))["refused"]
    assert signer.take_command(_command(org, "stop", {"lane": "answers"}, "c2")) is None
    lease = {"kind": "lease_order", "slot": "s0", "attempt": 1, "until": clock.t + 60}
    assert signer.sign(lease)["refused"] == "stopped"


def test_m13_a_scale_down_ends_the_leases_past_the_count(setup):
    org, _trust, signer, clock = setup
    signer.sign(_spawn("s0"))
    signer.sign(_spawn("s1", host="h2"))
    assert signer.take_command(_command(org, "scale_down", {"lane": "answers"}, "c1",
                                        params={"replicas": 1})) is None
    lease = {"kind": "lease_order", "attempt": 1, "until": clock.t + 60}
    assert "signed" in signer.sign({**lease, "slot": "s0"})
    assert "beyond replicas" in signer.sign({**lease, "slot": "s1"})["refused"]


def test_m13_a_command_from_outside_the_swarm_s_namespace_is_refused(setup):
    org, _trust, signer, _clock = setup
    other = _command(org, "halt_merge_train", {}, "c1", ns="operator/ada/other")
    assert "namespace" in signer.take_command(other)


def test_m13_an_order_it_cannot_sign_takes_no_replica(setup):
    _org, _trust, signer, _clock = setup
    assert "refused" in signer.sign(_spawn("s0", attempt=1.0))
    assert "s0" not in signer.attempts


def test_m13_a_restart_keeps_narrowing_attempts_and_sequence(setup, tmp_path):
    org, trust, _signer, clock = setup
    sk, chain = _service(org, "signer-2", "signer")
    path = tmp_path / "signer.json"

    def make():
        return SwarmSigner(trust, "bot", NS, signer_sk=sk, signer_chain=chain, repo=REPO,
                           hosts=HOSTS, main_sha=lambda: MAIN, clock=clock,
                           state_path=path)

    first = make()
    env = _spec(org, SPEC, 1)            # signed anew: the org's word names this one
    trust.ingest(org.bundle(env))
    assert first.take_spec(env) is None
    first.sign(_spawn("s0"))
    assert first.take_command(_command(org, "halt_merge_train", {}, "c1")) is None
    again = make()
    assert again.effective.merge_halted
    assert again.attempts["s0"].live
    lease = again.sign({"kind": "lease_order", "slot": "s0", "attempt": 1,
                        "until": clock.t + 60})
    assert lease["signed"]["doc"]["body"]["seq"] == 2
    head = "b" * 40
    merge = {"kind": "merge_order", "repo": REPO, "head_sha": head, "base_sha": MAIN,
             "slot": "s0", "gate": _gate(org, head)}
    assert "halted" in again.sign(merge)["refused"]


def _delegate(org: OrgKit, constraints: dict, *, not_after: int | None = None):
    sk, pk = fo.new_key()
    now = int(time.time())
    cert = fo.sign(fo.cert_body(ORG, "ops-1", "ops-agent", pk, "service", issuer_id="ada",
                                issuer_serial="op-1", not_before=now - DAY,
                                not_after=not_after or now + DAY, service_kind="ops_delegate",
                                constraints=constraints), org.op_sk)
    return sk, [org.admin, org.op, cert]


def _ops_command(sk, chain, action: str, selector: dict, doc: str, scope: dict,
                 params: dict | None = None) -> dict:
    now = int(time.time())
    body = {"kind": "command", "org": ORG, "doc_id": doc, "seq": 1, "issued_at": now - 5,
            "not_after": now + 300, "namespace": NS, "action": action, "swarm": "bot",
            "spec_seq": 1, "selector": selector, "scope": scope}
    if params is not None:
        body["params"] = params
    return {"doc": fo.sign(body, sk), "chain": chain}


def test_m13b_an_ops_agent_narrows_within_its_delegation(setup):
    org, _trust, signer, _clock = setup
    sk, chain = _delegate(org, {"lane": "answers"})
    scope = {"lane": "answers"}
    assert signer.take_command(_ops_command(sk, chain, "throttle", {"lane": "answers"}, "o1",
                                            scope, {"open_prs_per_agent": 0})) is None
    assert signer.effective.lanes["answers"].open_prs_per_agent == 0
    # beyond its lane: the whole swarm
    assert "outside" in signer.take_command(_ops_command(sk, chain, "stop", {}, "o2", scope))


def test_m13b_an_ops_agent_widens_nothing(setup):
    org, _trust, signer, _clock = setup
    sk, chain = _delegate(org, {"lane": "answers"})
    scope = {"lane": "answers"}
    for action in ("resume", "lift_breaker"):
        assert signer.take_command(_ops_command(sk, chain, action, {"lane": "answers"},
                                                f"w-{action}", scope)) is not None
    now = int(time.time())
    spec = fo.sign({"kind": "spec", "org": ORG, "doc_id": "spec/bot", "seq": 2,
                    "issued_at": now - 5, "not_after": now + DAY, "namespace": NS,
                    "scope": scope, **SPEC}, sk)
    assert signer.take_spec({"doc": spec, "chain": chain}) is not None


def test_m13b_an_expired_delegation_signs_nothing(setup):
    org, _trust, signer, _clock = setup
    now = int(time.time())
    sk, chain = _delegate(org, {"lane": "answers"}, not_after=now - 60)
    cmd = _ops_command(sk, chain, "pause", {"lane": "answers"}, "e1", {"lane": "answers"})
    assert signer.take_command(cmd) is not None
    assert "pause" not in signer.effective.lanes["answers"].held


def test_m13b_a_lane_bound_delegate_reaches_no_further(setup):
    org, _trust, signer, _clock = setup
    sk, chain = _delegate(org, {"lane": "answers"})
    halt = _ops_command(sk, chain, "halt_merge_train", {"lane": "answers"}, "h1",
                        {"lane": "answers"})
    assert "whole swarm" in signer.take_command(halt)
    sk2, chain2 = _delegate(org, {"swarm": "other"})
    other = _ops_command(sk2, chain2, "pause", {"lane": "answers"}, "h2", {"swarm": "other"})
    assert "another swarm" in signer.take_command(other)


def test_m13_a_spawn_asked_again_gets_the_same_signature(setup):
    _org, _trust, signer, _clock = setup
    first = signer.sign(_spawn("s0"))
    again = signer.sign(_spawn("s0"))
    assert again["signed"] == first["signed"]
    out = signer.sign(_spawn("s0", attempt=2, host="h2"))
    assert out["held"] == {"attempt": 1, "live": True}


# ── a fence is the plane's word: the agent may still run ─────────────────────

def _full(signer) -> None:
    """Both of the lane's agents, one on each host."""
    assert "signed" in signer.sign(_spawn("s0"))
    assert "signed" in signer.sign(_spawn("s1", host="h2"))


def test_a_fenced_agent_counts_until_its_lease_ends(setup):
    _org, _trust, signer, clock = setup
    _full(signer)
    clock.t += 300
    until = int(clock.t) + 800
    assert "signed" in signer.sign({"kind": "lease_order", "slot": "s0", "attempt": 1, "until": until})
    # a plane that fences and asks for others gets no third agent, whatever the slot's name
    for slot, host in (("s0", "h1"), ("s1", "h2")):
        signer.fenced(slot, 1)
    for order in (_spawn("s0", attempt=2, host="h2"), _spawn("s7"), _spawn("s8", host="h2")):
        out = signer.sign(order)
        assert "may run until their leases end" in out["wait"] and "refused" not in out
    clock.t += 700                               # s1's lease (900 s) is over, s0's was renewed
    signer.plane_seen()
    assert "signed" in signer.sign(_spawn("s7"))
    assert signer.sign(_spawn("s8", host="h2"))["until"] == until + 60
    clock.t = until + 61
    signer.plane_seen()
    assert "signed" in signer.sign(_spawn("s0", attempt=2, host="h2"))
    assert "beyond replicas" in signer.sign(_spawn("s8", host="h2"))["refused"]      # both run: no wait helps


def test_what_a_host_in_this_process_ended_is_not_waited_for(kept):
    _org, _trust, clock, make, _docs, _path = kept
    signer = make()
    _full(signer)
    signer.fenced("s0", 1)
    signer = make()                              # started again: h1 ended all it had left, h2 is elsewhere
    signer.ended("h1")
    assert "signed" in signer.sign(_spawn("s7"))
    assert "the slot's attempt 1 is live" in signer.sign(_spawn("s1", attempt=2, host="h2"))["refused"]
    signer.fenced("s1", 1)
    assert "wait" in signer.sign(_spawn("s8"))
    signer = make()                              # kept over a restart
    signer.fenced("s7", 1)
    assert "wait" in signer.sign(_spawn("s8"))
    signer.ended("h1")
    signer.ended("h2")                           # live or fenced: neither runs
    assert "signed" in signer.sign(_spawn("s8"))
    assert "signed" in signer.sign(_spawn("s1", attempt=2, host="h2"))


def test_the_same_slot_of_the_same_host_goes_on_at_once(setup):
    """Its host ends the attempt before when it starts the next."""
    _org, _trust, signer, _clock = setup
    _full(signer)
    for attempt in (1, 2, 3):
        signer.fenced("s0", attempt)
        assert "signed" in signer.sign(_spawn("s0", attempt=attempt + 1))


def test_a_slot_that_moved_leaves_its_agent_counted_over_a_restart(kept):
    org, trust, clock, make, docs, path = kept
    signer = make()
    signer.sign(_spawn("s0"))                    # one of two: there is room to move
    signer.fenced("s0", 1)
    clock.t += 100
    assert "signed" in signer.sign(_spawn("s0", attempt=2, host="h2"))
    assert "wait" in signer.sign(_spawn("s1"))
    signer = make()
    assert "wait" in signer.sign(_spawn("s1"))
    signer.fenced("s0", 2)                       # and back: the first one is ended there
    assert "signed" in signer.sign(_spawn("s0", attempt=3))
    assert "wait" in signer.sign(_spawn("s1"))   # the second may run at h2
    clock.t += 900 + 61
    signer.plane_seen()
    assert "signed" in signer.sign(_spawn("s1"))


def test_agents_kept_before_leases_were_count_a_whole_lease(kept):
    import json

    _org, _trust, clock, make, _docs, path = kept
    signer = make()
    _full(signer)
    signer.fenced("s0", 1)
    state = json.loads(path.read_text())
    assert "until" not in state["attempts"]["s0"]          # an axor-wrap from before reads it too
    del state["until"], state["ending"]
    path.write_text(json.dumps(state))
    signer = make()
    assert not signer.locked
    assert "wait" in signer.sign(_spawn("s0", attempt=2, host="h2"))
    clock.t += 961
    signer.plane_seen()
    assert "signed" in signer.sign(_spawn("s0", attempt=2, host="h2"))


def test_a_wait_is_logged_once_and_takes_nothing(setup):
    _org, _trust, signer, _clock = setup
    _full(signer)
    signer.fenced("s0", 1)
    said = len(signer.decisions)
    for _ in range(5):
        assert "wait" in signer.sign(_spawn("s0", attempt=2, host="h2"))
    assert len(signer.decisions) == said + 1
    assert signer.attempts["s0"].attempt == 1 and signer.attempts["s0"].host == "h1"
    assert "signed" in signer.sign(_spawn("s0", attempt=2))       # asked at its own host instead


# ── locked: what it kept does not stand ──────────────────────────────────────

LEASE = {"kind": "lease_order", "slot": "s0", "attempt": 1}


def _ceiling(org: OrgKit, replicas, seq: int, *, serial: str = "admin-1") -> dict:
    now = int(time.time())
    sk, chain = org.admin_sk, [org.admin]
    if serial != "admin-1":                # another admin of the org
        sk, pk = fo.new_key()
        chain = [org.cert(serial, "bob", pk, "org_admin", ("root", "root"), org.root_sk)]
    doc = fo.sign({"kind": "org_ceiling", "org": ORG, "doc_id": "org_ceiling", "seq": seq, "issued_at": now - 5,
                   "not_after": now + 30 * DAY, "namespace": "org",
                   "ceiling": {"max_replicas_per_lane": replicas}}, sk)
    return {"doc": doc, "chain": chain}


@pytest.fixture
def kept(setup, tmp_path):
    """A signer that keeps its state, made again at each call."""
    org, trust, _signer, clock = setup
    sk, chain = _service(org, "signer-2", "signer")

    def make(**more):
        return SwarmSigner(trust, "bot", NS, signer_sk=sk, signer_chain=chain, repo=REPO, hosts=HOSTS,
                           main_sha=lambda: MAIN, clock=clock, state_path=tmp_path / "signer.json", **more)

    env = _spec(org, SPEC, 1)
    docs = {"org": org.bundle(env), "spec": env}
    take_documents(make(), docs)
    return org, trust, clock, make, docs, tmp_path / "signer.json"


def test_a_ceiling_that_no_longer_holds_locks_and_no_spec_runs_without_one(kept):
    org, trust, clock, make, docs, _path = kept
    first = make()
    assert first.take_ceiling(_ceiling(org, 1, 5, serial="admin-2")) is None
    assert first.take_command(_command(org, "halt_merge_train", {}, "c1")) is None
    assert "signed" in first.sign(_spawn("s0"))
    org.revoke("admin-2")
    docs["org"] = org.bundle(docs["spec"])
    trust.ingest(docs["org"])
    again = make()
    for signer in (again, again, make()):                # the next pass, and another restart
        take_documents(signer, docs)                     # the plane carries no ceiling and no command
        assert "the org ceiling 5 does not hold" in signer.locked
        out = signer.sign(_spawn("s1"))
        assert "locked" in out["refused"] and out["held"] == {"attempt": 0, "live": False}
        assert signer.sign({**LEASE, "until": clock.t + 60})["held"] == {"attempt": 1, "live": True}
        assert signer.take_spec(docs["spec"]) and signer.effective is None
    # an older or the same one lifts nothing; a newer one that holds does, and all that was narrowed is back
    take_documents(again, {**docs, "ceiling": _ceiling(org, 9, 4)})
    assert again.locked
    take_documents(again, {**docs, "ceiling": _ceiling(org, 1, 6)})
    assert not again.locked and again.effective.merge_halted
    assert "beyond replicas (1)" in again.sign(_spawn("s1"))["refused"]
    assert "signed" in again.sign({**LEASE, "until": clock.t + 60})
    assert make().effective.merge_halted


def test_a_ceiling_of_the_admin_s_that_cannot_be_read_locks(kept):
    org, _trust, _clock, make, docs, _path = kept
    signer = make()
    assert signer.take_ceiling(_ceiling(org, 1, 1)) is None
    # signed by an operator it is no ceiling: nothing changes
    forged = _ceiling(org, "none", 2)
    forged = {"doc": fo.sign(forged["doc"]["body"], org.op_sk), "chain": [org.admin, org.op]}
    assert signer.take_ceiling(forged) and not signer.locked
    assert "signed" in signer.sign(_spawn("s0"))
    assert signer.take_ceiling(_ceiling(org, "none", 2))
    for one in (signer, make()):
        take_documents(one, docs)
        assert "org ceiling 2 does not hold" in one.locked and "refused" in one.sign(_spawn("s1"))


def test_the_org_s_word_that_comes_late_lets_it_stand_again(setup, tmp_path):
    org, trust, first, clock = setup
    first.state_path = tmp_path / "signer.json"
    assert first.take_ceiling(_ceiling(org, 1, 1)) is None
    assert first.take_command(_command(org, "halt_merge_train", {}, "c1")) is None
    root, trust.root = trust.root, lambda now=None: Refusal("not here yet")
    signer = SwarmSigner(trust, "bot", NS, signer_sk=first._sk, signer_chain=first._chain, repo=REPO, hosts=HOSTS,
                         main_sha=lambda: MAIN, clock=clock, state_path=first.state_path)
    assert signer.locked
    trust.root = root
    take_documents(signer, {})
    assert not signer.locked and signer.effective.merge_halted
    assert signer.effective.lanes["answers"].replicas == {"default": 1}


@pytest.mark.parametrize("text", ["", "{", "null", "{}", '{"seq": 3, "attempts": []}'])
def test_a_state_it_cannot_read_signs_nothing_and_forgets_no_agent(kept, text):
    _org, _trust, clock, make, docs, path = kept
    first = make()
    assert "signed" in first.sign(_spawn("s0")) and "signed" in first.sign(_spawn("s1", host="h2"))
    path.write_text(text)
    for signer in (make(), make()):
        for _pass in range(2):
            take_documents(signer, docs)
            for order in (_spawn("s0"), _spawn("s2"), {**LEASE, "until": clock.t + 60}):
                out = signer.sign(order)
                assert "state cannot be read" in out["refused"] and "held" not in out
        assert path.read_text() == text                  # left for a person to look at


def test_a_person_resets_it_and_it_waits_for_the_agents_it_forgot(kept):
    org, _trust, clock, make, docs, path = kept
    own = _ceiling(org, 1, 1)
    signer = make(own_ceiling=own)
    first = signer.sign(_spawn("s0"))["signed"]["doc"]["body"]
    path.write_text("{")
    signer = make(own_ceiling=own)                       # it runs while a person resets it
    aside = SwarmSigner.reset(path, clock.t)
    assert aside.read_text() == "{"
    take_documents(signer, docs)
    assert not signer.locked and signer.effective.lanes["answers"].replicas == {"default": 1}
    signer.plane_seen()
    assert "until their leases end" in signer.sign(_spawn("s0"))["refused"]
    signer = make(own_ceiling=own)                       # a restart does not shorten it
    assert "until their leases end" in signer.sign(_spawn("s0"))["refused"]
    clock.t += 901
    signer.plane_seen()
    again = signer.sign(_spawn("s0"))["signed"]["doc"]["body"]
    assert again["seq"] > first["seq"]
