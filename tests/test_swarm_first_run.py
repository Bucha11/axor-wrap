"""The first swarm run with scripted fake agents: no model, no network beyond
local bare git repos. A fake agent is what the harnesses already provide —
``World.pr``/``World.announce`` for what an agent pushes and its host signs
(tests/test_swarm_gate.py), outbox files written into the fake ``Launcher``'s
work dir, and heartbeats its host sends (tests/test_swarm_services.py).

Known gaps were ``xfail(strict=True, reason="GAP: …")`` markers; all of them
are fixed now, and a new gap gets one the same way.
"""
# ruff: noqa: F811  (the `world` fixture is imported and taken as a parameter)
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from axor_core.federation.swarm import GATE_TAG, SWARM_COMMAND_TAG, host_doc, sign
from axor_core.kernel.swarm import parse_spec

from tests.test_swarm_gate import FILES, _git, make_world, world  # noqa: F401  (fixtures)
from tests.test_swarm_services import EVIL, EVIL_PUB, GATE_PUB, OP, OP_PUB, TRUST, Swarm, _keys, _spec

WEAKENED = "gate: tests weakened (removed, skipped or loosened)"


# ── shared helpers (each used by two or more scenarios) ───────────────────────

def _command(plane, doc: dict, key=OP, pub=OP_PUB) -> None:
    plane.post("commands", {"kind": "command", "signed": sign(key, SWARM_COMMAND_TAG, doc, pub)})


def _gate_events(world, kind: str) -> list[dict]:
    return [m["body"]["event"] for m in world.plane.boxes.get("controller", [])
            if m["body"].get("kind") == "gate_event" and m["body"]["event"].get("kind") == kind]


def _refusals(world) -> dict[str, str]:
    return {e["pr"]: e["refusal"] for e in _gate_events(world, "gate_result")
            if e["verdict"] == "fail"}


def _origin_main(world) -> str:
    return subprocess.run(["git", "--git-dir", str(world.origin), "rev-parse", "main"],
                          check=True, capture_output=True, text=True).stdout.strip()


def _on_main(world, sha: str) -> bool:
    shas = subprocess.run(["git", "--git-dir", str(world.origin), "rev-list", "main"],
                          check=True, capture_output=True, text=True).stdout.split()
    return sha in shas


def _signer_refusals(inbox: list[dict]) -> list[str]:
    return [e["reason"] for e in inbox if e.get("kind") == "signer_refused"]


def _slot_events(sw: Swarm, kind: str) -> list[dict]:
    return [e["payload"] for e in sw.controller.ctl.events if e["kind"] == kind]


def _sw_inbox(sw: Swarm) -> list[dict]:
    return [e for r in sw.plane.reports for e in r.get("inbox", [])]


def _keyed_swarm(tmp_path: Path, **spec) -> tuple[Swarm, object]:
    """A Swarm whose hosts hold pinned keys and real work dirs, so a fake
    agent's outbox files are read and announced to gate1."""
    keys = {h: _keys() for h in ("h1", "h2")}
    pins = {h: pub for h, (_, pub) in keys.items()}
    sw = Swarm(host_keys=pins, **spec)
    for h, host in sw.hosts.items():
        host.key, host.pubkey = keys[h]
        host.gates, host.gate_key = ("gate1",), GATE_PUB
        sw.launchers[h].root = tmp_path / h
    return sw, parse_spec(_spec(host_keys=pins, **spec)["doc"])


def _write_pr(sw: Swarm, host: str, owner: str, name: str, **extra) -> None:
    box = sw.launchers[host].workdir(owner) / "outbox"
    box.mkdir(parents=True, exist_ok=True)
    (box / f"pr-{name}.json").write_text(json.dumps(
        {"pr": name, "branch": f"agent/{name}", "head_sha": "a" * 40, **extra}))


def _announced(sw: Swarm, spec) -> list[dict]:
    return [host_doc(TRUST, m["body"]["signed"], spec) for m in sw.plane.boxes.get("gate.gate1", [])
            if m["body"].get("kind") == "pr"]


def _host_of(sw: Swarm, agent: str) -> str:
    return next(h for h, agents in sw.live().items() if agent in agents)


# ── gate and merge (World) ────────────────────────────────────────────────────

def test_agent_pr_that_beats_main_is_gated_signed_and_merged_at_its_rebased_sha(world) -> None:
    world.pr("p0", {"a.flag": "on"})
    world.pr("p1", {"d.flag": "on"})        # branched before p0 merged: it is rebased
    world.run()
    results = _gate_events(world, "gate_result")
    assert [(e["pr"], e["verdict"]) for e in results] == [("p0", "pass"), ("p1", "pass")]
    orders = [m for m in world.plane.boxes["gate.gate1"] if m["body"].get("kind") == "signed"]
    assert len(orders) == 2                  # the signer signed a merge order for each
    merged = _gate_events(world, "merged")
    assert [e["pr"] for e in merged] == ["p0", "p1"]
    signed_results = [TRUST.gate_result(m["body"]["signed"], parse_spec(world.signed_spec["doc"]))
                      for m in world.plane.boxes["signer"] if m["body"].get("kind") == "gate_result"]
    assert merged[-1]["sha"] == signed_results[-1]["head_sha_after_rebase"] == _origin_main(world)
    assert "a.flag" in world.main() and "d.flag" in world.main()


def test_post_merge_failure_halts_the_queue_until_an_operator_lifts_it(world) -> None:
    world.pr("c", {"c.flag": "on"})          # passes the gate, post.py fails on main
    world.pr("a", {"a.flag": "on"})
    world.run()
    [proposal] = _gate_events(world, "revert_proposal")
    assert proposal["pr"] == "c"
    assert "c.flag" in world.main()          # no automatic revert
    assert "a.flag" not in world.main()      # halted: the valid PR waits
    assert [e["pr"] for e in _gate_events(world, "merged")] == ["c"]
    _command(world.plane, {"command": "lift_breaker", "lane": "", "breaker": "merge_queue"})
    world.run()
    assert "a.flag" in world.main()


def test_agent_pr_mixing_deck_and_code_is_refused(world) -> None:
    item = '[{"q": "hi", "author": "answers/0#1", "lane": "answers"}]'
    world.pr("mixed", {"deck/q1.json": item, "a.flag": "on"})
    world.run()
    assert _refusals(world) == {"mixed": "gate: a PR edits the deck and the code together — "
                                         "deck changes are deck-only PRs"}
    assert "deck/q1.json" not in world.main()


def test_agent_pr_deleting_a_test_is_refused_as_weakened(world) -> None:
    world.pr("drop", {"a.flag": "on", "tests/test_bot.py": "def test_one():\n    pass\n"})
    world.run()
    assert _refusals(world) == {"drop": WEAKENED}
    assert "a.flag" not in world.main()


def test_agent_pr_adding_a_skip_is_refused_as_weakened(world) -> None:
    world.pr("skip", {"a.flag": "on", "tests/test_bot.py": FILES["tests/test_bot.py"].replace(
        "def test_two", "import pytest\n\n\n@pytest.mark.skip\ndef test_two")})
    world.run()
    assert _refusals(world) == {"skip": WEAKENED}
    assert "a.flag" not in world.main()


def test_agent_pr_reducing_assertions_is_refused_as_weakened(world) -> None:
    strong = "def test_one():\n    assert 1 == 1\n    assert 2 == 2\n\n\ndef test_two():\n    pass\n"
    world.pr("strong", {"a.flag": "on", "tests/test_bot.py": strong})
    world.run()
    assert "a.flag" in world.main()
    world.pr("loose", {"d.flag": "on", "tests/test_bot.py": strong.replace(
        "    assert 1 == 1\n    assert 2 == 2\n", "    pass\n")})
    world.run()
    assert _refusals(world) == {"loose": WEAKENED}
    assert "d.flag" not in world.main()


def test_main_moving_before_the_merge_order_regates_and_merges_the_pr_never_the_stale_sha(
        world) -> None:
    world.pr("p1", {"a.flag": "on"})
    world.run(1)                             # gated; the signer signed the merge order
    [first] = _gate_events(world, "gate_result")
    stale = [TRUST.gate_result(m["body"]["signed"], parse_spec(world.signed_spec["doc"]))
             for m in world.plane.boxes["signer"]
             if m["body"].get("kind") == "gate_result"][0]["head_sha_after_rebase"]
    # main moves before the gate acts on the order
    _git(world.agent, "fetch", "-q", "origin")
    _git(world.agent, "checkout", "-q", "-B", "side", "origin/main")
    (world.agent / "notes.txt").write_text("moved")
    _git(world.agent, "add", "-A")
    _git(world.agent, "commit", "-qm", "side")
    _git(world.agent, "push", "-q", "origin", "HEAD:main")
    moved = _git(world.agent, "rev-parse", "HEAD")
    world.run(3)
    # gate.log is the gate's own refusal record; merge() reports nowhere else
    assert {"refused": "merge: main moved — the PR is gated again"} in world.gate.log
    again = [e for e in _gate_events(world, "gate_result") if e["pr"] == "p1"][1:]
    assert again and again[0]["base_sha"] == moved != first["base_sha"]
    assert not _on_main(world, stale)
    world.run()
    [merged] = _gate_events(world, "merged")   # the signer learned the moved main
    assert merged["pr"] == "p1" and _on_main(world, moved) and "a.flag" in world.main()
    assert not _on_main(world, stale)


def test_signer_refuses_a_gate_result_not_signed_by_the_pinned_gate_key(world) -> None:
    world.run(1)
    before = _origin_main(world)
    host, host_pub = _keys()
    for key, pub in ((EVIL, EVIL_PUB), (host, host_pub)):
        forged = sign(key, GATE_TAG, {"type": "result", "gate": "gate1", "pr": "x",
                                      "verdict": "pass", "base_sha": before,
                                      "head_sha_after_rebase": "1" * 40}, pub)
        world.plane.post("signer", {"kind": "gate_result", "signed": forged})
    world.run(3)
    assert _signer_refusals(world.inbox()) == [
        "signer: the gate result is not signed by the spec's gate runner key"] * 2
    assert _origin_main(world) == before


def test_quarantined_slot_pr_is_refused_and_other_slots_merge(world) -> None:
    _command(world.plane, {"command": "quarantine", "selector": {"slot": "answers/0"}})
    world.run(1)
    world.pr("q", {"a.flag": "on"}, slot="answers/0")
    world.pr("ok", {"d.flag": "on"}, slot="answers/1")
    world.run()
    assert _refusals(world) == {"q": "gate: the author is quarantined — no new PRs"}
    assert "a.flag" not in world.main() and "d.flag" in world.main()


def test_halt_arriving_after_a_gate_result_makes_the_signer_refuse_the_merge(world) -> None:
    world.run(1)
    before = _origin_main(world)
    world.pr("p1", {"a.flag": "on"})
    world.gate.step()                        # the gate result is on its way to the signer
    _command(world.plane, {"command": "halt_merge_queue"})
    world.signer.step(10)
    world.gate.step()
    world.controller.step(10)
    assert "signer: the merge queue is halted" in _signer_refusals(world.inbox())
    assert _origin_main(world) == before


# ── spawn, leases, commands (Swarm) ───────────────────────────────────────────

def test_signer_refuses_spawns_outside_the_spec_and_the_launcher_never_runs_them() -> None:
    sw = Swarm()
    sw.round(0)
    rogue = [
        {"order": "spawn", "agent": "safety/1#1", "lane": "safety", "host": "h1",
         "template_version": "v1"},                                  # beyond replicas
        {"order": "spawn", "agent": "answers/7#1", "lane": "answers", "host": "evil",
         "template_version": "v1"},                                  # outside the pools
        {"order": "spawn", "agent": "answers/8#1", "lane": "answers", "host": "gate1",
         "template_version": "v1"},                                  # a gate host
        {"order": "spawn", "agent": "answers/9#1", "lane": "answers", "host": "h2",
         "template_version": "v9"}]                                  # unknown template
    sw.plane.post("signer", {"kind": "orders", "orders": rogue})
    sw.round(5)
    sw.round(6)
    reasons = _signer_refusals(_sw_inbox(sw))
    assert len(reasons) == 4
    assert any("already runs 1 of 1" in r for r in reasons)
    assert any("none of the spec's pools" in r for r in reasons)
    assert any("gate host" in r for r in reasons)
    assert any("template version 'v9'" in r for r in reasons)
    started = set(sw.launchers["h1"].running) | set(sw.launchers["h2"].running)
    assert not started & {o["agent"] for o in rogue}


def test_command_raising_replicas_is_refused_and_a_signed_spec_version_widens() -> None:
    sw = Swarm()
    sw.round(0)
    _command(sw.plane, {"command": "scale_down", "selector": {"lane": "answers"}, "replicas": 5})
    sw.round(5)
    sw.round(6)
    refused = [e["reason"] for e in _sw_inbox(sw) if e["kind"] == "command_refused"]
    assert len(refused) == 1 and refused[0].startswith("rejected_widening")
    assert not [e for e in _slot_events(sw, "slot_spawn") if e["slot"] == 3]
    v2 = _spec(version=2, lanes=[{"name": "answers", "replicas": 4},
                                 {"name": "safety", "replicas": 1}])
    sw.plane.post("controller", {"kind": "spec", "signed": v2})
    sw.plane.post("signer", {"kind": "spec", "signed": v2})
    sw.round(10)
    sw.round(11)
    assert [e["slot"] for e in _slot_events(sw, "slot_spawn")
            if e["lane"] == "answers" and e["slot"] == 3] == [3]
    assert "answers/3#1" in sw.live()["h1"] + sw.live()["h2"]


def test_agent_whose_process_dies_is_fenced_and_its_slot_respawns_as_attempt_2() -> None:
    sw = Swarm()
    sw.round(0)
    victim = "answers/0#1"
    host = _host_of(sw, victim)
    del sw.launchers[host].running[victim]   # the fake agent's process is gone: alive() is False
    for t in range(10, 200, 10):
        sw.round(t)
    live = sw.live()["h1"] + sw.live()["h2"]
    assert "answers/0#2" in live
    assert not any(r for r in _signer_refusals(_sw_inbox(sw)) if "already runs" in r)


def test_silent_host_slots_are_fenced_and_respawned_on_the_other_host() -> None:
    sw = Swarm()
    sw.round(0)
    lost = list(sw.live()["h1"])
    sw.dead.add("h1")
    events_before = len(sw.controller.ctl.events)
    for t in range(10, 120, 10):
        sw.round(t)
    later = sw.controller.ctl.events[events_before:]
    fenced = {(e["payload"]["lane"], e["payload"]["slot"]) for e in later
              if e["kind"] == "slot_fence"}
    spawned = [e["payload"] for e in later if e["kind"] == "slot_spawn"]
    for agent in lost:
        lane, rest = agent.split("/")
        index = int(rest.split("#")[0])
        assert (lane, index) in fenced
        assert f"{lane}/{index}#2" in sw.live()["h2"]
    assert spawned and all(e["host"] == "h2" for e in spawned)


def test_plane_outage_keeps_leases_until_offline_grace_and_signs_no_spawn_or_merge() -> None:
    sw = Swarm()
    sw.round(0)
    running = sorted(sw.live()["h1"] + sw.live()["h2"])
    sw.plane.up = False
    for t in range(10, 300, 10):
        sw.round(t)
        assert sorted(sw.live()["h1"] + sw.live()["h2"]) == running
        assert set(sw.launchers["h1"].running) | set(sw.launchers["h2"].running) <= set(running)
    for t in range(300, 420, 10):
        sw.round(t)
    assert sw.live() == {"h1": [], "h2": []}
    signer = sw.signer.signer
    assert signer.sign_order({"order": "spawn", "agent": "answers/5#1", "lane": "answers",
                              "host": "h1", "template_version": "v1", "issued": 420, "ttl": 60},
                             now=420) is None
    assert "unreachable" in signer.refused[-1]["reason"]
    assert signer.sign_order({"order": "merge", "pr": "x", "base_sha": "", "gate": "gate1",
                              "issued": 420}, now=420) is None
    assert signer.refused[-1]["reason"] == "signer: the plane is unreachable — no merges until it is back"


def test_pause_by_lane_matches_spawn_labels_not_what_an_agent_says_about_itself(
        tmp_path: Path) -> None:
    sw, spec = _keyed_swarm(tmp_path)
    sw.round(0)
    liar = "safety/0#1"
    host = _host_of(sw, liar)
    # the safety agent writes that it belongs to lane answers
    _write_pr(sw, host, liar, "p1", labels={"lane": "answers"}, agent="answers/0#1")
    _command(sw.plane, {"command": "pause", "selector": {"lane": "answers"}})
    sw.round(5)
    paused = sw.launchers["h1"].paused | sw.launchers["h2"].paused
    assert paused == {"answers/0#1", "answers/1#1", "answers/2#1"}
    [pr] = _announced(sw, spec)
    assert pr["agent"] == liar and pr["labels"]["lane"] == "safety"


def test_agent_opening_more_prs_than_open_prs_per_agent_gets_the_extra_one_refused(
        make_world) -> None:
    world = make_world(open_prs_per_agent=2)
    world.pr("p1", {"a.flag": "on"})
    world.pr("p2", {"d.flag": "on"})
    world.pr("p3", {"e.flag": "on"})                 # the same agent, a third open PR
    world.pr("other", {"f.flag": "on"}, slot="answers/1")
    world.run()
    assert _refusals(world) == {
        "p3": "gate: the author already holds 2 open PRs (open_prs_per_agent 2)"}
    assert [e["pr"] for e in _gate_events(world, "merged")] == ["p1", "p2", "other"]
    assert "e.flag" not in world.main()
    # back-pressure on the agent, not news for the operator
    assert not [e for e in world.inbox() if e.get("pr") == "p3"]
    world.pr("p4", {"e.flag": "on"})                 # its PRs merged: it may open more
    world.run()
    assert "e.flag" in world.main()


def _transcript(path: Path, model: str, usage: dict, msg_id: str = "m1") -> None:
    """One assistant message in a Claude Code transcript, as it writes them."""
    with path.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {
            "id": msg_id, "model": model, "role": "assistant", "usage": usage,
            "content": [{"type": "text", "text": "ok"}]}}) + "\n")


def test_spend_read_from_transcripts_over_usd_per_hour_stops_spawns_and_pauses_agents(
        tmp_path: Path) -> None:
    # the source: each agent's own transcript (its hook names it), priced from
    # the plane's catalog — on a subscription, at the API's list price
    from axor_wrap.swarm.spend import Prices, SpendBook, note_transcript

    book = SpendBook(Prices({("anthropic", "claude-opus-5-5"): (4.0, 20.0, 5.0, 0.2)}))
    sw = Swarm(usd_per_hour=500)
    for host in sw.hosts.values():
        host.spend, host.tokens = book.cents, book.tokens
    sw.round(0)
    work = tmp_path / "answers_0-1"
    work.mkdir()
    book.track("answers/0#1", work, "claude-code", "anthropic")
    transcript = tmp_path / "session.jsonl"
    # 1M in + 100k out on Opus 5.5: 600 cents
    _transcript(transcript, "claude-opus-5-5", {"input_tokens": 1_000_000,
                                                "output_tokens": 100_000})
    env = {"AXOR_SWARM_TRANSCRIPTS": str(work / "transcripts.txt")}
    note_transcript(str(transcript), env)
    note_transcript(str(transcript), env)                  # named once
    assert (work / "transcripts.txt").read_text().splitlines() == [str(transcript)]
    sw.round(5)
    _command(sw.plane, {"command": "recycle", "selector": {"slot": "safety/0"}})
    for t in (6, 7, 8):
        sw.round(t)
    assert [e["slot"] for e in _slot_events(sw, "slot_recycle")] == [0]
    assert not [e for e in _slot_events(sw, "slot_spawn") if e["attempt"] == 2]
    [budget] = [e for e in _sw_inbox(sw) if e["kind"] == "budget"]
    assert budget["spent_last_hour"] == 600 and budget["usd_per_hour"] == 500
    assert "paused" in budget["action"]
    assert sw.plane.reports[-1]["spend"]["budget_out"] is True
    assert sw.plane.reports[-1]["lanes"]["answers"]["tokens"] == 1_100_000
    # agents already running spend no more: every host pauses its own
    running = {a for host in sw.hosts.values() for a in host.launcher.running}
    paused = {a for host in sw.hosts.values() for a in host.launcher.paused}
    assert running and running <= paused
    for t in range(3700, 3720, 5):       # an hour on, the rate is under again
        sw.round(t)
    assert [e for e in _slot_events(sw, "slot_spawn") if e["attempt"] == 2]
    sw.round(3800)                       # the holds were not renewed: they lapsed
    assert not {a for host in sw.hosts.values() for a in host.launcher.paused}


def test_resume_lifting_quarantine_of_a_paused_agent_lets_it_open_prs_again(
        tmp_path: Path) -> None:
    sw, spec = _keyed_swarm(tmp_path)
    sw.round(0)
    agent = "answers/0#1"
    host = _host_of(sw, agent)
    for t, doc in enumerate(({"command": "quarantine", "selector": {"slot": "answers/0"}},
                             {"command": "pause", "selector": {"slot": "answers/0"}},
                             {"command": "resume", "selector": {"slot": "answers/0"},
                              "lift": "quarantine"}), start=1):
        _command(sw.plane, doc)
        sw.round(t)
    _write_pr(sw, host, agent, "after")
    sw.round(10)
    assert [d["pr"] for d in _announced(sw, spec)] == ["after"]
    assert agent in sw.launchers[host].paused        # lifting a quarantine is not a resume


def test_stop_with_an_agent_that_never_answers_reports_it_as_unconfirmed() -> None:
    sw = Swarm()
    sw.round(0)
    silent = list(sw.live()["h2"])
    sw.dead.add("h2")                       # its host never sees the stop
    _command(sw.plane, {"command": "stop", "selector": {"lane": "answers"}})
    for t in (5, 6, 7):
        sw.round(t)
    stop = (sw.plane.reports[-1].get("commands") or {}).get("stop") or {}
    assert sorted(stop.get("unknown", [])) == sorted(a for a in silent if a.startswith("answers"))
    assert sorted(stop.get("confirmed", [])) == sorted(
        a for a in sw.launchers["h1"].stopped if a.startswith("answers"))
    assert stop["confirmed"]                          # h1 had answers agents to stop


def test_agent_alive_but_writing_nothing_is_stopped_as_idle_and_its_slot_respawns(
        tmp_path: Path) -> None:
    sw = Swarm()
    for h, host in sw.hosts.items():
        sw.launchers[h].root = tmp_path / h
        host.idle_limit = 60
    sw.round(0)
    hung, paused = "answers/0#1", "safety/0#1"
    _command(sw.plane, {"command": "pause", "selector": {"slot": "safety/0"}})
    for t in range(5, 200, 10):
        for h, agents in sw.live().items():
            for agent in agents:
                if agent not in (hung, paused):      # the working agents write as they go
                    work = sw.launchers[h].workdir(agent)
                    work.mkdir(parents=True, exist_ok=True)
                    (work / "sessions.jsonl").open("a").write(f"{t}\n")
        sw.round(t)
    stopped = sw.launchers["h1"].stopped + sw.launchers["h2"].stopped
    assert hung in stopped                           # its process was alive all along
    assert paused not in stopped
    assert [e for e in _slot_events(sw, "slot_spawn") if e["lane"] == "answers"
            and e["slot"] == 0 and e["attempt"] == 2]
    live = sw.live()["h1"] + sw.live()["h2"]
    assert {"answers/1#1", "answers/2#1", paused} <= set(live)
    assert not any("already runs" in r for r in _signer_refusals(_sw_inbox(sw)))


def test_paused_agent_is_reported_once_when_paused_and_once_when_resumed() -> None:
    sw = Swarm()
    sw.round(0)
    _command(sw.plane, {"command": "pause", "selector": {"lane": "safety"}})
    for t in range(1, 12):
        sw.round(t)
    _command(sw.plane, {"command": "resume", "selector": {"lane": "safety"}})
    for t in range(12, 20):
        sw.round(t)
    sent = [(e["agent"], e["level"]) for r in sw.plane.reports for e in r.get("exceptions", [])]
    assert sent == [("safety/0#1", "PAUSED"), ("safety/0#1", "NORMAL")]


def test_host_cli_takes_the_swarm_id_from_its_signed_spec(tmp_path: Path, monkeypatch) -> None:
    from axor_wrap.cli import main
    from axor_wrap.swarm import cli as swarm_cli

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(_spec()))
    asked: list[str] = []

    def relay(swarm: str):  # noqa: ANN202
        asked.append(swarm)
        raise SystemExit(0)

    monkeypatch.setattr(swarm_cli, "_relay", relay)
    with pytest.raises(SystemExit):
        main(["swarm", "host", "--name", "h1", "--federation", "00" * 32, "--operator",
              OP_PUB, "--spec", str(spec), "--dir", str(tmp_path),
              "--run", "true"])
    assert asked == ["bot"]
