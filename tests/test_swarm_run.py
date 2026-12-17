"""Plan U1 (minimal): the signer on the Keys laptop, and a host that runs an
agent only on an order the swarm's signer signed for it, for as long as its
lease lasts."""
from __future__ import annotations

import time

import pytest
from axor_core.federation import org as fo

from axor_wrap import keys
from axor_wrap.agents import swarm_run
from axor_wrap.agents.signed import OrgTrust
from axor_wrap.agents.swarm_signer import HostInfo

SPEC = {"lanes": {"answers": {"replicas": 2, "focus": "fix the flaky test"}},
        "template": {"id": "worker", "version": "7"}, "pools": ["laptops"]}


class Proc:
    def __init__(self, env: dict) -> None:
        self.env, self.code = env, None

    def poll(self):
        return self.code

    def terminate(self) -> None:
        self.code = -15
        self.terms = getattr(self, "terms", 0) + 1

    def kill(self) -> None:
        self.killed = True


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = keys.init("acme", "ada")
    signer = swarm_run.make_signer(owner, "bot", {"h1": HostInfo("laptops")}, repo="acme/bot",
                                   main_sha=lambda: "a" * 40)
    spec = keys.sign_spec(owner, "bot", SPEC, 1)
    docs = {"spec": {"doc": spec["doc"], "chain": spec["chain"]}, "org": spec["org"],
            "commands": []}
    swarm_run.run_signer(signer, lambda m, p, b: {**docs, "orders": []} if m == "GET" else {},
                         once=True)
    assert signer.effective is not None
    plane = {"orders": [], "reports": []}

    def call(method, path, body):
        if path.endswith("/documents"):
            return docs
        if method == "GET":
            return {"orders": plane["orders"]}
        plane["reports"].append(body)
        return {}

    clock = Clock()
    started: list[Proc] = []

    def start(env):
        started.append(Proc(env))
        return started[-1]

    host = swarm_run.SwarmHost(OrgTrust(owner["pinned"], tmp_path / "host-trust.json"), "bot",
                               "h1", "laptops", 2, call, start, clock=clock,
                               cursor_path=tmp_path / "cursor.json")
    return owner, signer, host, plane, started, clock


def _spawn(slot="answers/default/0", attempt=1):
    return {"kind": "spawn_order", "slot": slot, "lane": "answers", "variant": "default",
            "attempt": attempt, "host": "h1", "template": "worker@7"}


def test_a_signed_spawn_runs_an_agent_until_its_lease_lapses(world):
    _owner, signer, host, plane, started, clock = world
    env = signer.sign(_spawn())["signed"]
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": env}]
    host.step()
    assert [p.env["AXOR_SLOT"] for p in started] == ["answers/default/0"]
    assert started[0].env["AXOR_FOCUS"] == "fix the flaky test"
    assert plane["reports"][-1]["free"] == 1
    assert plane["reports"][-1]["slots"] == {"answers/default/0": {"attempt": 1}}
    host.step()                                     # the same order is not run twice
    assert len(started) == 1

    # a lease renews it; past it, the agent stops
    lease = signer.sign({"kind": "lease_order", "slot": "answers/default/0", "attempt": 1,
                         "until": int(clock.t) + 800})["signed"]
    plane["orders"] = [{"pub": 2, "kind": "lease_order", "signed": lease}]
    clock.t += 850
    host.step()
    assert started[0].code is None
    clock.t += 1000
    plane["orders"] = []
    host.step()
    assert started[0].code == -15 and plane["reports"][-1]["free"] == 2


def test_a_fence_stops_the_agent(world):
    _owner, signer, host, plane, started, _clock = world
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    plane["orders"] = [{"pub": 2, "kind": "fence",
                        "fence": {"kind": "fence", "slot": "answers/default/0", "attempt": 1}}]
    host.step()
    assert started[0].code == -15 and not host.agents


def test_an_order_not_signed_by_the_swarm_s_signer_runs_nothing(world):
    owner, signer, host, plane, started, _clock = world
    now = int(time.time())
    # the operator's own key is not the signer's: an order is the signer's word
    forged = fo.sign({**_spawn(), "org": "acme", "swarm": "bot", "doc_id": "x", "seq": 1,
                      "issued_at": now, "not_after": now + 600,
                      "namespace": keys.namespace(owner, "bot")}, owner["sk"]["operator"])
    other = signer.sign(_spawn("answers/default/1"))["signed"]
    other["doc"]["body"]["host"] = "h2"             # tampered: the signature no longer holds
    plane["orders"] = [
        {"pub": 1, "kind": "spawn_order",
         "signed": {"doc": forged, "chain": [owner["certs"]["admin"], owner["certs"]["operator"]]}},
        {"pub": 2, "kind": "spawn_order", "signed": other}]
    host.step()
    assert started == [] and host.cursor == 2


def test_the_signer_key_is_made_once_and_certified_by_keys(world):
    owner, *_ = world
    sk, chain = swarm_run.signer_identity(owner, "bot")
    assert swarm_run.signer_identity(owner, "bot") == (sk, chain)
    assert chain[-1]["body"]["service_kind"] == "signer"


def test_an_agent_that_exited_has_its_group_ended_and_one_ignoring_sigterm_is_killed(world):
    _owner, signer, host, plane, started, clock = world
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    started[0].code = 0                       # the leader exited; what it started may not have
    plane["orders"] = []
    host.step()
    assert started[0].terms == 1 and not host.agents
    clock.t += 11
    host.step()
    assert started[0].killed


def test_a_restarted_host_kills_the_agents_it_left_behind(world, tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(swarm_run, "_killpg", lambda pgid, sig: killed.append((pgid, sig)))
    monkeypatch.setattr(swarm_run, "_ours", lambda pgid: pgid == 4242)
    (tmp_path / "left.json").write_text('{"after": 7, "groups": [4242, 1]}')
    host = swarm_run.SwarmHost(None, "bot", "h1", "laptops", 1, None, None,
                               cursor_path=tmp_path / "left.json")
    assert host.cursor == 7 and killed == [(4242, 9)]
