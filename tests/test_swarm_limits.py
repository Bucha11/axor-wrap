"""What a swarm's owner signs holds: halted merges, quarantine, tokens and
open pull requests. Each limit here is one that was taken and did nothing."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from axor_core.kernel import swarm as sw

from axor_wrap import keys as kk
from axor_wrap.agents import open_prs, usage
from axor_wrap.agents import program_run as pr
from axor_wrap.agents import swarm_gateway as sg
from tests import test_solo, test_swarm_run
from tests.test_program_gate import _commit, _git
from tests.test_swarm_run import SPEC, TASKS, _repo, _spawn

world, solo = test_swarm_run.world, test_solo.solo      # the fixtures
in_tokens = pytest.mark.skipif(not hasattr(sw, "not_enforced"), reason="needs an axor-core whose budgets are in tokens")


def _narrow(s, action, selector=None):
    s._began = sw.apply_command(s.in_force(), {
        "action": action, "swarm": "ada-swarm", "spec_seq": 1, "doc_id": f"c{time.time_ns()}", "selector": selector or {}})


# ── halted merges and quarantine, in the program's train ──

@pytest.fixture
def running(solo):
    """A program whose first two pieces are done, each by the build lane's agent."""
    make, repo = solo
    s = make()
    s.gateway.server.start()
    s.service.start()
    s.join()
    s.service.step()
    inbox = s.gateway.inbox
    for i in range(2):
        key, item = inbox.take("build", f"build/claude/{i}")
        ws = json.loads(item["text"])["workstream"]
        sha = _commit(repo, f"w-{ws}", {f"{'server' if ws == 'api' else 'web'}/on": "x"}, start="program/auth")
        inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "exit": 0},
                     {"lane": "build", "variant": "claude", "slot": f"build/claude/{i}"})

    def on():
        for _ in range(3):
            s.gateway.step()
            s.service.step()
            while (got := inbox.take("review", "review/gpt/0")) is not None:
                inbox.finish(got[0], {"digest": "git:x", "claim": "pass", "exit": 0},
                             {"lane": "review", "variant": "gpt", "slot": "review/gpt/0"})
    yield s, repo, on
    s.service.stop()
    s.gateway.server.stop()


def test_nothing_merges_while_the_swarm_s_merges_are_halted(running):
    s, repo, on = running
    before, was = _git(repo, "rev-parse", "program/auth"), s._began
    _narrow(s, "halt_merge_train")
    on()
    assert not s.service.merged and _git(repo, "rev-parse", "program/auth") == before
    assert {leg["workstream"]: leg.get("held") for leg in s.service.report()["legs"]} == dict.fromkeys(
        ("api", "ui"), "the swarm's merges are halted")
    assert not s.service.tries and not s.service.refused        # no attempt of its author's is spent
    s._began = was                                              # a new version of the spec ends the command
    on()
    assert set(s.service.merged) == {"api", "ui"} and not s.service.on_hold


def test_nothing_merges_while_the_program_s_owner_halts_it(running):
    s, _repo, on = running
    pr.sign_command(s.keys, "auth", "halt_merge_train", {"workstream": "ui"})
    on()
    assert set(s.service.merged) == {"api"} and "halted" in s.service.on_hold["ui"]
    pr.lift_commands("auth", {"workstream": "ui"}, "halt_merge_train")
    on()
    assert set(s.service.merged) == {"api", "ui"}


def test_a_halt_that_comes_while_a_head_is_checked_stops_its_merge(running):
    s, repo, on = running
    before, checks = _git(repo, "rev-parse", "program/auth"), s.service.gate.check

    def check(tree, gate, *more):
        _narrow(s, "halt_merge_train")
        return checks(tree, gate, *more)

    s.service.gate.check = check
    s.service._ahead = lambda _items: None                      # or it comes before the merge's own turn
    on()
    assert not s.service.merged and _git(repo, "rev-parse", "program/auth") == before
    assert set(s.service.on_hold) == {"api", "ui"} and not s.service.tries and not s.service.refused


def test_a_quarantined_agent_s_work_stays_in_the_swarm(running):
    s, _repo, on = running
    was = s._began
    _narrow(s, "quarantine", {"slot": "build/claude/0"})
    on()
    assert len(s.service.merged) == 1                           # the other agent's
    s._began = was
    on()
    assert len(s.service.merged) == 2


def test_an_agent_quarantined_after_it_handed_its_work_over_does_not_merge(running):
    s, _repo, on = running
    s.gateway.step()                                            # both results are the program's now
    _narrow(s, "quarantine", {"lane": "build"})
    on()
    assert not s.service.merged and set(s.service.on_hold.values()) == {"its agent is quarantined"}


def test_a_quarantined_reviewer_s_verdict_does_not_count(running):
    s, _repo, on = running
    _narrow(s, "quarantine", {"lane": "review"})
    on()
    assert not s.service.merged and not s.service.reviews and set(s.service.pending) == {"api", "ui"}
    assert set(s.service.waits) == {"api", "ui"}                # asked of another in a while


def test_a_member_s_gateway_keeps_back_what_its_swarm_holds():
    eff = sw.effective(sw.parse_spec({**SPEC, "swarm": "bot"}, 1))
    work = {"peer": "program-auth", "text": "{}", "labels": {"lane": "answers"}}
    review = {**work, "text": '{"review": {}}'}
    halted = sw.apply_command(eff, {"action": "halt_merge_train", "swarm": "bot", "spec_seq": 1, "doc_id": "c",
                                    "selector": {}})
    assert not sg.held_back(eff, work) and sg.held_back(None, work)
    assert "halted" in sg.held_back(halted, work) and not sg.held_back(halted, review)
    assert not sg.held_back(halted, {**work, "peer": "theirs"})    # a peer's task merges nothing


# ── what a host starts under the order it has ──

def _host(world, tmp_path, **narrow):
    owner, signer, host, plane, started, clock = world
    host.workdir, _ = _repo(tmp_path)
    host.inbox = sg.Inbox(tmp_path / "inbox.json")
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    return owner, signer, host, plane, started, clock


def _task(host, key):
    host.inbox.add(key, "program-auth", "answers", json.dumps({"program": "auth", "n": key}))


@pytest.mark.parametrize("world", [TASKS], indirect=True)
@pytest.mark.parametrize("action", ["pause", "drain", "quarantine"])
def test_a_slot_the_swarm_s_owner_holds_ends_its_task_and_takes_no_other(world, tmp_path, action):
    owner, _signer, host, plane, started, _clock = _host(world, tmp_path)
    _task(host, "k1")
    _task(host, "k2")
    host.step()
    assert len(started) == 1
    docs = host.call("GET", "/documents", None)
    docs["commands"].append(kk.sign_command(owner, "bot", 1, action, {"lane": "answers"}))
    docs["commands"].append({"doc": {"body": {"action": "stop"}}, "chain": []})     # nobody's word
    host.step()
    assert started[0].code is None                              # it works on
    started[0].code = 0
    host.step()
    assert len(started) == 1 and [k for k, _ in host.inbox.done()] == ["k1"]
    assert host.inbox.done()[0][1]["labels"]["slot"] == "answers/default/0"
    docs["commands"].clear()
    host.step()
    assert len(started) == 2


def _said(home: Path, folder: str, session: str, *answers: tuple[str, int]) -> None:
    d = home / "projects" / folder
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"{session}.jsonl").open("a") as f:
        for name, n in answers:
            f.write(json.dumps({"message": {"id": name, "usage": {
                "input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 9000,
                "output_tokens": n - 3}}}) + "\n")


@pytest.mark.parametrize("world", [TASKS], indirect=True)
def test_a_host_reports_what_its_agents_took(world, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _owner, _signer, host, plane, started, clock = _host(world, tmp_path)
    _task(host, "k1")
    host.step()
    folder = usage._slug(started[0].env["AXOR_WORKTREE"])
    _said(tmp_path / "claude", folder, "s", ("m1", 100), ("m1", 110), ("m2", 40))
    clock.t += usage.COUNT_S
    host.step()
    slot = plane["reports"][-1]["slots"]["answers/default/0"]
    assert (slot["turns"], slot["tokens"], plane["reports"][-1]["spent"]) == (2, 150, 150)
    # codex, in the same tree; what is written since is added, once
    f = tmp_path / "codex/sessions/2026/12/25/rollout-x.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in (
        {"type": "session_meta", "payload": {"id": "x", "cwd": started[0].env["AXOR_WORKTREE"]}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 1000, "cached_input_tokens": 950, "output_tokens": 10}}}})))
    started[0].code = 0
    host.step()                                                 # counted as it ends, before its tree goes
    slot = plane["reports"][-1]["slots"]["answers/default/0"]
    assert (slot["turns"], slot["tokens"]) == (3, 210)
    _task(host, "k2")                                           # the attempt goes on: so does its count
    host.step()
    _said(tmp_path / "claude", usage._slug(started[1].env["AXOR_WORKTREE"]), "t", ("m3", 5))
    clock.t += usage.COUNT_S
    host.step()
    report = plane["reports"][-1]
    assert (report["slots"]["answers/default/0"]["tokens"], report["spent"]) == (215, 215)
    # and over a restart of the host
    assert usage.Meter(json.loads(host.cursor_path.read_text())["spent"]).total == 215


def test_an_agent_in_the_host_s_own_checkout_tells_its_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "none"))
    _said(tmp_path, "-repo", "mine", ("m1", 100))
    _said(tmp_path, "-repo/mine/subagents", "helper", ("m2", 20))
    _said(tmp_path, "-repo", "its-owner-s", ("m9", 5000))
    over = threading.Event()
    over.set()
    usage.tell(tmp_path / "used.json", lambda: {"mine"}, over)
    assert usage.told(tmp_path / "used.json") == (2, 120) and usage.told(tmp_path / "no.json") == (0, 0)


def test_tokens_of_the_last_hour_go_by():
    m = usage.Meter()
    m.add(100, 10_000)
    m.add(50, 12_000)
    assert (m.hour(12_000), m.hour(13_900), m.hour(16_000), m.total) == (150, 50, 0, 150)
    again = usage.Meter(json.loads(json.dumps(m.kept())))
    assert (again.total, again.hour(12_000)) == (150, 150) and usage.Meter({"total": "x"}).total == 0


LIMITED = {**TASKS, "budgets": {"tokens_per_hour": 1000, "tokens_total": 5000}}


@in_tokens
@pytest.mark.parametrize("world", [LIMITED], indirect=True)
def test_at_its_token_limit_a_swarm_begins_nothing_until_the_hour_goes_by(world, tmp_path):
    _owner, signer, host, plane, started, clock = _host(world, tmp_path)
    signer.clock, signer.meter = clock, host.meter
    _task(host, "k1")
    host.meter.add(999, clock.t)
    host.step()
    assert len(started) == 1
    host.meter.add(1, clock.t)
    _task(host, "k2")
    started[0].code = 0
    host.step()
    assert len(started) == 1 and "1,000 tokens an hour" in host.agents["answers/default/0"].waits
    wait = signer.sign(_spawn("answers/default/1"))             # nor does the signer sign another
    assert "1,000 tokens an hour" in wait["wait"] and "refused" not in wait
    clock.t += 3601 - 3601 % 300
    signer.plane_seen()
    host.agents["answers/default/0"].until = clock.t + 900
    host.step()
    assert len(started) == 2 and "signed" in signer.sign(_spawn("answers/default/1"))
    # what its other computers took counts by the plane's word, and one limit has no hour
    started[1].code = 0
    _task(host, "k3")
    call = host.call
    host.call = lambda m, p, b: {"orders": [], "spent": {"hour": 0, "total": 5000}} if "/orders" in p else call(m, p, b)
    host.step()
    assert len(started) == 2 and "5,000 tokens in all" in host.agents["answers/default/0"].waits


# ── open pull requests ──

def test_open_pull_requests_are_counted_by_their_branches():
    now, said = [0.0], ["axor/bot/answers/default/0-a", "axor/bot/answers/default/0-b", "axor/bot/answers/gpt/0-a",
                        "axor/bot/review/default/0-a", "axor/other/answers/default/0-a", "program/p", "ada/own"]
    asked = []
    prs = open_prs.OpenPrs(Path("/x"), ask=lambda p: asked.append(p) or list(said), clock=lambda: now[0])
    slot = "answers/default/0"
    assert not prs.full("bot", slot, None, None, set()) and not asked       # no limit: nobody is asked
    assert not prs.full("bot", slot, 4, 3, set()) and "3 open" in prs.full("bot", slot, 3, None, set())
    assert "4 open" in prs.full("bot", slot, 4, None, {"p"}) and "2 open" in prs.full("bot", slot, None, 2, set())
    assert not prs.full("bot", "answers/default/1", None, 1, set())
    assert len(asked) == 1
    said.clear()
    now[0] = 61.0
    assert not prs.full("bot", slot, 1, 1, {"p"}) and "limit is 0" in prs.full("bot", slot, 0, None, set())

    def away(_p):
        raise OSError("no network")

    prs.ask, now[0] = away, 200.0
    assert "GitHub does not say" in prs.full("bot", slot, 9, None, set())   # not known: nothing new


CAPPED = {**SPEC, "lanes": {"answers": {"replicas": 2, "focus": "fix it", "open_prs": 1}}}


@in_tokens
@pytest.mark.parametrize("world", [CAPPED], indirect=True)
def test_a_lane_at_its_limit_of_open_pull_requests_begins_nothing(world, tmp_path):
    _owner, _signer, host, _plane, started, _clock = _host(world, tmp_path)
    said, now = ["axor/bot/answers/default/1-x"], [0.0]
    host.open_prs = open_prs.OpenPrs(tmp_path, ask=lambda _p: list(said), clock=lambda: now[0])
    host.step()
    assert not started and "answers/default/0" in host.agents
    said.clear()
    now[0] = 61.0
    host.step()
    assert len(started) == 1 and "axor/bot/answers/default/0-" in started[0].env["AXOR_FOCUS"]


@in_tokens
@pytest.mark.parametrize("world", [{**TASKS, "lanes": {"answers": {"replicas": 1, "open_prs": 1}}, "peers": {
    p: {"receive_lanes": ["answers"]} for p in ("program-auth", "program-b")}}], indirect=True)
def test_a_program_s_own_pull_request_does_not_hold_its_work(world, tmp_path):
    _owner, _signer, host, _plane, started, _clock = _host(world, tmp_path)
    host.inbox.add("k0", "program-b", "answers", json.dumps({"program": "b", "n": 0}))
    _task(host, "k1")
    host.open_prs = open_prs.OpenPrs(tmp_path, ask=lambda _p: ["program/auth"])
    host.step()
    assert len(started) == 1 and started[0].env["AXOR_TASK_FROM"] == "peer:program-auth"


# ── before a signature ──

@in_tokens
@pytest.mark.parametrize(("sign", "says"), [
    (lambda k: kk._post_spec(None, k, "bot", {**SPEC, "budgets": {"usd_total": 5}}, True), "tokens_total"),
    (lambda k: kk._post_spec(None, k, "bot", {**SPEC, "probe_rate": 0.1}, True), "probe_rate"),
    (lambda k: kk._post_ceiling(None, k, {"usd_per_hour": 5}, True), "usd_per_hour"),
    (lambda k: kk._post_command(lambda *_a: {}, k, "bot", "throttle", {}, {"usd_per_hour": 5}, True), "usd_per_hour"),
    (lambda k: pr.sign_and_keep(k, {**test_solo._solo_program(), "ceiling": {"usd_total": 5}}, 1), "usd_total")])
def test_a_limit_nothing_enforces_is_not_signed(tmp_path, monkeypatch, sign, says):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    monkeypatch.setattr(kk, "_in_force", lambda *_a: ({"seq": 1}, []))
    with pytest.raises(SystemExit, match=f"not signed: .*{says}"):
        sign(ada)
