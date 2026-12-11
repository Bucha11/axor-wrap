"""A mass swarm end to end: operator, plane relay, controller, signer, hosts
(control plane docs/swarm-fleet-v0.1.md §2a; core plan M2–M5, M13)."""
from __future__ import annotations

import sys
from pathlib import Path

from axor_core.federation.signing import Ed25519Signer, Ed25519Verifier, generate_ed25519_keypair
from axor_core.federation.swarm import ORDER_TAG, SPEC_TAG, SWARM_COMMAND_TAG, SwarmTrust, sign

from axor_wrap.swarm.launcher import ProcessLauncher
from axor_wrap.swarm.relay import Relay
from axor_wrap.swarm.services import ControllerService, HostService, SignerService


def _keys():
    priv, pub = generate_ed25519_keypair()
    return Ed25519Signer(priv), pub.hex()


OP, OP_PUB = _keys()
FED, FED_PUB = _keys()
GATE, GATE_PUB = _keys()
EVIL, EVIL_PUB = _keys()
TRUST = SwarmTrust(operators={OP_PUB: Ed25519Verifier(bytes.fromhex(OP_PUB))},
                   verifier_for=lambda k: Ed25519Verifier(bytes.fromhex(k)))


class Plane:
    """The control plane's swarm routes, in memory (routers/swarms_api)."""

    def __init__(self) -> None:
        self.boxes: dict[str, list[dict]] = {}
        self.reports: list[dict] = []
        self.up = True
        self.spec: dict | None = None

    def post(self, box: str, body: dict) -> None:
        q = self.boxes.setdefault(box, [])
        q.append({"seq": len(q) + 1, "body": body})

    def http(self, method: str, path: str, body: dict | None) -> dict:
        if not self.up:
            raise OSError("plane unreachable")
        tail = path.split("/v1/swarms/bot/", 1)[1]
        if tail.startswith("mail/"):
            box, _, query = tail[5:].partition("?after=")
            if method == "POST":
                self.post(box, body or {})
                return {}
            after = int(query or 0)
            q = self.boxes.get(box, [])
            return {"messages": [m for m in q if m["seq"] > after], "last": len(q)}
        if tail == "spec":
            if self.spec is None:
                raise OSError("404: no swarm")
            return self.spec
        if tail == "report":
            self.reports.append(body or {})
            return {}
        raise AssertionError(path)


class Launcher:
    def __init__(self) -> None:
        self.running: dict[str, dict] = {}
        self.paused: set[str] = set()
        self.stopped: list[str] = []

    def start(self, agent: str, labels: dict, template_version: str) -> None:
        self.running[agent] = labels

    def alive(self, agent: str) -> bool:
        return agent in self.running

    def stop(self, agent: str) -> None:
        if self.running.pop(agent, None) is not None:
            self.stopped.append(agent)

    def pause(self, agent: str) -> None:
        self.paused.add(agent)

    def resume(self, agent: str) -> None:
        self.paused.discard(agent)

    root: Path | None = None

    def workdir(self, agent: str) -> Path | None:
        return None if self.root is None else self.root / agent.replace("/", "_")


def _spec(version: int = 1, **over) -> dict:
    doc = {"swarm": "bot", "version": version, "template": {"name": "coder", "version": "v1"},
           "lanes": [{"name": "answers", "replicas": 3}, {"name": "safety", "replicas": 1}],
           "pools": [{"name": "a", "hosts": ["h1", "h2"], "slots_per_host": 4}],
           "gate_pool": ["gate1"], "usd_total": 10_000, "usd_per_hour": 1_000,
           "lease_ttl": 60, "offline_grace": 300, "gate_key": GATE_PUB,
           "open_prs_per_agent": 10}       # harness agents open many PRs; first-run tests lower it
    doc.update(over)
    return sign(OP, SPEC_TAG, doc, OP_PUB)


class Swarm:
    def __init__(self, **spec) -> None:
        self.plane = Plane()
        signed = _spec(**spec)
        self.plane.post("controller", {"kind": "spec", "signed": signed})
        self.plane.post("signer", {"kind": "spec", "signed": signed})
        self.launchers = {h: Launcher() for h in ("h1", "h2")}
        self.hosts = {h: HostService(Relay(self.plane.http, "bot"), h,
                                     Ed25519Verifier(bytes.fromhex(FED_PUB)), TRUST, lau)
                      for h, lau in self.launchers.items()}
        self.controller = ControllerService(Relay(self.plane.http, "bot"), TRUST, started=0,
                                            host_stale=30, grace=10)
        self.signer = SignerService(Relay(self.plane.http, "bot"), FED, FED_PUB, TRUST, signed,
                                    local_send=lambda h, m: self.hosts[h].local.append(m))
        self.dead: set[str] = set()

    def round(self, now: int, *, controller: bool = True) -> None:
        if controller and self.plane.up:
            self.controller.step(now)
        self.signer.step(now)
        for name, host in self.hosts.items():
            if name not in self.dead:
                host.step(now)

    def live(self) -> dict[str, list[str]]:
        return {h: s.live() for h, s in self.hosts.items()}


def test_the_controller_decides_the_signer_signs_and_hosts_start_agents() -> None:
    sw = Swarm()
    sw.round(0)
    live = sw.live()
    assert sorted(live["h1"] + live["h2"]) == [
        "answers/0#1", "answers/1#1", "answers/2#1", "safety/0#1"]
    # placement spread by free capacity, labels from the controller's spawn
    assert live["h1"] and live["h2"]
    labels = sw.launchers["h1"].running[live["h1"][0]]
    assert set(labels) == {"lane", "slot", "host", "template", "cohort", "agent", "provider", "model"}
    # leases keep them alive round after round
    for t in range(10, 200, 10):
        sw.round(t)
    assert sorted(sw.live()["h1"] + sw.live()["h2"]) == sorted(live["h1"] + live["h2"])
    lanes = sw.plane.reports[-1]["lanes"]
    assert lanes["answers"]["slots"] == 3 and lanes["safety"]["slots"] == 1


def test_a_dead_host_is_fenced_and_its_slots_respawn_on_the_other() -> None:
    sw = Swarm()
    sw.round(0)
    lost = sw.live()["h1"]
    sw.dead.add("h1")
    for t in range(10, 120, 10):
        sw.round(t)
    moved = sw.live()["h2"]
    for agent in lost:
        slot = agent.split("#")[0]
        assert f"{slot}#2" in moved
    assert len(moved) == 4


def test_an_order_not_signed_by_the_federation_key_starts_nothing() -> None:
    sw = Swarm()
    forged = sign(EVIL, ORDER_TAG, {"order": "spawn", "agent": "answers/9#1", "host": "h1",
                                    "issued": 0, "ttl": 60, "labels": {"lane": "answers"}},
                  FED_PUB)
    sw.plane.post("host.h1", {"kind": "signed", "signed": forged})
    sw.round(0, controller=False)
    assert sw.hosts["h1"].live() == [] and sw.hosts["h1"].refused


def test_a_controller_asking_beyond_the_spec_is_refused_and_reported() -> None:
    sw = Swarm()
    sw.round(0)
    # a breached controller: more agents, a gate host, a host outside the pools
    sw.plane.post("signer", {"kind": "orders", "orders": [
        {"order": "spawn", "agent": "safety/1#1", "lane": "safety", "host": "h1",
         "template_version": "v1"},
        {"order": "spawn", "agent": "answers/7#1", "lane": "answers", "host": "gate1",
         "template_version": "v1"},
        {"order": "spawn", "agent": "answers/8#1", "lane": "answers", "host": "evil",
         "template_version": "v1"}]})
    sw.round(5)
    sw.round(6)                     # the refusals reach the controller, then the plane
    assert len(sw.live()["h1"] + sw.live()["h2"]) == 4
    reasons = [e["reason"] for r in sw.plane.reports for e in r.get("inbox", [])
               if e["kind"] == "signer_refused"]
    assert len(reasons) == 3 and any("gate host" in r for r in reasons)


def test_a_signed_pause_reaches_only_the_agents_its_selector_matches() -> None:
    sw = Swarm()
    sw.round(0)
    sw.plane.post("commands", {"kind": "command", "signed": sign(
        OP, SWARM_COMMAND_TAG, {"command": "pause", "selector": {"lane": "safety"}}, OP_PUB)})
    sw.plane.post("commands", {"kind": "command", "signed": sign(
        EVIL, SWARM_COMMAND_TAG, {"command": "stop", "selector": {"lane": "answers"}}, EVIL_PUB)})
    sw.round(5)
    paused = sw.launchers["h1"].paused | sw.launchers["h2"].paused
    assert paused == {"safety/0#1"}
    assert len(sw.live()["h1"] + sw.live()["h2"]) == 4


def test_with_the_plane_gone_leases_last_until_offline_grace_then_agents_stop() -> None:
    sw = Swarm()
    sw.round(0)
    running = sorted(sw.live()["h1"] + sw.live()["h2"])
    sw.plane.up = False
    for t in range(10, 300, 10):
        sw.round(t)
        assert sorted(sw.live()["h1"] + sw.live()["h2"]) == running   # fail-continue
    for t in range(300, 420, 10):
        sw.round(t)
    assert sw.live() == {"h1": [], "h2": []}                           # no lease, no effects
    assert not sw.signer.signer.sign_order(
        {"order": "spawn", "agent": "answers/5#1", "lane": "answers", "host": "h1",
         "template_version": "v1", "issued": 420, "ttl": 60}, now=420)


def test_a_scale_down_command_stops_the_top_slot_on_its_host() -> None:
    sw = Swarm()
    sw.round(0)
    sw.plane.post("commands", {"kind": "command", "signed": sign(
        OP, SWARM_COMMAND_TAG, {"command": "scale_down", "selector": {"lane": "answers"},
                                "replicas": 2}, OP_PUB)})
    sw.round(5)
    sw.round(6)
    stopped = sw.launchers["h1"].stopped + sw.launchers["h2"].stopped
    assert stopped == ["answers/2#1"]


def test_the_process_launcher_runs_pauses_and_stops_a_real_process(tmp_path: Path) -> None:
    lau = ProcessLauncher([sys.executable, "-c",
                           "import os,time; open('labels','w').write(os.environ['AXOR_SWARM_LABELS']);"
                           " time.sleep(60)"], tmp_path)
    lau.start("answers/0#1", {"lane": "answers"}, "v1")
    assert lau.alive("answers/0#1")
    lau.pause("answers/0#1")
    lau.stop("answers/0#1")
    assert not lau.alive("answers/0#1")


def test_the_cli_makes_keys_and_signs_a_spec_the_trust_accepts(tmp_path: Path, capsys) -> None:
    import json

    from axor_wrap.cli import main

    key = tmp_path / "op.key"
    assert main(["swarm", "keygen", "--out", str(key)]) == 0
    pub = capsys.readouterr().out.strip()
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    spec = tmp_path / "swarm.json"
    spec.write_text(json.dumps(_spec()["doc"]))
    assert main(["swarm", "sign", str(spec), "--key", str(key)]) == 0
    signed = json.loads(capsys.readouterr().out)
    trust = SwarmTrust(operators={pub: Ed25519Verifier(bytes.fromhex(pub))},
                       verifier_for=lambda k: Ed25519Verifier(bytes.fromhex(k)))
    assert trust.spec(signed).swarm == "bot"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**_spec()["doc"], "template": {"name": "c", "version": "1",
                                                              "allow_spawn": True}}))
    assert main(["swarm", "sign", str(bad), "--key", str(key)]) == 2


def test_hosts_sign_what_their_agents_announce_and_reviewers_get_asked(tmp_path: Path) -> None:
    import json

    from axor_core.federation.swarm import host_doc
    from axor_core.kernel.swarm import parse_spec

    host_keys = {h: _keys() for h in ("h1", "h2")}
    sw = Swarm(host_keys={h: pub for h, (_, pub) in host_keys.items()}, reviews_required=1)
    spec = parse_spec(_spec(host_keys={h: pub for h, (_, pub) in host_keys.items()})["doc"])
    for h, host in sw.hosts.items():
        host.key, host.pubkey = host_keys[h]
        host.gates = ("gate1",)
        sw.launchers[h].root = tmp_path / h
    sw.round(0)
    author = sw.live()["h1"][0]
    out = sw.launchers["h1"].workdir(author) / "outbox"
    out.mkdir(parents=True)
    # the agent writes what it wants announced, and tries to say who it is
    (out / "pr-1.json").write_text(json.dumps({"pr": "p1", "branch": "agent/p1",
                                               "head_sha": "a" * 40, "agent": "safety/0#1"}))
    (out / "pr-2.json").write_text("not json")
    sw.round(1)
    [msg] = [m["body"] for m in sw.plane.boxes["gate.gate1"]]
    doc = host_doc(TRUST, msg["signed"], spec)
    assert doc["agent"] == author and doc["labels"] == sw.launchers["h1"].running[author]
    assert not list(out.glob("*.json"))               # each file is read once
    # the gate asks for a reviewer; the controller picks one that is not the author
    sw.plane.post("controller", {"kind": "review_needed", "pr": "p1", "branch": "agent/p1",
                                 "head_sha": "a" * 40, "needed": 1,
                                 "author": {"agent": author, **doc["labels"]}})
    sw.round(2)
    sw.round(3)
    asked = [p for h in ("h1", "h2") for p in (tmp_path / h).glob("*/inbox/review-p1.json")]
    assert len(asked) == 1 and author.replace("/", "_") not in str(asked[0])
    assert json.loads(asked[0].read_text())["head_sha"] == "a" * 40


def test_probes_reach_the_agent_and_a_stale_answer_recycles_its_slot(tmp_path: Path) -> None:
    import json

    from axor_core.federation.swarm import GATE_TAG, host_doc
    from axor_core.kernel.swarm import parse_spec

    host_keys = {h: _keys() for h in ("h1", "h2")}
    pins = {h: pub for h, (_, pub) in host_keys.items()}
    sw = Swarm(host_keys=pins)
    spec = parse_spec(_spec(host_keys=pins)["doc"])
    for h, host in sw.hosts.items():
        host.key, host.pubkey = host_keys[h]
        host.gates, host.gate_key = ("gate1",), GATE_PUB
        sw.launchers[h].root = tmp_path / h
    sw.round(0)
    agent = sw.live()["h1"][0]
    slot = agent.split("#")[0]
    # a merge by this agent: the controller asks the gate to probe it
    sw.plane.post("controller", {"kind": "gate_event", "event": {
        "kind": "merged", "gate": "gate1", "pr": "p1", "lane": agent.split("/")[0],
        "agent": agent, "reviewers": []}})
    sw.round(1)
    [ask] = [m["body"] for m in sw.plane.boxes["gate.gate1"] if m["body"]["kind"] == "probe_targets"]
    assert [t["agent"] for t in ask["targets"]] == [agent] and ask["targets"][0]["host"] == "h1"
    # the gate's probe (and a forged one) reach the host
    doc = {"type": "probe", "probe": "abc123", "agent": agent, "main_sha": "f" * 40,
           "questions": [{"id": "q1", "kind": "defines", "q": "Which module defines `f`?"}]}
    sw.plane.post("host.h1", {"kind": "probe", "signed": sign(EVIL, GATE_TAG, {**doc, "probe": "evil"},
                                                               EVIL_PUB)})
    sw.plane.post("host.h1", {"kind": "probe", "signed": sign(GATE, GATE_TAG, doc, GATE_PUB)})
    sw.round(2)
    work = sw.launchers["h1"].workdir(agent)
    assert [p.name for p in (work / "inbox").iterdir()] == ["probe-abc123.json"]
    (work / "outbox").mkdir(exist_ok=True)
    (work / "outbox" / "probe-abc123.json").write_text(json.dumps(
        {"probe": "abc123", "answers": {"q1": "bot.old"}}))
    sw.round(3)
    [answer] = [m["body"] for m in sw.plane.boxes["gate.gate1"] if m["body"]["kind"] == "probe_answer"]
    got = host_doc(TRUST, answer["signed"], spec)
    assert got["agent"] == agent and got["answers"] == {"q1": "bot.old"}
    # the gate graded it stale: the slot gets a fresh agent
    sw.plane.post("controller", {"kind": "gate_event", "event": {
        "kind": "probe_result", "agent": agent, "slot": slot, "lane": agent.split("/")[0],
        "template": "v1", "asked": 1, "wrong": 1, "stale": True}})
    for t in range(4, 8):
        sw.round(t)
    live = sw.live()["h1"] + sw.live()["h2"]
    assert agent not in live and f"{slot}#2" in live
    lane = sw.plane.reports[-1]["lanes"][agent.split("/")[0]]
    assert lane["probes"] == {"asked": 1, "unanswered": 0, "questions": 1}
