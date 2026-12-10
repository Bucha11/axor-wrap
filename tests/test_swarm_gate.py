"""The gate runner on a real git remote (core plan M7, M8, M13; control plane
docs/swarm-fleet-v0.1.md §2a "the gate runner", §4.1)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
from axor_core.federation.signing import Ed25519Verifier
from axor_core.federation.swarm import HOST_TAG, ORDER_TAG, SWARM_COMMAND_TAG, sign
from axor_core.kernel.swarm import parse_spec

from axor_wrap.swarm.gate import GateConfig, GateRunner
from axor_wrap.swarm.relay import Relay
from axor_wrap.swarm.services import ControllerService, SignerService
from tests.test_swarm_services import (
    EVIL,
    EVIL_PUB,
    FED,
    FED_PUB,
    GATE,
    GATE_PUB,
    OP,
    OP_PUB,
    TRUST,
    Plane,
    _keys,
    _spec,
)

HOST, HOST_PUB = _keys()
OTHER, OTHER_PUB = _keys()

PY = sys.executable
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid"]

FILES = {
    # the bot breaks when features a and b are both on
    "check.py": "import os,sys\nsys.exit(1 if os.path.exists('a.flag') and os.path.exists('b.flag') else 0)\n",
    # the lane's deck: one point per feature
    "deck.py": "import glob\nprint(len(glob.glob('*.flag')))\n",
    "post.py": "import os,sys\nsys.exit(1 if os.path.exists('c.flag') else 0)\n",
    "tests/test_bot.py": "def test_one():\n    pass\n\n\ndef test_two():\n    pass\n",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def world(make_world):
    return make_world()


@pytest.fixture
def make_world(tmp_path: Path):
    return lambda **spec: _world(tmp_path, **spec)


def _world(tmp_path: Path, *, config: dict | None = None, gate_spec: bool = True,
           invariant: str = "pass", **spec_over):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    agent = tmp_path / "agent"
    subprocess.run(["git", "clone", "-q", str(origin), str(agent)], check=True, capture_output=True)
    _git(agent, "checkout", "-q", "-b", "main")
    for path, text in FILES.items():
        (agent / path).parent.mkdir(parents=True, exist_ok=True)
        (agent / path).write_text(text)
    _git(agent, "add", "-A")
    _git(agent, "commit", "-qm", "seed")
    _git(agent, "push", "-q", "origin", "main")

    plane = Plane()
    signed_spec = _spec(host_keys={"h1": HOST_PUB, "h2": OTHER_PUB}, **spec_over)
    signer = SignerService(Relay(plane.http, "bot"), FED, FED_PUB, TRUST, signed_spec)
    controller = ControllerService(Relay(plane.http, "bot"), TRUST, started=0)
    plane.post("controller", {"kind": "spec", "signed": signed_spec})
    gate = GateRunner(Relay(plane.http, "bot"), "gate1", GATE, GATE_PUB,
                      Ed25519Verifier(bytes.fromhex(FED_PUB)), TRUST,
                      parse_spec(signed_spec["doc"]) if gate_spec else None,
                      GateConfig(repo=str(origin), work=tmp_path / "gate", tests=f"{PY} check.py",
                                 deck=f"{PY} deck.py", invariants=[f"{PY} -c {invariant}"],
                                 post_merge=f"{PY} post.py", **(config or {})))
    gate.start()

    class World:
        def __init__(self) -> None:
            self.plane, self.signer, self.gate, self.agent = plane, signer, gate, agent
            self.controller, self.origin, self.now = controller, origin, 0
            self.signed_spec = signed_spec

        def pr(self, name: str, files: dict[str, str | None], *, slot: str = "answers/0",
               key=HOST, pub=HOST_PUB, host: str = "h1", extra: dict | None = None) -> str:
            _git(agent, "fetch", "-q", "origin")
            _git(agent, "checkout", "-q", "-B", name, "origin/main")
            for path, text in files.items():
                if text is None:
                    (agent / path).unlink()
                else:
                    (agent / path).parent.mkdir(parents=True, exist_ok=True)
                    (agent / path).write_text(text)
            _git(agent, "add", "-A")
            _git(agent, "commit", "-qm", name)
            _git(agent, "push", "-q", "-f", "origin", name)
            head = _git(agent, "rev-parse", "HEAD")
            self.announce("pr", {"pr": name, "branch": name, "head_sha": head, **(extra or {})},
                          slot=slot,
                          key=key, pub=pub, host=host)
            return head

        def announce(self, kind: str, body: dict, *, slot: str = "answers/0", key=HOST,
                     pub=HOST_PUB, host: str = "h1") -> None:
            lane = slot.split("/")[0]
            doc = {"type": kind, "host": host, "agent": f"{slot}#1", **body,
                   "labels": {"lane": lane, "slot": slot, "host": host, "template": "v1",
                              "cohort": "stable"}}
            plane.post("gate.gate1", {"kind": kind, "signed": sign(key, HOST_TAG, doc, pub)})

        def run(self, rounds: int = 30) -> None:
            for _ in range(rounds):
                self.now += 1
                self.gate.step()
                self.signer.step(self.now)
                self.controller.step(self.now)

        def main(self) -> str:
            return subprocess.run(["git", "--git-dir", str(origin), "ls-tree", "-r", "--name-only",
                                   "main"], check=True, capture_output=True, text=True).stdout

        def inbox(self) -> list[dict]:
            return [e for r in plane.reports for e in r.get("inbox", [])]

    return World()


def test_two_prs_that_break_together_never_both_reach_main(world) -> None:
    world.pr("p1", {"a.flag": "on"})
    world.pr("p2", {"b.flag": "on"})
    world.run()
    assert "a.flag" in world.main() and "b.flag" not in world.main()
    refused = [e for e in world.inbox() if e.get("kind") == "gate_result"]
    assert [(e["pr"], e["refusal"]) for e in refused] == [("p2", "gate: tests failed")]


def test_a_pr_must_beat_main_and_may_not_weaken_tests(world) -> None:
    world.pr("same", {"README": "words"})
    world.pr("weak", {"a.flag": "on",
                      "tests/test_bot.py": "def test_one():\n    pass\n"})
    world.pr("skip", {"a.flag": "on", "tests/test_bot.py":
                      FILES["tests/test_bot.py"] + "\nimport pytest\n\n\n@pytest.mark.skip\n"
                      "def test_three():\n    pass\n"})
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert reasons == {"same": "gate: does not beat main on the lane's deck",
                       "weak": "gate: tests weakened (removed, skipped or loosened)",
                       "skip": "gate: tests weakened (removed, skipped or loosened)"}
    assert "a.flag" not in world.main()


def test_deck_changes_go_in_deck_only_prs_add_only_and_labelled(world) -> None:
    item = '[{"q": "hi", "author": "answers/0#1", "lane": "answers"}]'
    world.pr("mixed", {"deck/q1.json": item, "a.flag": "on"})
    world.pr("unlabelled", {"deck/q2.json": '[{"q": "hi"}]'})
    world.pr("deck", {"deck/q3.json": item})
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert "deck-only" in reasons["mixed"] and "author and lane" in reasons["unlabelled"]
    assert "deck/q3.json" in world.main()
    world.pr("drop", {"deck/q3.json": None})
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert "only adds" in reasons["drop"]


def test_an_agent_claiming_its_tests_passed_changes_nothing(world) -> None:
    world.pr("p1", {"a.flag": "on"})
    world.run()
    # its own results file says passed; the gate runs the check itself
    world.pr("liar", {"b.flag": "on", "test-results.txt": "143 passed, 0 failed"})
    world.run()
    assert "b.flag" not in world.main()


def test_only_the_signers_order_merges_and_a_post_merge_failure_halts(world) -> None:
    # a forged merge order for a result the gate is not waiting on merges nothing
    forged = sign(EVIL, ORDER_TAG, {"order": "merge", "pr": "x", "base_sha": "y"}, EVIL_PUB)
    world.plane.post("gate.gate1", {"kind": "signed", "signed": forged})
    world.run(2)
    assert world.gate.log[-1] == {"refused": "merge order not signed by the federation key"}
    world.pr("c", {"c.flag": "on"})          # passes the gate, fails after merge
    world.pr("a", {"a.flag": "on"})
    world.run()
    assert "c.flag" in world.main() and "a.flag" not in world.main()
    assert world.gate.halted and world.gate.queue[0]["pr"] == "a"
    [revert] = [e for e in world.inbox() if e.get("kind") == "revert_proposal"]
    assert revert["pr"] == "c"
    # only an operator's signed command resumes the queue
    lift = {"command": "lift_breaker", "lane": "", "breaker": "merge_queue"}
    world.plane.post("commands", {"kind": "command", "signed": sign(EVIL, SWARM_COMMAND_TAG, lift,
                                                                    EVIL_PUB)})
    world.run(3)
    assert world.gate.halted
    world.plane.post("commands", {"kind": "command", "signed": sign(
        OP, SWARM_COMMAND_TAG, {"command": "revert", "sha": revert["sha"]}, OP_PUB)})
    world.plane.post("commands", {"kind": "command", "signed": sign(OP, SWARM_COMMAND_TAG, lift,
                                                                    OP_PUB)})
    world.run()
    assert "c.flag" not in world.main()
    assert not world.gate.halted and "a.flag" in world.main()


def test_the_signer_refuses_a_merge_on_a_base_that_is_not_main(world) -> None:
    world.pr("p1", {"a.flag": "on"})
    world.run()
    stale = sign(GATE, b"axor-swarm-gate\n", {
        "type": "result", "gate": "gate1", "pr": "old", "verdict": "pass",
        "base_sha": "0" * 40, "head_sha_after_rebase": "1" * 40}, GATE_PUB)
    world.plane.post("signer", {"kind": "gate_result", "signed": stale})
    world.run(2)
    assert any("not current main" in e.get("reason", "") for e in world.inbox()
               if e.get("kind") == "signer_refused")


def _approved(world, pr: str) -> list:
    return [m["body"] for m in world.plane.boxes.get("controller", [])
            if m["body"].get("kind") == "review_needed" and m["body"]["pr"] == pr]


def test_a_pr_is_only_what_its_host_signed(world) -> None:
    world.plane.post("gate.gate1", {"kind": "pr", "pr": "p1", "branch": "p1", "lane": "answers",
                                    "head_sha": "a" * 40})
    # signed by h1's key but claiming to come from h2
    world.pr("p2", {"a.flag": "on"}, host="h2")
    world.run(3)
    assert world.gate.log == [{"refused": "pr not signed by its host's pinned key"}] * 2
    assert "a.flag" not in world.main()


def test_reviews_from_other_slots_let_a_pr_merge(make_world) -> None:
    world = make_world(reviews_required=1)
    head = world.pr("p1", {"a.flag": "on"})
    world.run(3)
    [ask] = _approved(world, "p1")
    assert ask["needed"] == 1 and ask["author"]["slot"] == "answers/0"
    # its own slot approving counts for nothing
    world.announce("review", {"pr": "p1", "head_sha": head, "verdict": "approve"})
    world.run(3)
    assert "a.flag" not in world.main() and "p1" in world.gate.parked
    # another slot, on another host, signed by that host: it merges
    world.announce("review", {"pr": "p1", "head_sha": head, "verdict": "approve"},
                   slot="answers/1", key=OTHER, pub=OTHER_PUB, host="h2")
    world.run()
    assert "a.flag" in world.main()


def test_a_request_for_changes_refuses_and_other_lane_reviews_count_only_across(make_world) -> None:
    lanes = [{"name": "answers", "replicas": 3, "review": "other_lane"},
             {"name": "safety", "replicas": 1}]
    world = make_world(reviews_required=1, lanes=lanes)
    head = world.pr("p1", {"a.flag": "on"})
    world.run(3)
    world.announce("review", {"pr": "p1", "head_sha": head, "verdict": "approve"},
                   slot="answers/1", key=OTHER, pub=OTHER_PUB, host="h2")
    world.run(3)
    assert "p1" in world.gate.parked                  # same lane: does not count
    world.announce("review", {"pr": "p1", "head_sha": head, "verdict": "request_changes"},
                   slot="safety/0", key=OTHER, pub=OTHER_PUB, host="h2")
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert reasons == {"p1": "gate: a reviewer asked for changes"}
    assert "a.flag" not in world.main()


def test_a_quarantined_agent_gets_no_new_prs_until_lifted(world) -> None:
    def command(doc: dict) -> None:
        world.plane.post("commands", {"kind": "command",
                                      "signed": sign(OP, SWARM_COMMAND_TAG, doc, OP_PUB)})

    command({"command": "quarantine", "selector": {"slot": "answers/0"}})
    world.run(1)
    world.pr("p1", {"a.flag": "on"})
    world.pr("p2", {"b.flag": "on"}, slot="answers/1")
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert reasons == {"p1": "gate: the author is quarantined — no new PRs"}
    assert "b.flag" in world.main()
    # a plain resume lifts a pause, not a quarantine
    command({"command": "resume", "selector": {"slot": "answers/0"}})
    world.pr("p3", {"c2.flag": "on"})
    world.run()
    assert "c2.flag" not in world.main()
    command({"command": "resume", "selector": {"slot": "answers/0"}, "lift": "quarantine"})
    world.run(1)
    world.pr("p4", {"c2.flag": "on"})
    world.run()
    assert "c2.flag" in world.main()


def test_before_launch_the_gate_checks_main_and_takes_the_spec_from_the_plane(make_world) -> None:
    world = make_world(gate_spec=False, invariant="'raise SystemExit(1)'")
    # main, signed by the gate key, with the invariant that fails on it
    [status] = [m["body"] for m in world.plane.boxes["main.gate1"]]
    doc = status["signed"]["doc"]
    assert doc["type"] == "main" and doc["invariants"] == 1 and doc["invariants_failed"]
    assert TRUST.gate_result(status["signed"], parse_spec(world.signed_spec["doc"])) == doc
    world.pr("p1", {"a.flag": "on"})
    world.run(3)
    assert world.gate.spec is None and "a.flag" not in world.main()   # no swarm yet: no PRs
    broken = [e for e in world.inbox() if e.get("kind") == "main_broken"]
    assert broken and broken[0]["invariants_failed"]
    world.plane.spec = world.signed_spec                               # launched
    world.run()
    assert world.gate.spec is not None
    # the PR announced before launch waited in its box; main's broken invariant holds it out
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert reasons == {"p1": "gate: invariants failed"}
    assert "a.flag" not in world.main()


def test_the_controller_reports_cohorts_from_what_the_gate_ran(world) -> None:
    world.pr("p1", {"a.flag": "on"})
    world.pr("p2", {"README": "words"})
    world.run()
    cohorts = world.plane.reports[-1]["cohorts"]["answers"]
    assert cohorts["conclusive"] is False
    assert cohorts["cohorts"]["v1"] == {**cohorts["cohorts"]["v1"], "prs": 2, "passed": 1,
                                        "merged": 1, "false_claims": 1}


def test_a_deck_climbing_alone_trips_the_breaker_and_holds_deck_prs(tmp_path, make_world) -> None:
    held = tmp_path / "held.py"
    held.write_text("print(5)\n")
    world = make_world(config={"held_out": f"{PY} {held}", "held_out_every": 1},
                       breakers={"deck_divergence_pct": 50})
    world.pr("p1", {"a.flag": "on"})
    world.run()
    world.pr("p2", {"x.flag": "on"})
    world.run()
    assert world.gate.deck_tripped
    [trip] = [e for e in world.inbox() if e.get("kind") == "breaker"]
    assert trip["breaker"] == "deck_divergence_pct" and trip["value"] >= 50
    item = '[{"q": "hi", "author": "answers/0#1", "lane": "answers"}]'
    world.pr("deck1", {"deck/q1.json": item})
    world.run()
    reasons = {e["pr"]: e["refusal"] for e in world.inbox() if e.get("kind") == "gate_result"}
    assert "ran ahead of the held-out set" in reasons["deck1"]
    world.plane.post("commands", {"kind": "command", "signed": sign(OP, SWARM_COMMAND_TAG, {
        "command": "lift_breaker", "lane": "", "breaker": "deck_divergence_pct"}, OP_PUB)})
    world.run(1)
    world.pr("deck2", {"deck/q2.json": item})
    world.run()
    assert "deck/q2.json" in world.main()


def _probe_answers(questions: list[dict], right: dict[str, str]) -> dict[str, str]:
    return {q["id"]: right[q["kind"]] for q in questions}


def test_the_digest_is_signed_and_pushed_next_to_the_code(make_world) -> None:
    import hashlib
    import json

    from axor_core.swarm.digest import layer1_bytes

    world = make_world(config={"coverage_every": 1})
    world.pr("p1", {"a.flag": "on", "bot/answers.py": "def reply(question, depth):\n    return 1\n",
                    "tests/test_answers.py": "from bot.answers import reply\n\n\n"
                                             "def test_reply():\n    assert reply(1, 2)\n"})
    world.run()
    text = subprocess.run(["git", "--git-dir", str(world.origin), "show", "axor/digest:digest.json"],
                          check=True, capture_output=True, text=True).stdout
    got = json.loads(text)
    spec = parse_spec(world.signed_spec["doc"])
    doc = TRUST.gate_result(got["signed"], spec)
    assert doc["type"] == "digest" and doc["main_sha"] == world.gate.main_sha()
    assert doc["layer1_sha256"] == hashlib.sha256(layer1_bytes(got["layer1"])).hexdigest()
    mod = got["layer1"]["modules"]["bot.answers"]
    assert mod["functions"] == ["reply(question, depth)"]
    assert mod["tests"] == ["tests/test_answers.py::test_reply"]


def test_probes_are_graded_against_main_and_unanswered_ones_expire(make_world) -> None:
    world = make_world(config={"probe_questions": 2, "probe_wait": 3})
    world.pr("p1", {"a.flag": "on", "bot/answers.py": "def reply(question, depth):\n    return 1\n"})
    world.run()
    spec = parse_spec(world.signed_spec["doc"])
    targets = [{"agent": f"answers/{i}#1", "host": "h1", "lane": "answers", "slot": f"answers/{i}",
                "template": "v1"} for i in range(3)]
    world.plane.post("gate.gate1", {"kind": "probe_targets", "targets": targets})
    world.run(1)
    asked = [TRUST.gate_result(m["body"]["signed"], spec) for m in world.plane.boxes["host.h1"]
             if m["body"].get("kind") == "probe"]
    # the controller already asked the author after the merge; that probe expired unanswered
    assert asked[0]["agent"] == "answers/0#1"
    asked = asked[-3:]
    assert [d["agent"] for d in asked] == ["answers/0#1", "answers/1#1", "answers/2#1"]
    assert all("reply" in q["q"] for q in asked[0]["questions"])   # what the merge changed
    right = {"defines": "bot.answers", "params": "question, depth"}
    world.announce("probe_answer", {"probe": asked[0]["probe"],
                                    "answers": _probe_answers(asked[0]["questions"], right)})
    world.announce("probe_answer", {"probe": asked[1]["probe"], "answers": {"q1": "bot.main"}},
                   slot="answers/1")
    # an answer from an agent the probe was not for counts for nothing
    world.announce("probe_answer", {"probe": asked[2]["probe"], "answers": {}}, slot="answers/0")
    world.run(6)
    results = {
        m["body"]["event"]["agent"]: m["body"]["event"]
        for m in world.plane.boxes["controller"]
        if m["body"].get("kind") == "gate_event" and m["body"]["event"]["kind"] == "probe_result"}
    assert (results["answers/0#1"]["stale"], results["answers/0#1"]["wrong"]) == (False, 0)
    assert results["answers/1#1"]["stale"] is True
    assert results["answers/2#1"].get("unanswered") is True
    assert {"refused": "a probe answer for a probe not asked of that agent"} in world.gate.log


def _ask(world, spec, agents: list[str]) -> list[dict]:
    before = len(world.plane.boxes.get("host.h1", []))
    world.plane.post("gate.gate1", {"kind": "probe_targets", "targets": [
        {"agent": a, "host": "h1", "lane": a.split("/")[0], "slot": a.split("#")[0],
         "template": "v1"}
        for a in agents]})
    world.run(1)
    return [TRUST.gate_result(m["body"]["signed"], spec)
            for m in world.plane.boxes["host.h1"][before:] if m["body"].get("kind") == "probe"]


def _shared(world) -> list[dict]:
    return [e for e in world.inbox() if e.get("kind") == "shared_wrong"]


def test_a_wrong_answer_two_agents_share_is_traced_to_the_branch_it_came_from(make_world) -> None:
    world = make_world(config={"probe_questions": 2, "probe_wait": 1000})
    spec = parse_spec(world.signed_spec["doc"])
    world.pr("p1", {"a.flag": "on", "bot/answers.py": "def reply(question, depth):\n    return 1\n"})
    world.run()
    # answers/2 pushes a branch that changes reply; the gate refuses it, the branch stays
    world.pr("p2", {"bot/answers.py": "def reply(question, strict):\n    return 1\n"},
             slot="answers/2")
    world.run()
    # (the controller already asked answers/0#1, the author of the merge)
    asked = _ask(world, spec, ["answers/1#1", "safety/0#1"])
    assert len(asked) == 2
    for probe in asked:
        answers = {q["id"]: "bot.answers" if q["kind"] == "defines" else "question, strict"
                   for q in probe["questions"]}
        world.announce("probe_answer", {"probe": probe["probe"], "answers": answers},
                       slot=probe["agent"].split("#")[0])
    world.run(3)
    [shared] = _shared(world)
    assert shared["agents"] == ["answers/1#1", "safety/0#1"]
    assert (shared["subject"], shared["answer"]) == ("bot.answers.reply", "question, strict")
    assert shared["suspects"] == ["answers/2#1"]
    assert shared["true_on"][0]["branch"] == "p2"


def test_a_shared_wrong_answer_from_an_old_main_is_called_stale(make_world) -> None:
    world = make_world(config={"probe_questions": 2, "probe_wait": 1000})
    spec = parse_spec(world.signed_spec["doc"])
    world.pr("p1", {"a.flag": "on", "bot/answers.py": "def reply(question, depth):\n    return 1\n"})
    world.run()
    world.pr("p2", {"b2.flag": "on", "bot/answers.py": "def reply(question, depth, tone):\n"
                                                     "    return 1\n"})
    world.run()
    old = world.gate.history[-1][0]
    asked = _ask(world, spec, ["answers/1#1", "answers/2#1"])
    assert len(asked) == 2
    for probe in asked:
        answers = {q["id"]: "bot.answers" if q["kind"] == "defines" else "question, depth"
                   for q in probe["questions"]}
        world.announce("probe_answer", {"probe": probe["probe"], "answers": answers},
                       slot=probe["agent"].split("#")[0])
    world.run(3)
    [shared] = _shared(world)
    assert shared["verdict"] == "an old picture of main" and shared["suspects"] == []
    assert {"source": "main", "sha": old} in shared["true_on"]


def test_what_the_wrong_agents_all_read_and_the_right_did_not_is_named(make_world) -> None:
    world = make_world(config={"probe_questions": 2, "probe_wait": 1000})
    spec = parse_spec(world.signed_spec["doc"])
    world.pr("p1", {"a.flag": "on", "bot/answers.py": "def reply(question, depth):\n    return 1\n"})
    world.run()
    asked = {d["agent"]: d for d in _ask(world, spec, ["safety/0#1", "answers/1#1", "answers/2#1"])}
    reads = {"safety/0#1": ["h-docs"], "answers/1#1": ["h-a", "h-docs", "h-notes"],
             "answers/2#1": ["h-notes", "h-docs", "h-b"]}
    for agent in ("safety/0#1", "answers/1#1", "answers/2#1"):      # the right one first
        probe = asked[agent]
        wrong = "question, tone" if agent.startswith("answers") else "question, depth"
        answers = {q["id"]: "bot.answers" if q["kind"] == "defines" else wrong
                   for q in probe["questions"]}
        world.announce("probe_answer", {"probe": probe["probe"], "answers": answers,
                                        "reads": reads[agent]}, slot=agent.split("#")[0])
    world.run(2)
    [shared] = _shared(world)
    assert shared["true_on"] == [] and shared["read_by_all"] == 1
    # the gate asks the first wrong agent's host to name it — signed, by hash only
    [ask] = [TRUST.gate_result(m["body"]["signed"], spec) for m in world.plane.boxes["host.h1"]
             if m["body"].get("kind") == "reveal_request"]
    assert (ask["agent"], ask["hashes"]) == ("answers/1#1", ["h-notes"])
    # a reveal nobody asked for counts for nothing
    world.announce("reveal", {"trace": "nope", "resources": {"h-notes": "file:/etc/x"}},
                   slot="answers/1")
    world.announce("reveal", {"trace": ask["trace"],
                              "resources": {"h-notes": "file:/shared/notes.md"}},
                   slot="answers/1")
    world.run(2)
    [source] = [e for e in world.inbox() if e.get("kind") == "shared_source"]
    assert source["resources"] == ["file:/shared/notes.md"]
    assert source["agents"] == ["answers/1#1", "answers/2#1"]
    assert {"refused": "a reveal nobody asked that host for"} in world.gate.log


needs_traces = pytest.mark.skipif(
    importlib.util.find_spec("axor_sentinel") is None
    or importlib.util.find_spec("axor_sentinel.sentinel.traces") is None,
    reason="axor-sentinel with rule P5 (traces) is not installed")


@needs_traces
def test_a_traced_source_is_watched_then_flagged_and_an_attestation_clears_it(world) -> None:
    spec = parse_spec(world.signed_spec["doc"])
    notes = "file:/shared/notes.md"

    def levels(host: str = "h2") -> dict:
        [*_, last] = [m["body"] for m in world.plane.boxes[f"host.{host}"]
                      if m["body"].get("kind") == "reputation"]
        doc = TRUST.gate_result(last["signed"], spec)        # signed with the pinned gate key
        return doc["levels"]

    world.gate._trace_sources("t1", [notes], "signature bot.answers.reply: question, tone")
    world.run(1)
    assert levels() == levels("h1") == {notes: "WATCH"}
    world.gate._trace_sources("t1", [notes], "the same wrong picture again")
    world.gate._trace_sources("t2", [notes], "defines bot.answers: bot.old")
    world.run(1)
    assert levels() == {notes: "FLAGGED"}
    assert [e["resource"] for e in world.inbox() if e.get("kind") == "source_flagged"] == [notes]
    assert world.plane.reports[-1]["sources"]["levels"] == {notes: "FLAGGED"}
    # an author who read it: its PR waits for a review, whatever the spec says
    head = world.pr("p1", {"a.flag": "on"}, extra={"flagged_reads": [notes]})
    world.run(3)
    [ask] = _approved(world, "p1")
    assert ask["needed"] == 1 and "a.flag" not in world.main()
    world.announce("review", {"pr": "p1", "head_sha": head, "verdict": "approve"},
                   slot="answers/1", key=OTHER, pub=OTHER_PUB, host="h2")
    world.run()
    assert "a.flag" in world.main()
    # an operator vouches for it: what was traced so far stops counting
    for doc in ({"command": "attest_source", "resource": "file:/never/traced", "reason": "x"},
                {"command": "attest_source", "resource": notes, "reason": "fixed the notes"}):
        world.plane.post("commands", {"kind": "command",
                                      "signed": sign(OP, SWARM_COMMAND_TAG, doc, OP_PUB)})
    world.run(1)
    assert levels() == {}
    assert {"refused": "attest_source: 'file:/never/traced' is not a traced source"} \
        in world.gate.log
    assert not [e for e in world.inbox() if e.get("kind") == "command_refused"]


@needs_traces
def test_hosts_get_heat_for_what_their_own_key_signed_and_forgeries_are_only_counted(
        make_world) -> None:
    world = make_world(config={"probe_questions": 2, "probe_wait": 2})
    spec = parse_spec(world.signed_spec["doc"])

    def peers() -> dict:
        return world.plane.reports[-1]["peers"]["gate1"]

    # h2 signs a PR with its own key, for an agent with h1's spawn labels
    doc = {"type": "pr", "host": "h2", "agent": "answers/0#1", "pr": "x", "branch": "x",
           "head_sha": "a" * 40, "labels": {"lane": "answers", "slot": "answers/0", "host": "h1"}}
    world.plane.post("gate.gate1", {"kind": "pr", "signed": sign(OTHER, HOST_TAG, doc, OTHER_PUB)})
    # a PR that claims to be h1's, signed by a key nobody pinned: names nobody
    world.plane.post("gate.gate1", {"kind": "pr", "signed": sign(
        EVIL, HOST_TAG, {**doc, "host": "h1"}, EVIL_PUB)})
    world.run(1)
    assert peers()["hosts"]["h2"]["signals"] == ["assertion_forged"]
    assert peers()["hosts"]["h2"]["score"] > 0 and "h1" not in peers()["hosts"]
    assert peers()["unverified"] == {"h1": 1}
    [signal] = [e for e in world.inbox() if e.get("kind") == "peer_signal"]
    assert signal["host"] == "h2" and "another host's labels" in signal["what"]
    # an answer to a probe nobody asked: heat; a late answer to one that ran out: none
    world.announce("probe_answer", {"probe": "never-asked", "answers": {}})
    [late] = _ask(world, spec, ["answers/1#1"])
    world.run(4)
    world.announce("probe_answer", {"probe": late["probe"], "answers": {}}, slot="answers/1")
    world.run(1)
    assert peers()["hosts"]["h1"]["signals"] == ["send_denied"]
    assert not [e for e in world.inbox() if e.get("kind") == "peer_reputation"]
