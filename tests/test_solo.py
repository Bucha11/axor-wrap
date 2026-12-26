"""A single swarm is a program of one member, run in one process: its
workstreams go to the swarm's build lane, each head is reviewed by its review
lane, and the gate trains it into program/<id>."""
from __future__ import annotations

import copy
import json
import sys

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import program_run as pr
from axor_wrap.agents.solo import Solo
from tests.test_program_gate import PROGRAM, _commit, _git
from tests.test_program_run import _member_docs

LANES = {"build": {"replicas": {"claude": 1}}, "review": {"replicas": {"gpt": 1}}}
VARIANTS = {"claude": {"runtime": "claude-code", "provider": "anthropic"},
            "gpt": {"runtime": "codex", "provider": "openai"}}


def _solo_program() -> dict:
    body = copy.deepcopy(PROGRAM)
    body["workstreams"] = {
        "api": {"paths": ["server/**"], "gates": ["api"], "members": ["ada"]},
        "ui": {"paths": ["web/**"], "gates": ["ui"], "members": ["ada"]}}
    body["members"] = {"ada": {"operator": "ada", "workstreams": ["api", "ui"]}}
    body["ceiling"] = {**body["ceiling"], "cross_family_review": True}
    return body


@pytest.fixture
def solo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text("import sys; sys.exit(0)\n")
    for d in ("server", "web"):
        (repo / d).mkdir()
        (repo / d / "a").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    key = pr.sign_and_keep(ada, _solo_program(), 1)["doc"]["body"]["program"]["gateway"]["key"]

    def make(peers=True):
        docs = _member_docs(ada, "ada-swarm", key, lanes=LANES, variants=VARIANTS, peers={
            "program-auth": {"level": "L2", "public_key": key,
                             "receive_lanes": ["build", "review"]}} if peers else {})
        return Solo(ada, "auth", "ada-swarm", call=lambda m, p, b: docs, checkout=repo,
                    check=[sys.executable, "check.py"], start=lambda env: None)
    return make, repo


def test_only_a_program_nobody_else_was_ever_in_is_the_owner_s_own(solo):
    make, _ = solo
    s = make()
    assert s.host.own_peer == ""                     # not before its state is loaded
    s.service.load()
    s.own()
    assert s.host.own_peer == "program-auth"
    s.service.known.add("bob")                       # a member, until this version
    s.service.save()
    s = make()
    s.service.load()
    s.own()
    assert s.host.own_peer == ""
    s.service.known = {"ada"}
    s.peer = {**s.peer, "public_key": "00" * 32}     # another gateway under the name
    s.own()
    assert s.host.own_peer == ""


def test_words_of_a_run_that_read_outside_text_mark_the_next_attempt(solo):
    from types import SimpleNamespace

    make, _ = solo
    s = make()
    leg = SimpleNamespace(workstream="api", member="ada", status="done")
    s.service.pgw.legs["api"] = leg
    s.service.pgw.members["ada"] = SimpleNamespace(swarm="ada-swarm")
    s.service.refused["api"] = ["changes"]
    for author, reviewer, outside in ((False, False, False), (False, True, True),
                                      (True, False, True), (None, False, True)):
        said = {"digest": "git:" + "a" * 40, "claim": "pass",
                **({} if author is None else {"outside": author})}
        s.service.pending["api"] = {"result": said, "reviewer": "ada", "task": object()}
        s.service._client = lambda swarm, v=reviewer: SimpleNamespace(result=lambda t: (
            {"verdict": "changes", "claim": "pass", "why": "w", "outside": v},))
        assert len(s.service._reviews([])) == 1
        assert s.service._previous("api")["outside"] is outside


def test_a_swarm_whose_spec_takes_no_program_tasks_is_told_so(solo):
    make, _ = solo
    with pytest.raises(ValueError, match="peer program-auth"):
        make(peers=False)


def test_a_single_swarm_runs_its_program_build_lane_writes_review_lane_reviews(solo):
    make, repo = solo
    s = make()
    assert _git(repo, "rev-parse", "program/auth") == _git(repo, "rev-parse", "main")
    s.gateway.server.start()
    s.service.start()
    try:
        s.join()
        assert set(s.service.pgw.members) == {"ada"}
        s.service.step()
        inbox = s.gateway.inbox
        tasks = [inbox.take("build", f"build/{i}") for i in range(2)]
        assert all(t is not None for t in tasks) and inbox.take("review", "r") is None
        for key, item in tasks:
            ws = json.loads(item["text"])["workstream"]
            sha = _commit(repo, f"w-{ws}", {f"{'server' if ws == 'api' else 'web'}/on": "x"},
                          start="program/auth")
            inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        s.gateway.step()
        s.service.step()                     # heads in: each goes to review
        s.service.step()
        reviews = [inbox.take("review", f"review/{i}") for i in range(2)]
        assert all(r is not None for r in reviews), "reviews go to the review lane"
        assert inbox.take("build", "b") is None
        for key, _ in reviews:
            inbox.finish(key, {"digest": "git:x", "claim": "pass", "exit": 0})
        s.gateway.step()
        s.service.step()
        assert set(s.service.merged) == {"api", "ui"}
        assert {r["slot"] for r in s.service.reviews} == {"ada-swarm:review"}
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_piece_that_calls_what_is_still_being_made_waits_for_it(solo, monkeypatch):
    from types import SimpleNamespace

    from axor_core.federation.program_gateway import DONE, LIVE

    make, _ = solo
    s = make()
    service, tried, sent = s.service, [], []
    legs = {w: SimpleNamespace(workstream=w, member="ada", status=st, lease_until=9e9) for w, st in (("api", DONE), ("ui", LIVE))}
    ours, right = {"claim": "pass", "digest": "git:a"}, {"ui"}

    def train(leg, _result, _by):
        tried.append(leg.workstream)
        if leg.workstream in right:
            service.merged[leg.workstream] = "h"
            return []
        return [f"{leg.workstream}: exit 1"]

    monkeypatch.setattr(service, "_train", train)
    monkeypatch.setattr(service, "_back", lambda leg, why: sent.append((leg.workstream, why)))
    monkeypatch.setattr(service, "_ahead", lambda _items: None)
    monkeypatch.setattr(service, "_spent", lambda _ws: False)
    monkeypatch.setattr(service, "save", lambda: None)
    service.pgw = SimpleNamespace(program=SimpleNamespace(workstreams={}, feature="GitHub issue a/b#1"), legs=legs, members={}, expire=lambda **_k: [])
    service.trains["api"] = {"result": ours, "reviewed_by": []}
    for _ in range(3):
        service.step()
    assert tried == ["api"] and not sent                 # once, and then only when something came in
    legs["ui"].status, right = DONE, {"ui", "api"}
    service.trains["ui"] = {"result": ours, "reviewed_by": []}
    service.step()
    service.step()
    assert tried == ["api", "ui", "api"] and set(service.merged) == {"api", "ui"} and not sent and not service.trains

    service.merged.clear()
    tried.clear()
    right = set()
    service.trains.update({w: {"result": ours, "reviewed_by": []} for w in legs})
    service.step()                                       # nobody is left to wait for: both go back
    assert tried == ["api", "ui"] and sent == [("api", ["api: exit 1"]), ("ui", ["ui: exit 1"])] and not service.trains

    sent.clear()
    service.refused.clear()
    service.trains.update(api={"result": ours, "reviewed_by": []}, ui={"result": {"claim": "fail"}, "reviewed_by": []})
    service.step()                                       # the one it may need is made again: it waits on
    assert sent == [("ui", ["ui: exit 1"])] and set(service.trains) == {"api"}
    monkeypatch.setattr(service, "_spent", lambda _ws: True)
    service.step()                                       # that one is given up
    assert sent[1:] == [("api", ["api: exit 1"])] and not service.trains


def test_those_after_one_that_did_not_go_in_are_checked_ahead_again(solo, monkeypatch):
    from types import SimpleNamespace

    from axor_core.federation.program_gateway import DONE

    make, _ = solo
    service, ahead = make().service, []
    legs = {w: SimpleNamespace(workstream=w, member="ada", status=DONE, lease_until=9e9) for w in "abcd"}

    def train(leg, _result, _by):
        if leg.workstream == "b":
            return ["b: exit 1"]
        service.merged[leg.workstream] = "h"
        return []

    monkeypatch.setattr(service, "_train", train)
    monkeypatch.setattr(service, "_back", lambda *_a: None)
    monkeypatch.setattr(service, "_spent", lambda _ws: False)
    monkeypatch.setattr("axor_wrap.agents.limits.CHECKS", 4)
    monkeypatch.setattr(service, "_ahead", lambda items: ahead.append([ws for ws, _ in items]))
    monkeypatch.setattr(service, "save", lambda: None)
    service.pgw = SimpleNamespace(program=SimpleNamespace(workstreams={}, feature="GitHub issue a/b#1"), legs=legs,
                                  members={}, expire=lambda **_k: [])
    service.trains.update({w: {"result": {"claim": "pass"}, "reviewed_by": []} for w in legs})
    service.step()
    assert ahead == [["a", "b", "c", "d"], ["c", "d"]] and set(service.merged) == set("acd")


def test_an_author_that_changed_nothing_is_heard(solo):
    from types import SimpleNamespace

    make, _ = solo
    s = make()
    said = {"digest": "git:" + "a" * 40, "claim": "pass", "why": "A hook refused my command."}
    s.service.pgw.members["ada"] = SimpleNamespace(spec_digest="d")
    leg = SimpleNamespace(workstream="api", member="ada")
    reasons = ["no change was made"]
    s.service.gate = SimpleNamespace(train=lambda cs: [SimpleNamespace(
        cases=[], gates={}, merged=False, wrong=False, waits="", reasons=list(reasons))])
    assert s.service._train(leg, said) == [*reasons, "its agent said: A hook refused my command."]
    reasons = ["api: exit 1"]                        # the gate's own facts say it
    assert s.service._train(leg, said) == reasons


def test_a_refused_head_goes_back_with_the_gate_s_facts_until_the_attempts_run_out(solo):
    make, _ = solo
    s = make()
    facts = {"api": {"reached": False, "saw": "api: exit 1", "verdict": "belief_gap"}}
    s.service.heads["api"], s.service.refused["api"] = "a" * 40, ["api: exit 1"]
    s.service.facts["api"] = facts
    got = s.service._previous("api")
    assert got["head"] == "a" * 40 and got["gates"] == facts
    facts["api"]["verdict"] = "off_course"           # it lost its task: the next starts clean
    assert s.service._previous("api")["head"] == ""

    class Leg:
        workstream, member = "api", "ada"

    sent = []
    s.service.pgw.assign = lambda ws, **kw: sent.append(ws)
    for _ in range(6):
        s.service._back(Leg, ["api: exit 1"])
    assert sent == ["api"] * 4 and "stopped after" in s.service.refused["api"][-1]
    s.service.tries["api"] = 5
    s.service.save()
    again = make()
    again.service.load()
    assert again.service.tries == {"api": 5}         # a restart does not start the count again


def test_an_agent_s_question_stops_its_part_at_once_and_is_kept_whole(solo):
    make, _ = solo
    s, sent = make(), []
    s.service.pgw.assign = lambda ws, **kw: sent.append(ws)

    class Leg:
        workstream, member = "api", "ada"

    asked = "its agent's run failed: asks you: " + "Is the hyphen a typo? " * 40
    s.service._back(Leg, ["no change was made", asked])
    assert not sent and s.service._spent("api")
    assert s.service.refused["api"][1] == asked
    assert s.service.refused["api"][-1].startswith("stopped after 1 attempts: its agent asks you")


def test_a_start_with_another_feature_begins_anew_the_same_one_goes_on(solo):
    make, _ = solo
    s = make()
    s.service.merged["api"], s.service.tries["api"] = "a" * 40, 2
    s.service.save()
    same = make().service
    same.load()
    assert same.merged == {"api": "a" * 40} and not same.renewed
    text = s.service.state_path.read_text()
    s.service.state_path.write_text(text.replace('"SSO"', '"billing"'))
    other = make().service
    other.load()
    assert other.renewed and other.merged == other.tries == other.pgw.legs == {}


def test_an_agent_out_of_quota_spends_no_attempt_and_the_review_gets_the_real_head(solo):
    make, repo = solo
    s = make()
    now = [1_000_000_000_000.0]
    import time
    now[0] = time.time()
    s.service.clock = lambda: now[0]
    s.gateway.server.start()
    s.service.start()
    inbox = s.gateway.inbox

    def step():
        s.gateway.step()
        s.service.step()
    try:
        s.join()
        step()
        for i in range(2):
            key, item = inbox.take("build", f"b/{i}")
            if json.loads(item["text"])["workstream"] == "ui":
                inbox.finish(key, {"digest": "", "claim": "fail", "unavailable": True,
                                   "why": "claude-code was out of quota"})
            else:
                sha = _commit(repo, "w", {"server/on": "x"}, start="program/auth")
                inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        step()
        step()
        assert "out of quota" in s.service.refused["ui"][0] and s.service.tries == {}
        assert inbox.take("build", "b/3") is None            # not at once
        key, item = inbox.take("review", "r/0")
        assert json.loads(item["text"])["review"]["head"] == sha
        inbox.finish(key, {"digest": "", "claim": "fail", "verdict": "", "unavailable": True,
                           "why": "codex was out of quota"})
        step()
        assert inbox.take("review", "r/0") is None and s.service.pending.keys() == {"api"}
        now[0] += pr.RETRY_S + 1
        step()
        step()
        assert inbox.take("build", "b/4") is not None
        key, _ = inbox.take("review", "r/1")
        inbox.finish(key, {"digest": "", "claim": "pass", "verdict": "approve"})
        step()
        step()
        assert "api" in s.service.merged and s.service.tries == {}
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_question_asked_half_way_is_neither_reviewed_nor_merged(solo):
    make, repo = solo
    s = make()
    s.gateway.server.start()
    s.service.start()
    inbox = s.gateway.inbox
    try:
        s.join()
        s.gateway.step()
        s.service.step()
        while (got := inbox.take("build", "b/0")) and json.loads(got[1]["text"])["workstream"] != "api":
            pass
        sha = _commit(repo, "w", {"server/half": "x"}, start="program/auth")
        inbox.finish(got[0], {"digest": f"git:{sha}", "claim": "fail", "why": "asks you: Which database?"})
        for _ in range(3):
            s.gateway.step()
            s.service.step()
        assert inbox.take("review", "r/0") is None and "api" not in s.service.merged
        assert s.service.refused["api"][0] == "its agent's run failed: asks you: Which database?"
        assert s.service._spent("api")
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_restart_goes_on_with_tasks_running_and_results_not_read(solo):
    make, repo = solo
    s = make()
    s.gateway.server.start()
    s.service.start()
    try:
        s.join()
        s.service.step()
        a, b = (s.gateway.inbox.take("build", f"b/{i}") for i in range(2))
        sha = _commit(repo, "w", {"server/on": "x"}, start="program/auth")
        s.gateway.inbox.finish(a[0], {"digest": f"git:{sha}", "claim": "pass", "exit": 0})
        s.gateway.step()                         # answered, and nobody read it yet
    finally:
        s.service.stop()
        s.gateway.server.stop()
    again = make()
    again.gateway.server.start()
    again.service.start()
    try:
        assert again.service.load() == []
        again.join()
        again.service.step()
        ws = json.loads(a[1]["text"])["workstream"]
        assert again.service.heads == {ws: sha}
        assert again.gateway.inbox.take("build", "b/9")[0] == b[0]   # its agent is gone: again
        again.gateway.inbox.finish(b[0], {"digest": f"git:{sha}", "claim": "pass"})
        again.gateway.step()
        again.service.step()
        assert len(again.service.heads) == 2 and again.service.pgw.legs[ws].attempt == 1
    finally:
        again.service.stop()
        again.gateway.server.stop()


def test_a_head_that_went_in_though_its_agent_s_run_failed_is_told_of(solo):
    make, repo = solo
    s = make()
    s.gateway.server.start()
    s.service.start()
    try:
        s.join()
        s.service._needs_review = lambda: False
        s.service.step()
        inbox = s.gateway.inbox
        tasks = {json.loads(t["text"])["workstream"]: k for k, t in (inbox.take("build", f"b/{i}") for i in range(2))}
        for ws, where, claim in (("api", "server", "fail"), ("ui", "web", "pass")):
            sha = _commit(repo, f"w-{ws}", {f"{where}/on": "x"}, start="program/auth")
            inbox.finish(tasks[ws], {"digest": f"git:{sha}", "claim": claim, "exit": int(claim == "fail"), "why": "its review was refused"})
        s.gateway.step()
        s.service.step()
        assert set(s.service.merged) == {"api", "ui"} and s.service.unfinished == {"api": "its review was refused"}
    finally:
        s.service.stop()
        s.gateway.server.stop()
    again = make()
    again.service.load()
    assert again.service.unfinished == {"api": "its review was refused"}


def test_a_smaller_stretch_does_not_wait_for_agents_that_were_ended_here(solo):
    """The factory starts a program again with fewer agents: those before were this machine's."""
    from axor_wrap.agents.swarm_signer import _Attempt

    make, _ = solo
    s = make()
    now = s.signer.clock()
    s.signer.attempts["build/claude/2"] = _Attempt("build", "claude", "local", 1, live=False, until=now + 800)
    s.signer._save()
    s.host.stop_all()                            # its state says that none was left
    again = make()
    assert again.host.cleared and again.signer.attempts["build/claude/2"].until == 0
    again.signer.attempts["build/claude/2"].until = now + 800
    again.signer._save()
    again.host.cursor_path.write_text("torn")    # nobody can say what ran: the lease is waited for
    assert make().signer.attempts["build/claude/2"].until == now + 800


def test_a_workstream_starts_once_all_the_work_before_it_is_merged(solo):
    make, _ = solo
    ada = kk.load()
    body = _solo_program()
    first = next(g for g in body["route"]["gates"] if g["id"] == "api")
    ui = next(g for g in body["route"]["gates"] if g["id"] == "ui")
    ui["after"] = ["contract"]               # a gate no workstream owns: seen through
    body["route"]["gates"].insert(1, {**first, "id": "contract", "after": ["api"]})
    body["workstreams"]["db"] = {"paths": ["db/**"], "gates": ["api"], "members": ["ada"]}
    body["members"]["ada"]["workstreams"].append("db")
    pr.sign_and_keep(ada, body, 2)
    s = make()
    s.gateway.server.start()
    s.service.start()
    try:
        s.join()
        s.service.step()
        assert set(s.service.pgw.legs) == {"api", "db"}
        s.service.merged["api"] = "a" * 40   # db shares its gate and is still to merge
        s.service.step()
        assert "ui" not in s.service.pgw.legs
        s.service.merged["db"] = "b" * 40
        s.service.step()
        assert "ui" in s.service.pgw.legs
    finally:
        s.service.stop()
        s.gateway.server.stop()


def test_a_workstream_taken_out_and_put_back_is_new_work(solo):
    make, _ = solo
    ada = kk.load()
    s = make()
    s.service.merged.update(api="a" * 40, ui="b" * 40)
    s.service.save()
    body = _solo_program()
    del body["workstreams"]["api"]
    body["members"]["ada"]["workstreams"] = ["ui"]
    pr.sign_and_keep(ada, body, 2)
    without = make().service
    without.load()
    without.save()
    pr.sign_and_keep(ada, _solo_program(), 3)
    again = make().service
    again.load()
    assert again.merged == {"ui": "b" * 40}


def test_a_part_s_questions_reach_its_host_without_answers_and_a_misreading_its_reviewer(solo):
    make, repo = solo
    body = _solo_program()
    gate = next(g for g in body["route"]["gates"] if g["id"] == "api")
    gate["context"] = [{"q": "Is a blank name allowed?", "a": "no"}, {"q": "The limit?", "a": "10"}]
    gate["world"].append({"kind": "tests_pass", "args": {
        "path": "api", "check": f"{sys.executable} -c 'import os; assert os.path.exists(\"server/on\")'"}})
    pr.sign_and_keep(kk.load(), body, 2)
    s = make()
    s.gateway.server.start()
    s.service.start()
    inbox = s.gateway.inbox

    try:
        s.join()
        s.service.step()
        took = [inbox.take("build", f"b/{i}") for i in range(2)]
        key, item = next(t for t in took if json.loads(t[1]["text"])["workstream"] == "api")
        task = json.loads(item["text"])
        assert task["asks"] == ["Is a blank name allowed?", "The limit?"]
        assert "expected" not in item["text"].lower() and '"10"' not in item["text"]
        sha = _commit(repo, "w", {"server/off": "x"}, start="program/auth")
        probe = {"workstream": "api", "passes": True, "answers": {
            "Is a blank name allowed?": "Yes", "The limit?": "'10'.", "Asked before?": "x"}}
        inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "probe": probe})
        s.gateway.step()
        s.service.step()
        # its own check says no: the work goes back with what it misread, and no reviewer is asked
        assert "api" not in s.service.merged and inbox.take("review", "r") is None
        why = " ".join(s.service.refused["api"])
        assert "the owner's check" in why and "Answered: Yes. Expected: no" in why
        assert s.service.facts["api"]["api"]["misread"] == [
            "Is a blank name allowed? Answered: Yes. Expected: no"]
        assert s.service.report()["gates"]["api"]["misread"]
        key, item = inbox.take("build", "b/0")
        assert json.loads(item["text"])["previous"]["head"] == sha
        sha = _commit(repo, "w", {"server/on": "x"}, start="program/auth")
        inbox.finish(key, {"digest": f"git:{sha}", "claim": "pass", "probe": probe})
        s.gateway.step()
        s.service.step()
        s.service.step()
        key, item = inbox.take("review", "r")
        assert json.loads(item["text"])["review"]["expects"] == [
            "Is a blank name allowed? Expected: no (the author answered: Yes)",
            "The limit? Expected: 10"]
        inbox.finish(key, {"digest": "git:x", "claim": "pass", "verdict": "approve"})
        s.gateway.step()
        s.service.step()
        assert set(s.service.merged) == {"api"}
    finally:
        s.service.stop()
        s.gateway.server.stop()
