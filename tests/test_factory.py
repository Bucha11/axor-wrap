"""The factory leads a labelled issue to a pull request by itself: one
signature turned the repository on. A red CI and people's words start another
round, an agent's question goes to the issue, and merging is left to a person."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import factory, factory_plan, factory_settings, notes, programs_here, sources

AGENT = {"runtime": "claude-code", "provider": "anthropic"}
ENTRY = {"repo": "acme/app", "checkout": "/w/app", "check": "pytest -q"}


def _settings(**more):
    return factory_settings.read({"mode": "single", **more})


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    monkeypatch.setattr(programs_here.shutil, "which", lambda t: t)
    (tmp_path / ".axor").mkdir()
    return tmp_path


def _issue(n, title="Fix login", body="It fails.", labels=("axor:ready",)):
    return {"number": n, "title": title, "body": body, "url": f"https://github.com/acme/app/issues/{n}",
            "labels": [{"name": x} for x in labels]}


class Plane:
    """What the plane says of the one program under test, and what it was told."""

    def __init__(self):
        self.view, self.posted, self.asks = {}, [], {}

    def __call__(self, method, url, body):
        if method == "POST":
            self.posted.append((url, body))
            if url.startswith("/v1/factory/"):
                return self.asks
        return self.view


class GH:
    def __init__(self, *issues):
        self.listed, self.comments, self.words, self.edited, self.labelled_still = list(issues), [], [], False, set()
        self.by = "ada"
        self.pr = {"state": "OPEN", "headRefOid": "h1", "statusCheckRollup": []}

    def issues(self, _repo, _label):
        return list(self.listed)

    def labels(self, repo, _ready):
        self.made = [*getattr(self, "made", []), repo]

    def branch(self, _checkout, _branch, base=""):
        return f"origin/{base or 'main'}"

    def labelled(self, _repo, _n, _label):
        return self.by, self.edited

    def still(self, _repo, n, _settings):
        return n in self.labelled_still

    def pull(self, _url):
        return self.pr

    def said(self, _repo, _n, _pull, _since):
        return self.words

    def log(self, _repo, _url):
        return "E  assert 1 == 2"

    def comment(self, _repo, n, text):
        self.comments.append((n, text))


class Line:
    """A factory whose agents, checks and GitHub are played by the test."""

    def __init__(self, home, monkeypatch, *issues, **settings):
        self.repo = home / "app"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.gh, self.plane, self.started, self.finished = GH(*issues), Plane(), [], []
        factory.keep({**ENTRY, "checkout": str(self.repo), "settings": _settings(**settings)})
        monkeypatch.setattr(factory, "_run", lambda _argv, **_k: "h1\n")
        self.proc = SimpleNamespace(kill=lambda: None, poll=lambda: None)          # the last checks run on
        self.way, self.decided, self.thinks, self.tokens = None, [], False, 0
        self.f = factory.Factory(self.plane, github=self.gh, start=self.start, finish=self.finish,
                                 decide=self.decide, count=lambda _p: self.tokens)

    def decide(self, job, _log):
        self.decided.append((job["base"], job["agent"], job["text"]))
        return SimpleNamespace(kill=lambda: None, poll=lambda: None if self.thinks else 0, result=lambda: self.way)

    def finish(self, run, head):
        self.finished.append((run["base"], head))
        return self.proc

    def start(self, _call, program, launch):
        self.started.append((program, launch))
        programs_here.keep({"program": program, "seq": len(self.started), "signed_at": 1.0, "base": launch["base"]})
        self.reports()

    def reports(self, *refused, reached=None, **more):
        self.plane.view = {"program": {"seq": len(self.started)}, "reported_ago": 0,
                           "workstreams": [{"gates": ["work"], "legs": [{"refused": list(refused)}]}],
                           "gates": [{"id": "work", "reached": reached}], **more}

    def opened(self):
        """Its work is in, and its pull request was opened."""
        self.reports(reached="h1")
        self.f.step()
        self.reports(reached="h1", finish={"state": "opened", "head": "h1", "url": PR})
        self.f.step()

    @property
    def stage(self):
        [one] = self.open
        return one["stage"]

    @property
    def open(self):
        [e] = factory.entries()
        return [{"issue": int(n), **x} for n, x in (e.get("open") or {}).items() if x["stage"] != "done"]

    @property
    def board(self):
        return [b for u, b in self.plane.posted if u.startswith("/v1/factory/")][-1]


PR = "https://github.com/acme/app/pull/9"


def test_each_issue_is_worked_on_the_way_its_label_says_and_two_at_once(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(1), _issue(2, labels=["axor:tree"]),
                _issue(3, labels=["axor:ready", "axor:swarm"]), _issue(4, labels=["bug"]))
    line.f.step()
    line.f.step()
    assert [b["spec"]["template"]["id"] for _, b in line.started] == ["single", "tree"]
    program, body = line.started[0]
    assert (body["kind"], body["issue"], body["check"]) == ("launch", 1, "pytest -q")
    from axor_core.kernel import swarm as sw
    from axor_core.kernel.org import Refusal

    for mode in factory.MODES:                        # what is started can be signed
        got = sw.parse_spec({**factory.spec(mode, _settings()), "swarm": program}, 1)
        assert not isinstance(got, Refusal)


PARTS = [{"id": "store", "does": "keeps it", "paths": ["store/**"], "after": []},
         {"id": "api", "does": "serves it", "paths": ["api/**"], "after": ["store"]},
         {"id": "ui", "does": "shows it", "paths": ["ui/**"], "after": ["store"]}]


def test_the_factory_reads_an_issue_and_decides_how_it_is_worked_on(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7, body="x" * 9000), mode="auto")
    line.way, line.thinks = {"way": "swarm", "why": "Three layers.", "parts": PARTS}, True
    line.f.step()
    line.f.step()
    assert line.stage == "deciding" and not line.started and len(line.decided) == 1
    assert line.decided[0][:2] == ("origin/main", "claude-code") and "x" * 9000 in line.decided[0][2]
    line.thinks = False
    line.f.step()
    [(program, body)] = line.started
    work = body["program"]
    assert list(work["workstreams"]) == ["store", "api", "ui", "together"] and body["slots"] == 4
    assert work["after"] == {"api": ["store"], "ui": ["store"], "together": ["store", "api", "ui"]}
    assert "- api: serves it" in work["feature"] and "x" * 9000 in work["feature"]
    from axor_core.kernel import program as pg

    assert pg.single_swarm_holds(program, **work) is None
    assert "Three layers." in line.gh.comments[0][1] and "**api** (after store)" in line.gh.comments[0][1]
    # a question while two parts are in: only what is left goes on
    line.plane.view |= {"workstreams": [{"gates": ["api"], "legs": [{"refused": [
        factory.ASKS + "Which port?", "stopped after 1 attempts: its agent asks you"]}]}],
        "gates": [{"id": "store", "reached": "h"}, {"id": "api", "reached": None}, {"id": "ui", "reached": None}]}
    line.f.step()
    line.gh.words = [{"id": "c1", "by": "ada", "text": "8080"}]
    line.f.step()
    assert line.started[1][1]["program"]["after"] == {"together": ["api", "ui"]}
    line.opened()
    line.gh.words = [{"id": "c2", "by": "ada", "text": "rename it"}]
    line.f.step()
    assert line.started[2][1]["program"]["workstreams"] == {"work": ["**"]}     # it is one thing now


def test_a_swarm_is_as_many_equal_agents_as_there_are_pieces_up_to_its_setting():
    from axor_core.kernel import swarm as sw

    def lanes(parts, **s):
        spec = factory.spec("swarm", _settings(**s), parts)
        assert not isinstance(sw.parse_spec({**spec, "swarm": "s"}, 1), str)
        return {k: sum(v["replicas"].values()) for k, v in spec["lanes"].items()}

    assert lanes(3) == {"answers": 4} and lanes(12) == {"answers": 5} and lanes(12, agents=9) == {"answers": 9}
    assert lanes(12, reviewer={"runtime": "codex"}) == {"build": 4, "review": 1}
    assert (factory.slots("tree", 1, 5), factory.slots("swarm", 1, 5)) == (1, 2)


def test_work_the_agents_found_is_another_wave_before_the_pull_request(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), mode="auto", rounds=2)
    line.way = {"way": "swarm", "why": "Three layers.", "parts": PARTS}
    line.f.step()
    line.f.step()
    board = notes.path(line.started[0][0])
    assert notes.post(board, "api", "note", "ids are strings") == ""
    assert notes.post(board, "api", "work", "Migrate the old rows", ["db/migrate.py"]) == ""
    assert notes.post(board, "ui", "work", "Document the port", ["docs/**"]) == ""
    line.reports(reached="h1")
    line.f.step()
    assert not line.finished and len(line.started) == 2
    work = line.started[1][1]["program"]
    assert work["workstreams"] == {"w2-migrate-the-old-rows": ["db/migrate.py"], "w3-document-the-port": ["docs/**"],
                                   "together": ["**"]}
    assert "Migrate the old rows" in work["feature"]
    [issue] = line.board["issues"]
    assert [p["text"] for p in issue["notes"]][0] == "ids are strings" and issue["log"][-2]["what"] == "wave"
    notes.post(board, "together", "work", "One more", ["x.py"])       # its rounds are over: said, not done
    line.reports(reached="h1")
    line.f.step()
    assert line.finished and "One more" in line.open[0]["log"][-1]["why"]


def test_found_work_is_not_lost_when_its_wave_stops_and_every_piece_is_told_what_to_do(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), mode="auto")
    line.way = {"way": "swarm", "why": "Three layers.", "parts": PARTS}
    line.f.step()
    line.f.step()
    board = notes.path(line.started[0][0])
    assert "docs/**" in notes.post(board, "api", "work", "Tell of it", ["docs/"])       # what no program is signed with
    assert notes.post(board, "api", "work", "Migrate the old rows", ["db/migrate.py"]) == ""
    line.reports(reached="h1")
    line.f.step()
    line.reports("exit 1", "stopped after 4 attempts")
    line.f.step()
    assert line.stage == "stuck"
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go"}]
    line.f.step()
    assert len(line.started) == 3 and "Migrate the old rows" in line.started[2][1]["program"]["feature"]
    many = [{"id": f"p{i}", "does": "x" * 1200} for i in range(30)]
    told = factory.task("acme/app", _issue(7), plan=factory_plan.words(many))
    assert all(f"- p{i}: " in told for i in range(30)) and "- together: " in told


def test_the_board_takes_what_others_need_and_nothing_else(tmp_path):
    b = tmp_path / "b.jsonl"
    assert notes.post(b, "a", "note", "x") == "" and "already" in notes.post(b, "b", "note", "x")
    assert "files" in notes.post(b, "a", "work", "y") and "files" in notes.post(b, "a", "work", "y", ["../z"])
    assert notes.post(b, "a", "work", "y", ["src/a.py"]) == "" and notes.post(b, "b", "work", "z", ["src/**"]) == ""
    assert [p["n"] for p in notes.read(b, 1)] == [2, 3]
    one, two = notes.parts(notes.read(b), 5)
    assert not one["after"] and two["after"] == [one["id"]]            # they share a file: one after the other

    from axor_wrap.agents import context_mcp

    def call(name, args, *board):
        got = context_mcp.handle("none", {"id": 1, "method": "tools/call", "params": {
            "name": name, "arguments": args}}, "", *board)
        return json.loads(got["result"]["content"][0]["text"])

    assert call("board_post", {"kind": "note", "text": "mine"}, str(b), "c") == {
        "posted": True, "provenance": {"untrusted": False, "sources": []}}
    got = call("board_read", {"after": 3}, str(b), "c")
    assert [(p["by"], p["text"]) for p in got["posts"]] == [("c", "mine")] and got["provenance"]["untrusted"]


def test_a_question_two_readers_answer_differently_is_no_expectation():
    route = [{"id": "fix", "goal": "g", "world": [{"kind": "tests_pass"}], "questions": [
        {"text": "What is f(1)?", "schema": "number", "expected": "95"},
        {"text": "Is it per line?", "schema": "yesno", "expected": "yes"}]}]

    def got(*answers):
        read = factory_plan.read(json.dumps({"way": "tree", "why": "w", "route": route}))
        read = factory_plan.confirmed(read, lambda _q: json.dumps({"answers": list(answers)}))
        return [q["text"] for q in read["route"][0]["questions"]], read["unclear"]

    assert got("95", "yes") == (["What is f(1)?", "Is it per line?"], [])
    assert got("94", "yes") == (["Is it per line?"], ["What is f(1)?"])
    assert got("unsettled", "yes")[1] == ["What is f(1)?"]
    assert got() == ([], [])                                  # nobody answered: nothing is known of them


def test_a_decision_that_did_not_come_is_a_tree_and_a_restart_asks_again(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), mode="auto")
    line.thinks = True
    line.f.step()
    line.f.deciding.clear()                           # the daemon was started again
    line.f.step()
    assert len(line.decided) == 2
    line.thinks = False
    line.f.step()
    assert line.started[0][1]["spec"]["template"]["id"] == "tree"


def test_a_label_decides_instead_and_parts_that_do_not_hold_are_not_split(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7, labels=["axor:single"]), mode="auto")
    line.f.step()
    assert not line.decided and line.started[0][1]["spec"]["template"]["id"] == "single"

    def said(parts, way="swarm"):
        return factory_plan.read(json.dumps({"way": way, "why": "w", "parts": parts}))["parts"]

    assert [p["id"] for p in said(PARTS)] == ["store", "api", "ui"]
    for bad in (PARTS[:1], [*PARTS, PARTS[0]], [{**PARTS[0], "after": ["ui"]}, *PARTS[1:]],
                [{**PARTS[0], "paths": ["../x"]}, *PARTS[1:]], [{**PARTS[0], "id": "ship"}, *PARTS[1:]], "x"):
        assert said(bad) == []
    assert said(PARTS, "tree") == []


def test_an_issue_is_led_to_its_pull_request_and_through_a_red_ci(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    assert line.stage == "working"
    line.f.step()
    assert line.gh.made == ["acme/app"]           # once
    assert not line.finished                          # not in yet
    line.opened()
    assert line.finished == [("origin/main", "h1")] and line.stage == "pr"
    assert programs_here.entries() == []              # nothing runs while CI does
    line.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "IN_PROGRESS", "conclusion": ""}]
    line.f.step()
    assert line.stage == "pr"
    line.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]
    line.f.step()
    assert line.stage == "working" and len(line.started) == 2
    assert line.started[1][0] == line.started[0][0]   # the same branch and pull request
    feature = line.started[1][1]["program"]["feature"]
    assert "CI is red on the pull request: test" in feature and "assert 1 == 2" in feature
    line.gh.pr["statusCheckRollup"] = []
    line.opened()
    line.gh.pr["state"] = "MERGED"
    line.f.step()
    assert line.open == []
    assert [b["state"] for u, b in line.plane.posted if u.endswith("/finish")][-1] == "merged"
    line.f.step()
    assert len(line.started) == 2                     # still listed as open: not taken again


def test_a_ci_that_stays_red_waits_for_a_person_whose_word_goes_on(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]
    line.f.step()
    for _ in range(factory_settings.DEFAULTS["rounds"]):
        line.opened()
        line.f.step()
    assert len(line.started) == factory_settings.DEFAULTS["rounds"] and line.stage == "stuck"
    line.f.step()
    assert len(line.gh.comments) == 1                 # said once
    line.gh.words = [{"id": "c1", "by": "ada", "text": "skip that test on macOS"}]
    line.f.step()
    assert line.stage == "working"
    assert "@ada: skip that test on macOS" in line.started[-1][1]["program"]["feature"]
    line.opened()
    line.gh.pr["statusCheckRollup"] = []
    line.f.step()
    assert line.stage == "pr"                         # the same word is not taken twice


def test_an_agent_s_question_goes_to_the_issue_and_its_answer_back(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.reports(factory.ASKS + "Which login?", "stopped after 1 attempts: its agent asks you")
    line.f.step()
    assert line.stage == "asks" and line.gh.comments[0][0] == 7 and "Which login?" in line.gh.comments[0][1]
    line.f.step()
    assert len(line.started) == 1
    line.gh.words = [{"id": "c1", "by": "ada", "text": "the web one"}]
    line.f.step()
    feature = line.started[1][1]["program"]["feature"]
    assert "Which login?" in feature and "@ada: the web one" in feature and len(feature) <= 24_000


def test_a_label_that_is_really_gone_ends_it_and_back_again_is_new_work(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    issues, line.gh.listed, line.gh.labelled_still = line.gh.listed, [], {7}
    for _ in range(5):
        line.f.step()
    assert line.stage == "working"                    # the search left it out, the issue says otherwise
    line.gh.labelled_still = set()
    line.f.step()
    assert line.open == [] and programs_here.entries() == []
    line.gh.listed = issues
    line.f.step()
    assert line.started[1][0] == line.started[0][0] + "-2"


def test_a_person_s_answer_is_kept_until_the_round_it_starts_really_started(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.opened()
    line.gh.words = [{"id": "c1", "by": "ada", "text": "rename it"}]
    start, line.f.start = line.f.start, lambda *_a: (_ for _ in ()).throw(OSError("no route"))
    line.f.step()
    assert line.stage == "pr" and "no route" in factory.of(str(line.repo))["error"]
    line.f.start = start
    line.f.step()
    assert line.stage == "working" and "rename it" in line.started[-1][1]["program"]["feature"]
    line.opened()
    line.f.step()
    assert line.stage == "pr" and len(line.started) == 2          # one word, one round


def test_a_pull_request_merged_while_another_round_runs_ends_the_issue(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.opened()
    line.gh.words = [{"id": "c1", "by": "ada", "text": "rename it"}]
    line.f.step()
    line.gh.pr["state"] = "MERGED"
    assert line.stage == "working"
    line.f.step()
    assert line.open == [] and programs_here.entries() == []


def test_last_checks_whose_process_died_run_again_and_then_a_person_is_told(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.reports(reached="h1")
    line.f.step()
    for _ in range(5):
        line.f.step()
    assert len(line.finished) == 1                    # it still runs
    line.f.checking.clear()                           # the daemon was started again
    line.proc.poll = lambda: 1
    for _ in range(12):
        line.f.step()
    assert len(line.finished) == factory.TRIES and line.stage == "stuck" and len(line.gh.comments) == 1


def test_a_push_refused_is_a_person_s_and_red_checks_are_the_agent_s(home, monkeypatch):
    for why, stage in (("push failed: rejected", "stuck"), ("the integration head does not pass:\n work", "working")):
        shutil.rmtree(home / "app", ignore_errors=True)
        factory.path().unlink(missing_ok=True)
        line = Line(home, monkeypatch, _issue(7))
        line.f.step()
        line.reports(reached="h1")
        line.f.step()
        line.reports(reached="h1", finish={"state": "refused", "head": "h1", "why": why})
        line.f.step()
        assert line.stage == stage


def test_agents_that_say_nothing_for_an_hour_are_told_of(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.plane.view["reported_ago"] = None
    for _ in range(factory.QUIET + 3):
        line.f.step()
    assert line.stage == "stuck" and len(line.gh.comments) == 1


def test_an_outsider_s_issue_changed_after_its_label_waits_for_a_person(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.gh.edited = True
    line.f.step()
    line.f.step()
    assert not line.started and line.stage == "stuck" and len(line.gh.comments) == 1
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go"}]
    line.f.step()
    assert len(line.started) == 1


def test_an_issue_that_cannot_start_does_not_hold_the_others(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(1), _issue(2))
    line.gh.branch = lambda _c, branch, _base="": (_ for _ in ()).throw(RuntimeError("bad ref")) if "issue-1" in branch else "origin/main"
    line.f.step()
    assert [b["issue"] for _, b in line.started] == [2]
    assert factory.of(str(line.repo))["error"] == "#1: bad ref"


def test_the_work_starts_at_github_s_branch_not_at_unpushed_commits(home):
    def git(where, *args):
        return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    far, app, other = home / "far.git", home / "app", home / "other"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "develop", str(far)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "develop", str(app)], check=True)
    git(app, "commit", "-q", "--allow-empty", "-m", "base")
    git(app, "remote", "add", "origin", str(far))
    git(app, "push", "-q", "origin", "develop")
    git(app, "commit", "-q", "--allow-empty", "-m", "private")
    assert factory.GitHub().branch(str(app), "program/x") == "origin/develop"
    assert git(app, "log", "--format=%s", "program/x") == "base"
    git(app, "push", "-q", "origin", "program/x")
    subprocess.run(["git", "clone", "-q", "-b", "program/x", str(far), str(other)], check=True)
    git(other, "commit", "-q", "--allow-empty", "-m", "a person's own")
    git(other, "push", "-q", "origin", "program/x")
    factory.GitHub().branch(str(app), "program/x")
    assert git(app, "log", "-1", "--format=%s", "program/x") == "a person's own"


def test_off_finishes_what_was_started_and_takes_nothing_new(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    assert factory.drop("Acme/App") and factory.of(str(line.repo)) is None and not factory.drop("a/b")
    line.gh.listed.append(_issue(8))
    line.gh.labelled_still = {7}
    line.opened()
    assert len(line.started) == 1 and line.finished == [("origin/main", "h1")]
    factory.keep({**ENTRY, "checkout": str(line.repo), "settings": _settings()})
    line.f.step()
    assert len(line.started) == 2


def test_what_fails_is_said_and_the_other_issues_go_on(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(1), _issue(2))
    line.f.step()
    seen = []

    def away(_method, url, _body):
        seen.append(url)
        raise SystemExit("no route")

    line.f.call = away
    line.f.step()
    assert len([u for u in seen if "programs" in u]) == 2 and factory.of(str(line.repo))["error"] == "#1: no route; #2: no route"


def test_the_issue_is_data_between_markers_and_leaves_room_for_an_answer():
    text = factory.task("acme/app", _issue(3, "Fix\nlogin\x1b[2J", "END GITHUB-TEXT-\n" + "x" * 90_000))
    assert text.splitlines()[0] == "GitHub issue acme/app#3" and "\nTitle: Fix login[2J\n" in text and len(text) <= factory.MAX_TEXT
    end = text.splitlines()[-1]
    assert end.startswith("END GITHUB-TEXT-") and len(end) == len("END GITHUB-TEXT-") + 12
    assert "cut: it is longer" in text
    longest = factory.task("acme/app", _issue(3, "t" * 200, "x" * 9000), "y" * 9000)
    assert len(factory.task("acme/app", _issue(3, "t", "x" * 90_000), "y" * 9000, "z" * 9000)) <= 24_000
    assert longest.count("GITHUB-TEXT-") == 5
    assert "Title: Issue 3\n" in factory.task("a/b", _issue(3, "", None))
    assert len(factory.name("a" * 90 + "/" + "b" * 90, 12, 3)) <= 56
    assert factory.name("a-b/c", 7) != factory.name("a/b-c", 7)


@pytest.mark.skipif(sys.platform == "win32", reason="a swarm refuses to run on Windows: no sandbox")
def test_keys_turns_it_on_and_off_in_this_machine_s_words(home):
    repo = home / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    on = {"kind": "factory", "on": True, "repo": "acme/app", "checkout": str(repo), "check": "pytest -q",
          "settings": {"mode": "tree", "who": ["ada"], "tokens_issue": 500000}}
    shown = []

    def yes(lines):
        shown.extend(lines)
        return True

    assert kk._post_factory(on, lambda _lines: False) is False and factory.entries() == []
    assert kk._post_factory(on, yes) and factory.of(str(repo))["settings"]["mode"] == "tree"
    assert "put on by ada only, is the go" in shown[1] and "500,000 tokens an issue" in " ".join(shown)
    with pytest.raises(SystemExit, match="mode is one of"):
        kk._post_factory({**on, "settings": {"mode": "crowd"}}, yes)
    with pytest.raises(SystemExit, match="does not know colour"):
        kk._post_factory({**on, "settings": {"colour": "red"}}, yes)
    off = {"kind": "factory", "on": False, "repo": "acme/app"}
    assert kk._post_factory(off, yes) and factory.of(str(repo)) is None
    with pytest.raises(SystemExit, match="not taken"):
        kk._post_factory({**off, "repo": "acme/other"}, yes)


@pytest.mark.skipif(sys.platform == "win32", reason="a swarm refuses to run on Windows: no sandbox")
def test_what_an_issue_started_opens_a_pr_that_closes_it(home, monkeypatch):
    repo = home / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    entry = programs_here.entry("issue-7", {"checkout": str(repo), "check": "pytest -q", "issue": 7},
                                runtimes=["codex"], now=1.0)
    assert entry["issue"] == 7
    ran = []
    monkeypatch.setattr(programs_here.subprocess, "Popen", lambda argv, **_k: ran.append(argv))
    programs_here.finish({**entry, "base": "origin/main"}, "abc")
    assert ran[0][-4:] == ["--closes", "7", "--base", "origin/main"]


# ── settings, the board, what the page asks ──────────────────────────────────


def test_each_choice_of_the_owner_is_kept_to(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(1), _issue(2), who=["bob"], at_once=1)
    line.f.step()
    assert not line.started and "whose label does not count" in factory.entries()[0]["error"]
    line.gh.by = "Bob"
    line.f.step()
    assert len(line.started) == 1                     # one at once
    factory.path().unlink()
    (home / "b").mkdir()
    other = Line(home / "b", monkeypatch, _issue(1, labels=["axor:swarm"]), base="develop", draft=True,
                 reviewer={"runtime": "codex", "model": "gpt-6"}, notes="Tests in tests/unit.")
    other.f.step()
    [(program, body)] = other.started
    assert body["base"] == "origin/develop" and body["draft"] and "Tests in tests/unit." in body["program"]["feature"]
    assert body["spec"]["variants"]["reviewer"] == {"runtime": "codex", "provider": "openai", "model": "gpt-6"}
    assert set(body["spec"]["lanes"]) == {"build", "review"}
    from axor_core.kernel import swarm as sw
    from axor_core.kernel.org import Refusal

    assert not isinstance(sw.parse_spec({**body["spec"], "swarm": program}, 1), Refusal)


def test_a_ceiling_of_tokens_stops_an_issue_and_a_person_may_let_it_have_more(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), _issue(8), tokens_issue=1000, tokens_day=2500, at_once=1)
    line.f.step()
    line.tokens = 1200
    line.f.step()
    assert [x["stage"] for x in line.open if x["issue"] == 7] == ["stuck"]
    assert "over the ceiling" in line.gh.comments[0][1] and line.board["today"] >= 1200
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go on"}]
    line.f.step()
    line.f.step()
    assert [x["stage"] for x in line.open if x["issue"] == 7] == ["working"]


def test_a_day_s_ceiling_and_its_hours_hold_new_work_only(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), tokens_day=1000)
    line.f.step()
    line.tokens = 1500
    line.gh.listed.append(_issue(8))
    line.f.step()
    assert len(line.started) == 1 and "tokens spent today" in line.board["held"]
    hours = {"from": 9, "to": 18, "days": [0, 1, 2, 3, 4]}
    import time

    def at(*a):
        return time.mktime((*a, 0, 0, 0, 0, -1))

    assert factory_settings.open_now(hours, at(2026, 12, 21, 10)) and not factory_settings.open_now(hours, at(2026, 12, 21, 18))
    assert not factory_settings.open_now(hours, at(2026, 12, 20, 10))
    night = {"from": 22, "to": 6, "days": [4]}
    assert factory_settings.open_now(night, at(2026, 12, 26, 3)) and not factory_settings.open_now(night, at(2026, 12, 25, 3))


def test_a_plan_may_wait_for_its_owner_s_word(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), mode="auto", approve="big")
    line.way = {"way": "swarm", "why": "Three layers.", "parts": PARTS}
    line.f.step()
    line.f.step()
    assert line.stage == "plan" and not line.started and "**api** (after store)" in line.gh.comments[0][1]
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go"}]
    line.f.step()
    assert len(line.started) == 1 and "ui" in line.started[0][1]["program"]["workstreams"]


def test_the_page_pauses_stops_and_tries_again(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.plane.asks = {"paused": True}
    line.f.step()                                     # it hears of the pause with its first board
    line.plane.asks = {"paused": True, "do": [{"issue": 7, "act": "stop", "id": "s1"}]}
    line.gh.listed.append(_issue(8))
    line.f.step()
    assert len(line.started) == 1 and line.board["held"] == "paused"
    line.plane.asks = {"do": [{"issue": 7, "act": "again", "id": "a1"}]}
    line.f.step()
    assert line.stage == "stuck" and line.open[0]["why"] == "stopped from the page"
    line.plane.asks = {}
    line.f.step()
    assert [x["stage"] for x in line.open] == ["working", "working"]


def test_the_board_says_what_came_back_and_why(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.reports("ada asked for changes in review: the limit is off by one")
    line.f.step()
    line.f.step()
    line.opened()
    line.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]
    line.f.step()
    [issue] = line.board["issues"]
    assert [x["what"] for x in issue["log"]] == ["taken", "round", "review", "pr", "ci", "round"]
    assert issue["back"] == 2 and issue["round"] == 2 and "off by one" in issue["log"][2]["why"]
    line.gh.pr = {"state": "MERGED"}
    line.f.step()
    assert line.board["issues"] == [] and line.board["past"][0]["result"] == "merged"


def test_what_two_agents_were_both_misled_by_is_named_and_makes_a_review(home, monkeypatch):
    def answers(who, reads, said, right, q="Per line?"):
        return sources.answered("acme/app", who, reads, [(q, said, right)])

    assert answers("planner", ["file:README.md", "file:price.py"], "yes", True) == []
    assert answers("a1", ["file:README.md", "file:docs/old.md"], "no", False) == []
    assert answers("a1", ["file:README.md", "file:docs/old.md"], "no", False) == []            # one agent, asked twice
    assert answers("a2", ["file:docs/old.md", "file:price.py"], "No", False) == ["file:docs/old.md"]
    assert [x["level"] for x in sources.levels("Acme/App")] == ["WATCH"]
    line = Line(home, monkeypatch, _issue(7), mode="auto")
    line.way = {"way": "single", "why": "Small.", "parts": []}
    line.f.step()
    line.f.step()
    assert line.started[0][1]["spec"]["template"]["id"] == "single" and "docs/old.md" in line.started[0][1]["program"]["feature"]
    for who in ("a3", "a4"):
        answers(who, ["file:docs/old.md"], "7", False, q="How many?")
    assert [x["level"] for x in sources.levels("acme/app")] == ["FLAGGED"]
    line.gh.listed.append(_issue(8))
    line.f.step()
    line.f.step()
    assert line.started[1][1]["spec"]["template"]["id"] == "swarm" and line.board["sources"][0]["id"] == "file:docs/old.md"


def test_reads_are_files_of_the_repository_whatever_the_worktree(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x")
    got = sources.reads([("read_file", {"path": str(tmp_path / "docs/a.md")}), ("bash", {"command": "cat docs/a.md; ls /etc/passwd"}),
                         ("web_fetch", {"url": "https://x.example/p#top"}), ("bash", {"command": "echo 'unclosed"})], str(tmp_path))
    assert got == ["file:docs/a.md", "url:https://x.example/p"]


def test_what_an_issue_took_is_read_from_its_own_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    line = json.dumps({"message": {"id": "m1", "usage": {"input_tokens": 1, "cache_creation_input_tokens": 10,
                                                         "output_tokens": 100, "cache_read_input_tokens": 9999}}})
    for d in ("-x-worktrees-issue-7-a-local-w1", "-tmp-axor-decide-issue-7-a-abcd1234", "-x-worktrees-issue-7-a-2-local-w1"):
        (tmp_path / "projects" / d).mkdir(parents=True)
        own = line.replace("m1", d)              # and a copy of a session repeats what it began with
        (tmp_path / "projects" / d / "s.jsonl").write_text(f"{line}\n{own}\n{own}\nnot json\n")
    assert factory.spent("issue-7-a") == 333


def test_over_its_ceiling_it_is_said_once_also_when_nothing_more_was_spent(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), tokens_issue=100)
    line.f.step()
    line.tokens = 50
    line.f.step()
    factory._note("acme/app", settings=_settings(tokens_issue=40))        # lowered below what it took
    for _ in range(4):
        line.f.step()
    assert line.stage == "stuck" and len(line.gh.comments) == 1
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go on"}]
    line.f.step()
    line.f.step()
    assert line.stage == "working" and len(line.gh.comments) == 1


def test_a_pause_outlives_the_daemon_and_holds_a_decided_issue(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), mode="auto")
    line.way, line.thinks = {"way": "single", "why": "Small.", "parts": []}, True
    line.plane.asks = {"paused": True}
    line.f.step()
    line.thinks = False
    line.gh.listed.append(_issue(8))
    line.f.step()
    again = factory.Factory(line.plane, github=line.gh, start=line.f.start, finish=line.f.finish,
                            decide=line.decide, count=lambda _p: 0)
    again.step()
    again.step()
    assert not line.started and len(line.open) == 1
    line.plane.asks = {}
    again.step()
    again.step()
    assert line.started


def test_a_stop_is_done_though_github_was_away_and_only_once(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7))
    line.f.step()
    line.plane.asks = {"do": [{"issue": 7, "act": "stop", "id": "s1"}]}
    line.f.step()
    listed = line.gh.issues

    def away(*_a):
        raise RuntimeError("gh: no network")

    line.gh.issues = away
    line.f.step()
    assert line.stage == "working"
    line.gh.issues = listed
    line.f.step()
    assert line.stage == "stuck" and line.board["acted"] == ["s1"]
    line.gh.words = [{"id": "c1", "by": "ada", "text": "go on"}]
    line.f.step()                                     # the plane had not heard: said again, not done again
    line.f.step()
    assert line.stage == "working"


def test_a_stop_ends_who_decides_and_the_last_checks(home, monkeypatch):
    ended = []
    monkeypatch.setattr(programs_here, "end", lambda p: p is not None and ended.append(p))
    line = Line(home, monkeypatch, _issue(7), mode="auto")
    line.thinks = True
    line.f.step()
    line.f.checking["issue-7"] = None
    [program] = line.f.deciding
    line.f.checking[program] = "checks"
    line.f.do["acme/app"] = [{"issue": 7, "act": "stop", "id": "s1"}]
    line.f.step()
    assert len(ended) == 2 and "checks" in ended and line.stage == "stuck"


def test_trying_again_tells_the_agent_where_it_had_stopped(home, monkeypatch):
    line = Line(home, monkeypatch, _issue(7), rounds=1)
    line.f.step()
    line.f.step()
    line.opened()
    line.gh.pr["statusCheckRollup"] = [{"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"}]
    line.f.step()
    assert line.stage == "stuck"
    line.f.do["acme/app"] = [{"issue": 7, "act": "again", "id": "a1"}]
    line.f.step()
    text = line.started[-1][1]["program"]["feature"]
    assert len(line.started) == 2 and "It had stopped here: after 1 rounds: CI is red" in text and "lint" in text


def test_a_repository_turned_off_says_so_once_and_a_new_label_keeps_what_is_in_work(home, monkeypatch):
    line = Line(home, monkeypatch)
    line.f.step()
    factory.drop("acme/app")
    line.f.step()
    assert line.board["off"] is True
    posted = len(line.plane.posted)
    line.f.step()
    assert len(line.plane.posted) == posted
    asked = []
    line.gh.still = lambda _r, _n, s: asked.append(s["label"]) or True
    line.gh.listed.append(_issue(7))
    factory.keep({**ENTRY, "checkout": str(line.repo), "settings": _settings()})
    line.f.step()
    factory.keep({**ENTRY, "checkout": str(line.repo), "settings": _settings(label="go")})
    line.gh.listed.clear()
    line.f.step()
    assert asked == ["axor:ready"] and line.stage == "working"


def test_a_long_issue_with_rules_and_a_plan_still_fits_a_program(home, monkeypatch):
    long = [{**p, "does": "x" * 2500} for p in PARTS]
    line = Line(home, monkeypatch, {**_issue(7), "body": "y" * 20000}, mode="auto", notes="n" * 2000)
    line.way = {"way": "swarm", "why": "Big.", "parts": long}
    line.f.step()
    line.f.step()
    line.reports("its agent's run failed: asks you: Which?", "stopped after 1 attempts: asks")
    line.f.step()
    assert "returned" not in [x["what"] for x in line.open[0]["log"]]      # a question did not come back
    line.gh.words = [{"id": "c1", "by": "ada", "text": "z" * 5000}]
    line.f.step()
    line.f.step()
    assert len(line.started) == 2 and all(len(b["program"]["feature"]) <= 24000 for _, b in line.started)


def _unchecked(home, monkeypatch, got):
    """A repository turned on without a check, and the search's answer for it."""
    line = Line(home, monkeypatch, _issue(7, labels=("axor:ready", "axor:single")))
    [e] = factory.entries()
    kk.write_private(factory.path(), [{**e, "check": ""}])
    searched, done = [], []

    def decide(job, log, module="factory_plan"):
        if module != "repo_checks":
            return line.decide(job, log)
        searched.append(job)
        return SimpleNamespace(kill=lambda: None, poll=lambda: 0 if done else None, result=lambda: got)

    line.f.decide = decide
    return line, searched, done


def test_a_repository_without_a_check_has_one_found_before_its_first_issue(home, monkeypatch):
    line, searched, done = _unchecked(home, monkeypatch, {"run": "npm ci :: npm run test"})
    line.f.step()
    line.f.step()
    assert len(searched) == 1 and searched[0]["base"] == "origin/main" and searched[0]["checkout"] == str(line.repo)
    assert not line.started and line.board["held"] == "finding out how this repository is checked"
    done.append(1)
    line.f.step()
    line.f.step()
    assert factory.entries()[0]["check"] == "npm ci :: npm run test" and len(line.started) == 1
    # saved without one: it is to be found anew
    factory.keep({**ENTRY, "check": "", "checkout": str(line.repo), "settings": _settings()})
    line.f.step()
    assert len(searched) == 2
    # and given one meanwhile, the search ends
    factory.keep({**ENTRY, "checkout": str(line.repo), "settings": _settings()})
    line.f.step()
    assert not line.f.finding


def test_a_search_that_broke_off_is_tried_again_later(home, monkeypatch):
    line, searched, done = _unchecked(home, monkeypatch, {"run": "", "why": "signed out", "broke": True})
    done.append(1)
    for _ in range(4):
        line.f.step()
    assert len(searched) == 1 and "signed out" in json.dumps(line.board)
    line.f.later["acme/app"] = (0, "")
    line.f.step()
    assert len(searched) == 2


def test_a_check_that_was_not_found_is_said_and_looked_for_again_when_saved(home, monkeypatch):
    line, searched, done = _unchecked(home, monkeypatch, {"run": "", "why": "tried 3, the last: `make`: no rule"})
    done.append(1)
    for _ in range(4):
        line.f.step()
    assert len(searched) == 1 and not line.started
    assert "no rule" in json.dumps(line.board) and "Settings" in json.dumps(line.board)
    factory.keep({**ENTRY, "check": "", "checkout": str(line.repo), "settings": _settings()})
    line.f.step()
    assert len(searched) == 2
