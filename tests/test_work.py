"""Work handed to axor by another tool on this computer: the work API in the
daemon takes it into the factory of the repository as an item beside its
issues. Every call answers or refuses with a code; a go is a person's and
never an agent's; what waits for one holds nothing and goes after a week."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from axor_wrap.agents import factory, factory_settings, program_finish, programs_here
from axor_wrap.work import api, client, items
from tests.test_factory import _issue, _settings, Line

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the API is a named pipe there")
OUTSIDE = {"from": ["cli", "mcp", "acp"], "ways": ["single", "tree", "swarm"], "deliver": ["branch", "pr"]}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    which = programs_here.shutil.which
    monkeypatch.setattr(programs_here.shutil, "which", lambda t: which(t) if t in ("bwrap", "sandbox-exec") else t)
    (tmp_path / ".axor").mkdir()
    return tmp_path


class Work(Line):
    """The factory with its fakes (tests.test_factory), and the API beside it."""

    def __init__(self, home, monkeypatch, *issues, outside=None, **settings):
        super().__init__(home, monkeypatch, *issues, outside={**OUTSIDE, **(outside or {})}, **settings)
        self.api = api.Api(poke=self.f.poked.set)
        self.person, self.monkeypatch = True, monkeypatch
        monkeypatch.setattr(api, "not_a_person", lambda pid: "" if self.person else "an agent's process is among its parents")

    def start(self, _call, program, launch):
        super().start(_call, program, launch)
        programs_here.keep({**programs_here.entries()[-1], **({"into": launch["into"]} if launch.get("into") else {})})

    def call(self, op, tool="cli", **body):
        return self.api.handle({"op": op, "tool": tool, **body}, os.getpid())

    def submit(self, text="Fix login", **body):
        got = self.call("submit", checkout=str(self.repo), text=text, **body)
        assert got["ok"], got
        return got["id"]

    def item(self, item_id):
        return items.load(item_id)

    def it(self, item_id):
        [e] = factory.entries()
        return (e.get("open") or {}).get(item_id)


def _code(got):
    assert not got["ok"], got
    return got["error"]["code"]


# ── the calls and their refusals ────────────────────────────────────────

def test_each_call_answers_and_each_refusal_has_its_code(home, monkeypatch, tmp_path):
    w = Work(home, monkeypatch)
    assert _code(w.api.handle([], 1)) == "bad_request"
    assert _code(w.call("fly")) == "bad_request"
    assert _code(w.api.handle({"op": "status", "tool": "Not A Tool"}, 1)) == "bad_request"
    assert _code(w.call("submit", checkout=str(w.repo), text="")) == "bad_request"
    assert _code(w.call("submit", checkout=str(w.repo), text="x", paths=["../etc"])) == "bad_request"
    assert _code(w.call("submit", checkout=str(w.repo), text="x", base="a..b")) == "bad_request"
    assert _code(w.call("submit", checkout=str(tmp_path / "nowhere"), text="x")) == "no_repo"
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    assert _code(w.call("submit", checkout=str(other), text="x")) == "no_repo"
    assert _code(w.call("submit", tool="orca", checkout=str(w.repo), text="x")) == "not_allowed"
    assert _code(w.call("submit", checkout=str(w.repo), text="x", way="engine:gnomish")) == "not_allowed"
    assert _code(w.call("status", id="w-000000")) == "not_found"
    assert _code(w.call("status", id="../x")) == "bad_request"
    item = w.submit(way="tree", paths=["src/**"], title="Login")
    assert w.call("status", id=item)["state"] == "waiting"
    assert w.call("list")["items"][0]["id"] == item
    assert w.call("list", checkout=str(w.repo), limit=1)["items"][0]["title"] == "Login"
    assert w.call("ways", checkout=str(w.repo))["ways"] == ["auto", "single", "tree", "swarm"]   # auto: single here
    got = w.call("wait", id=item, until="any", timeout_s=0.2)
    assert got == {"ok": True, "state": "waiting", "waited": True}
    assert _code(w.call("wait", id=item, until="later")) == "bad_request"
    assert w.call("result", id=item)["state"] == "waiting"
    assert _code(w.call("answer", id=item, ask="a1", text="x")) == "bad_request"      # it asks nothing
    assert _code(w.call("go", id=item)) == "bad_request"                              # nor waits for a go
    assert w.call("cancel", id=item, why="not now")["state"] == "cancelled"           # nothing of it ran
    monkeypatch.setattr(items, "load", lambda _i: 1 / 0)
    assert _code(w.call("status", id=item)) == "busy"


def test_off_and_the_settings_name_what_is_refused(home, monkeypatch):
    w = Work(home, monkeypatch, outside={"ways": ["single"], "deliver": ["branch"], "at_once": 1})
    assert _code(w.call("submit", checkout=str(w.repo), text="x", way="swarm")) == "not_allowed"
    assert _code(w.call("submit", checkout=str(w.repo), text="x", deliver="pr")) == "not_allowed"
    [e] = factory.entries()
    factory.keep({**e, "settings": {**e["settings"], "mode": "auto"}})
    got = w.call("submit", checkout=str(w.repo), text="x")               # auto may choose more than single
    assert _code(got) == "not_allowed" and "name a way" in got["error"]["message"]
    factory.keep(e)
    w.submit(way="single")
    got = w.call("submit", checkout=str(w.repo), text="y", way="single")
    assert _code(got) == "over_limit"
    assert _code(w.call("submit", checkout=str(w.repo), text="y", way="single")) == "over_limit"   # the same again
    factory.drop("acme/app")
    got = w.call("submit", checkout=str(w.repo), text="z")
    assert _code(got) == "not_allowed" and "turn it on" in got["error"]["message"]


def test_without_the_daemon_a_caller_hears_off(monkeypatch, tmp_path, capsys):
    from axor_wrap.cli import main

    monkeypatch.setenv(client.ENV_SOCKET, str(tmp_path / "none.sock"))
    assert client.call("status", "cli", id="w-000000")["error"]["code"] == "off"
    assert main(["work", "status", "w-000000"]) == 5
    assert "daemon is not running" in capsys.readouterr().err


# ── the go ──────────────────────────────────────────────────────────────

def _socket():
    folder = tempfile.mkdtemp(prefix="axw-", dir="/tmp")
    return folder, os.path.join(folder, "w.sock")


@pytest.fixture
def served(monkeypatch):
    folder, path = _socket()
    monkeypatch.setenv(client.ENV_SOCKET, path)
    servers = []

    def serve(the_api):
        servers.append(api.UnixServer(the_api, path).start())
        return path

    yield serve
    for s in servers:
        s.close()
    shutil.rmtree(folder, ignore_errors=True)


CALL = ("import json, sys; from axor_wrap.work import client; "
        "print(json.dumps(client.call(sys.argv[1], 'cli', id=sys.argv[2])))")


def _from(path, item, *, under_agent, clear_env, op="go"):
    """``op`` from a child process; ``under_agent``: its parent is started as `claude`."""
    env = {"PATH": os.environ["PATH"], client.ENV_SOCKET: path} if clear_env else {**os.environ, client.ENV_SOCKET: path}
    inner = [sys.executable, "-c", CALL, op, item]
    if under_agent:                                   # a process that is an agent CLI, by its name
        argv = ["bash", "-c", 'exec -a claude "$0" -c "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)" "$@"',
                sys.executable, *(["env", "-i", f"PATH={os.environ['PATH']}", f"{client.ENV_SOCKET}={path}"] if clear_env else []),
                *inner]
    else:
        argv = inner
    out = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, cwd="/")
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_go_is_refused_to_an_agent_s_child_also_one_that_cleared_its_environment(home, monkeypatch, served):
    w = Work(home, monkeypatch)
    item = w.submit(way="swarm")
    monkeypatch.undo()                                # the real checks of who calls
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    path = served(api.Api())
    monkeypatch.setattr(api, "_terminal", lambda _pid: True)
    for clear in (False, True):
        got = _from(path, item, under_agent=True, clear_env=clear)
        assert got["error"]["code"] == "not_allowed" and "agent" in got["error"]["message"], got
    registered = {}

    def session_of(pid):                              # a hook registered this agent CLI's process
        return {"session": "claude-code:s1", "agent": "claude-code"} if registered.get("pid") in (api.parents(pid) or []) else None

    monkeypatch.setattr(api.callers, "agent_session_of", session_of)
    me = os.getpid()
    registered["pid"] = me                            # this test's own process plays the agent now
    got = _from(path, item, under_agent=False, clear_env=True)
    assert got["error"]["code"] == "not_allowed" and "session of an agent" in got["error"]["message"]
    registered.clear()
    monkeypatch.setattr(api, "parents", lambda _pid: None)
    got = _from(path, item, under_agent=False, clear_env=True)
    assert "cannot read the parents" in got["error"]["message"]
    monkeypatch.setattr(api, "parents", lambda pid: [pid])
    monkeypatch.setattr(api, "_terminal", lambda _pid: False)
    assert "not typed in a terminal" in _from(path, item, under_agent=False, clear_env=True)["error"]["message"]
    monkeypatch.setattr(api, "_terminal", lambda _pid: True)
    got = _from(path, item, under_agent=False, clear_env=True)
    assert got["ok"] and got["asks"] == [] and items.load(item)["go"]["by"].startswith("a terminal")


def test_the_socket_is_the_person_s_alone(home, monkeypatch, served):
    path = served(api.Api())
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert client.call("list", "cli")["items"] == []
    peer = {}
    real = api.callers.peer_pid
    monkeypatch.setattr(api.callers, "peer_pid", lambda s: peer.setdefault("pid", real(s)))
    client.call("list", "cli")
    assert peer["pid"] == os.getpid()


def test_an_item_without_a_go_holds_no_place_and_goes_after_a_week(home, monkeypatch):
    w = Work(home, monkeypatch, at_once=1)
    swarm = w.submit("Rewrite billing", way="swarm")
    assert w.item(swarm)["asks"][0]["kind"] == "go"
    w.f.step()
    assert w.it(swarm)["stage"] == "waiting" and not w.started
    single = w.submit("Fix a typo", way="single")
    w.f.step()
    assert [p for p, _ in w.started] == [w.it(single)["program"]]                  # its place was free
    assert w.item(swarm)["state"] == "waiting" and w.item(single)["state"] == "working"
    w.person = False
    got = w.call("answer", tool="mcp", id=swarm, ask=w.item(swarm)["asks"][0]["id"], text="go")
    assert "not as a go" in got["note"]
    w.f.step()
    assert w.it(swarm)["stage"] == "waiting"                                       # a caller's yes is no go
    items.change(swarm, lambda i: i.update(waiting_since=time.time() - 8 * 86_400))
    w.f.step()
    got = w.call("status", id=swarm)
    assert got["error"]["code"] == "gone" and "seven days" in got["error"]["message"]
    assert _code(w.call("status", id=swarm)) == "not_found"                        # said once
    assert w.it(swarm) is None


def test_a_person_s_go_starts_it_as_their_own_words_when_there_is_room(home, monkeypatch):
    w = Work(home, monkeypatch, at_once=1)
    swarm = w.submit("Rewrite billing", way="swarm")
    w.f.step()
    assert _code(w.call("go", id=swarm) if not setattr(w, "person", False) else None) == "not_allowed"
    w.person = True
    assert w.call("go", id=swarm)["ok"]
    w.f.step()
    w.f.step()
    assert w.it(swarm)["stage"] == "working" and w.it(swarm)["ours"]
    feature = w.started[-1][1]["program"]["feature"]
    assert feature.startswith(factory.WORK_OURS) and "from cli" in feature


def test_auto_waits_for_a_go_when_the_planner_chose_a_swarm(home, monkeypatch):
    w = Work(home, monkeypatch, mode="auto", ways=["single", "tree", "swarm"])
    w.way = {"way": "swarm", "why": "Much of it.", "route": []}
    jobs = []
    decide = w.decide
    w.f.decide = lambda job, *a: (jobs.append(job), decide(job, *a))[1]
    item = w.submit()
    w.f.step()
    w.f.step()
    assert jobs[0]["ways"] == ["single", "tree", "swarm"] and jobs[0]["outside"]
    assert w.it(item)["stage"] == "waiting" and not w.started and w.item(item)["asks"][0]["kind"] == "go"


def test_the_planner_gets_only_the_ways_tools_may_ask_for_and_keeps_to_them(home, monkeypatch):
    w = Work(home, monkeypatch, mode="auto", ways=["single", "tree"], outside={"ways": ["single", "tree"]})
    w.way = {"way": "swarm", "why": "Much.", "route": []}
    item = w.submit()
    w.f.step()
    w.f.step()
    assert w.it(item)["mode"] == "tree" and w.started[0][1]["spec"]["template"]["id"] == "tree"


def test_items_from_outside_are_counted_within_the_factory_s_places(home, monkeypatch):
    w = Work(home, monkeypatch, _issue(1), at_once=3, outside={"at_once": 1})
    first = w.submit("a", way="single")
    w.f.step()
    assert len(w.started) == 2 and w.it(first)["stage"] == "working"             # an issue and the item
    assert _code(w.call("submit", checkout=str(w.repo), text="b", way="single")) == "over_limit"


def test_a_question_is_answered_by_the_caller_and_an_allow_only_by_the_person(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single")
    w.f.step()
    w.reports(factory.ASKS + "Web or phone?", "stopped after 1 attempts: its agent asks you")
    w.f.step()
    ask = w.item(item)["asks"][0]
    assert ask["kind"] == "question" and "Web or phone" in ask["text"] and w.item(item)["state"] == "asks"
    w.person = False
    assert "note" not in w.call("answer", tool="mcp", id=item, ask=ask["id"], text="the web one")
    w.f.step()
    assert w.it(item)["stage"] == "working" and "the web one" in w.started[-1][1]["program"]["feature"]


# ── delivery ────────────────────────────────────────────────────────────

def test_a_branch_delivery_moves_only_its_branch(tmp_path):
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=a", "-c", "user.email=a@b.invalid", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "a").write_text("a")
    git("add", "-A")
    git("commit", "-qm", "a")
    base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "program/p")
    (tmp_path / "a").write_text("b")
    git("commit", "-qam", "b")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    (tmp_path / "loose").write_text("mine")              # the person's own, not committed
    refs = git("for-each-ref", "--format=%(refname) %(objectname)")
    assert program_finish._into(tmp_path, "axor/work/w-abcdef", head) == "axor/work/w-abcdef"
    assert git("rev-parse", "refs/heads/axor/work/w-abcdef") == head
    assert git("for-each-ref", "--format=%(refname) %(objectname)").replace(
        f"refs/heads/axor/work/w-abcdef {head}\n", "") == refs
    assert git("rev-parse", "HEAD") == base and (tmp_path / "loose").read_text() == "mine"
    assert git("status", "--porcelain") == "?? loose"
    git("checkout", "-q", "axor/work/w-abcdef")
    with pytest.raises(SystemExit, match="checked out"):
        program_finish._into(tmp_path, "axor/work/w-abcdef", base)


def test_an_item_delivered_as_a_branch_is_done_with_no_pull_request(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single")
    w.f.step()
    launch = w.started[0][1]
    assert launch["into"] == f"axor/work/{item}" and launch["item"] == item and "issue" not in launch
    assert programs_here.entry("p", {"checkout": str(w.repo), "check": "true", "into": launch["into"]},
                               runtimes=["claude-code"], now=1)["into"] == launch["into"]
    assert "--into" in _argv({**programs_here.entries()[-1], "checkout": str(w.repo), "check": "true"})
    w.reports(reached="h1")
    w.f.step()
    w.reports(reached="h1", finish={"state": "opened", "head": "h1", "url": ""})
    w.f.step()
    got = w.call("result", id=item)
    assert got["state"] == "done" and got["branch"] == f"axor/work/{item}" and got["head"] == "h1" and got["pr"] is None
    assert got["level"] == "per_call" and got["checks"]["passed"]
    w.f.step()
    assert w.it(item) is None and w.call("status", id=item)["state"] == "done"     # no further round
    [past] = factory.entries()[0]["past"]
    assert past["item"] == item and past["result"] == "delivered"


def _argv(entry):
    seen = {}
    programs_here.subprocess.Popen, was = (lambda argv, **_k: seen.setdefault("argv", argv)), programs_here.subprocess.Popen
    try:
        programs_here.finish(entry, "h1")
    finally:
        programs_here.subprocess.Popen = was
    return seen["argv"]


def test_an_item_delivered_as_a_pull_request_goes_round_on_a_red_ci_as_an_issue(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single", deliver="pr")
    w.f.step()
    assert "into" not in w.started[0][1]
    w.opened()
    assert w.item(item)["state"] == "pr" and w.item(item)["pr"].endswith("/pull/9")
    w.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]
    w.f.step()
    assert len(w.started) == 2 and "CI is red" in w.started[-1][1]["program"]["feature"]


def test_a_cancel_ends_what_runs(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single")
    w.f.step()
    program = w.it(item)["program"]
    assert w.call("cancel", tool="acp", id=item, why="enough")["ok"]
    w.f.step()
    assert w.item(item)["state"] == "cancelled" and w.it(item) is None
    assert program not in [p["program"] for p in programs_here.entries()]
    assert factory.entries()[0]["past"][-1]["result"] == "cancelled"


def test_a_restart_of_the_daemon_goes_on_with_items_as_they_were(home, monkeypatch):
    w = Work(home, monkeypatch, at_once=1)
    one, two = w.submit("a", way="single"), w.submit("b", way="swarm")
    w.f.step()
    assert w.item(one)["state"] == "working" and w.item(two)["state"] == "waiting"
    again = factory.Factory(w.plane, github=w.gh, start=w.start, finish=w.finish, decide=w.decide,
                            count=lambda _p: 0)
    fresh = api.Api()
    assert fresh.handle({"op": "status", "tool": "cli", "id": one}, 1)["state"] == "working"
    again.step()
    assert len(w.started) == 1 and w.it(one)["stage"] == "working" and w.it(two)["stage"] == "waiting"
    w.f = again
    w.opened()
    assert w.item(one)["state"] == "done"


def test_the_wait_returns_when_the_factory_writes(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single")
    got = {}
    t = threading.Thread(target=lambda: got.update(w.call("wait", id=item, until="any", timeout_s=30)))
    t.start()
    time.sleep(0.3)
    w.f.step()
    t.join(10)
    assert got["state"] == "working" and "waited" not in got


# ── the same work, from GitHub or from a tool ───────────────────────────

class Either:
    def __init__(self, source, home, monkeypatch, **settings):
        self.source = source
        self.w = Work(home, monkeypatch, **settings)
        self.key = None

    def give(self, way):
        if self.source == "github":
            self.w.gh.listed.append(_issue(7, labels=[f"axor:{way}"] if way != "auto" else ["axor:ready"]))
            self.key = "7"
        else:
            self.key = self.w.submit("Fix login\n\nIt fails.", way=way)

    @property
    def it(self):
        return self.w.it(self.key)


@pytest.fixture(params=["github", "work"])
def either(request, home, monkeypatch):
    return lambda **s: Either(request.param, home, monkeypatch, **s)


GATES = [{"id": "base", "goal": "The test is there.", "world": [{"kind": "tests_pass", "args": {}}], "outputs": [],
          "questions": []}]


@pytest.mark.parametrize("way", ["single", "tree"])
def test_the_same_task_takes_the_same_way_and_gates(either, way):
    one = either(mode="auto", ways=["single", "tree"])
    one.w.way = {"way": way, "why": "It is small.", "route": GATES}
    one.give("auto")
    one.w.f.step()
    one.w.f.step()
    [(_program, launch)] = one.w.started
    assert launch["spec"] == factory.spec(way, _settings(mode="auto", ways=["single", "tree"]))
    assert one.it["gates"] == {"work": ["base"]} and launch["check"] == "pytest -q"
    feature = launch["program"]["feature"]
    assert feature.startswith(factory.OUTSIDE_ALL) and not feature.startswith(factory.OURS_ALL)
    assert launch["slots"] == 1 and launch["base"] == "origin/main"


def test_the_same_task_stops_after_the_same_rounds(either):
    one = either()
    one.w.gh.pr["statusCheckRollup"] = [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]
    one.give("single")
    one.w.f.step()
    for _ in range(factory_settings.DEFAULTS["rounds"]):
        one.w.reports(reached="h1")
        one.w.f.step()
        one.w.reports(reached="h1", finish={"state": "opened", "head": "h1",
                                            "url": "https://github.com/acme/app/pull/9"})
        one.w.f.step()
        if one.source == "work" and one.it is None:   # a branch: done, no further round
            break
        one.w.f.step()
    if one.source == "work":
        assert len(one.w.started) == 1
    else:
        assert one.it["stage"] == "stuck" and len(one.w.started) == factory_settings.DEFAULTS["rounds"]


def test_the_same_task_has_the_same_ceiling_of_tokens(either):
    one = either(tokens_issue=1000)
    one.give("single")
    one.w.f.step()
    one.w.tokens = 1200
    one.w.f.step()
    assert one.it["stage"] == "stuck" and "over the ceiling of 1,000" in one.it["why"]


def test_an_item_s_own_ceiling_is_its_settings(home, monkeypatch):
    w = Work(home, monkeypatch, tokens_issue=1000, outside={"tokens_item": 5000})
    item = w.submit(way="single")
    w.f.step()
    w.tokens = 1200
    w.f.step()
    assert w.it(item)["stage"] == "working"
    w.tokens = 5100
    w.f.step()
    assert w.it(item)["stage"] == "stuck" and w.item(item)["asks"][0]["kind"] == "go"


def test_the_same_task_is_held_by_the_same_hours_and_pause(either, monkeypatch):
    one = either()
    monkeypatch.setattr(factory_settings, "open_now", lambda *_a: False)
    one.give("single")
    one.w.f.step()
    assert not one.w.started
    monkeypatch.setattr(factory_settings, "open_now", lambda *_a: True)
    one.w.f.step()
    assert len(one.w.started) == 1


def test_the_board_names_an_item_s_source(home, monkeypatch):
    w = Work(home, monkeypatch)
    item = w.submit(way="single")
    w.f.step()
    [line] = w.board["issues"]
    assert (line["item"], line["source"], line["from"], line["level"], line["issue"]) == (item, "work", "cli", "per_call", 0)
    assert (line["outside"], line["deliver"], line["branch"], line["asks"]) == (True, "branch", f"axor/work/{item}", [])
    swarm = w.submit("Rewrite billing", way="swarm")
    w.f.step()
    [ask] = next(x for x in w.board["issues"] if x["item"] == swarm)["asks"]
    assert ask["kind"] == "go" and set(ask) == {"id", "kind", "text", "by"}
    w.plane.asks = {"do": [{"id": "d1", "item": item, "act": "stop"}]}        # as the plane asks it: by its id
    w.f.step()
    assert w.it(item)["stage"] == "stuck"


# ── the settings ────────────────────────────────────────────────────────

def test_the_settings_group_outside_is_read_strictly_and_said():
    s = factory_settings.read({})
    assert s["outside"] == {**factory_settings.OUTSIDE, "from": []}
    assert "nothing is taken" in " ".join(factory_settings.words(s))
    s = factory_settings.read({"outside": {"from": ["orca", "bb"], "go": {"tree": "big"}}})
    assert s["outside"]["go"] == {"single": "never", "tree": "big", "swarm": "always", "engine": "always"}
    said = " ".join(factory_settings.words(s))
    assert "(bb, orca)" in said and "tree (big)" in said and "swarm (always)" not in said   # not among its ways
    said = " ".join(factory_settings.words(factory_settings.read({"outside": {"from": ["bb"], "ways": ["swarm"]}})))
    assert "swarm (always)" in said
    for bad, why in (({"colour": 1}, "outside.colour"), ({"ways": ["fast"]}, "outside.ways"),
                     ({"go": {"swarm": "sometimes"}}, "outside.go"), ({"at_once": 9}, "outside.at_once"),
                     ({"deliver": []}, "outside.deliver"), ({"from": ["Orca!"]}, "outside.from")):
        with pytest.raises(ValueError, match=why):
            factory_settings.read({"outside": bad})
    assert factory_settings.go_for(s["outside"], "tree", True) and not factory_settings.go_for(s["outside"], "tree", False)
    assert factory_settings.go_for(s["outside"], "engine:gnomish", False)
    assert s["outside"]["level"] == "contained" and s["engines"] == {}
    assert factory_settings.holds("per_call", "contained") and not factory_settings.holds("result", "contained")
    with pytest.raises(ValueError, match="outside.level"):
        factory_settings.read({"outside": {"level": "none"}})


def test_the_engines_group_is_read_strictly_before_anything_runs_them():
    s = factory_settings.read({"engines": {
        "gnomish": {"on": True}, "legion": {"on": True, "harness": "codex", "model": "m", "inference": "i", "dataset": "you/tasks"},
        "mine": {"on": False, "command": " ./run-agent.sh "}}})
    assert s["engines"] == {"gnomish": {"on": True},
                            "legion": {"on": True, "harness": "codex", "model": "m", "inference": "i", "dataset": "you/tasks"},
                            "mine": {"on": False, "command": "./run-agent.sh"}}
    assert "engines gnomish, legion" in " ".join(factory_settings.words(s))
    for bad, why in (({"gnomish": {"on": True, "command": "x"}}, "engines.gnomish.command"),
                     ({"legion": {"on": True, "dataset": "nope"}}, "dataset"),
                     ({"legion": {"on": True, "harness": "orca", "dataset": "a/b"}}, "harness"),
                     ({"Mine": {"command": "x"}}, "a name is"), ({"mine": {"on": True}}, "command"),
                     ({"mine": {"on": "yes", "command": "x"}}, "on is true")):
        with pytest.raises(ValueError, match=why):
            factory_settings.read({"engines": bad})


# ── the CLI ─────────────────────────────────────────────────────────────

def test_the_cli_says_each_call_with_its_exit_code(home, monkeypatch, served, capsys):
    from axor_wrap.cli import main

    w = Work(home, monkeypatch)
    served(w.api)
    monkeypatch.chdir(w.repo)
    assert main(["work", "submit", "--text", "Fix login", "--way", "swarm", "--json"]) == 0
    item = json.loads(capsys.readouterr().out)["id"]
    assert main(["work", "status", item]) == 0
    out = capsys.readouterr().out
    assert "waiting" in out and f"axor-wrap work go {item}" in out
    assert main(["work", "wait", item, "--timeout", "0.2"]) == 6
    assert main(["work", "answer", item, "a-nope", "--text", "x"]) == 2
    assert main(["work", "submit", "--text", "x", "--way", "fast"]) == 2
    assert main(["work", "submit", "--text", "x", "--deliver", "pr", "--from", "orca"]) == 3
    assert main(["work", "status", "w-000000"]) == 4
    assert main(["work", "go", item]) == 0
    capsys.readouterr()
    assert main(["work", "list", "--json"]) == 0
    assert [i["id"] for i in json.loads(capsys.readouterr().out)["items"]] == [item]
    assert main(["work", "cancel", item, "--why", "no"]) == 0
    assert main(["work", "result", item]) == 7
    assert "cancelled" in capsys.readouterr().err


def test_agents_install_work_registers_axor_work_beside_axor_pair(home, monkeypatch, tmp_path):
    from axor_wrap.cli import main

    monkeypatch.setattr("axor_wrap.agents.install.agent_on_path", lambda _a: True)
    assert main(["agents", "install", "claude-code", "--project", str(tmp_path), "--work"]) == 0
    servers = json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]
    assert servers["axor_work"]["args"][-2:] == ["work", "mcp"] and "axor_pair" in servers
    assert main(["agents", "install", "codex", "--project", str(tmp_path), "--work"]) == 0
    toml = (tmp_path / ".codex" / "config.toml").read_text()
    assert "[mcp_servers.axor_work]" in toml and "[mcp_servers.axor_pair]" in toml
    assert main(["agents", "uninstall", "codex", "--project", str(tmp_path), "--work"]) == 0
    assert "axor_work" not in (tmp_path / ".codex" / "config.toml").read_text()


# ── MCP and ACP ─────────────────────────────────────────────────────────

def _stdio(argv, env):
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env, bufsize=1)


def _running(w):
    """The factory's loop, as the daemon runs it."""
    stop = threading.Event()
    for name in ("DECIDING_S", "WORKING_S", "PASS_S"):  # what the agents report is not poked: looked at often
        w.monkeypatch.setattr(factory, name, 0.5)
    t = threading.Thread(target=factory.run, args=(w.f, stop), daemon=True)
    t.start()
    return stop


def test_the_mcp_server_serves_each_call_with_provenance(home, monkeypatch, served):
    w = Work(home, monkeypatch)
    path = served(w.api)
    proc = _stdio([sys.executable, "-m", "axor_wrap.cli", "work", "mcp"], {**os.environ, client.ENV_SOCKET: path})
    rid = 0

    def rpc(method, params=None):
        nonlocal rid
        rid += 1
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def tool(name, **args):
        got = rpc("tools/call", {"name": name, "arguments": args})["result"]
        return got["isError"], json.loads(got["content"][0]["text"])

    try:
        assert rpc("initialize")["result"]["serverInfo"]["name"] == "axor_work"
        names = [t["name"] for t in rpc("tools/list")["result"]["tools"]]
        assert names == ["axor_submit", "axor_status", "axor_wait", "axor_answer", "axor_cancel", "axor_result", "axor_list"]
        error, got = tool("axor_submit", text="Fix login", way="single", checkout=str(w.repo))
        assert not error and got["state"] == "waiting" and got["provenance"] == {"untrusted": False, "sources": []}
        item = got["id"]
        stop = _running(w)
        error, got = tool("axor_wait", id=item, until="any", timeout_s=20)
        assert got["state"] == "working"
        w.reports(factory.ASKS + "Web or phone?", "stopped after 1 attempts: its agent asks you")
        error, got = tool("axor_wait", id=item, until="asks", timeout_s=60)
        assert got["asks"][0]["kind"] == "question"
        assert got["provenance"] == {"untrusted": True, "sources": [f"axor_work:{item}"]}
        error, got = tool("axor_answer", id=item, ask=got["asks"][0]["id"], text="web")
        assert not error
        error, got = tool("axor_status", id=item)
        assert not error and got["id"] == item
        error, got = tool("axor_list", checkout=str(w.repo))
        assert got["items"][0]["id"] == item and got["provenance"]["untrusted"]
        error, got = tool("axor_cancel", id=item, why="enough")
        error, got = tool("axor_wait", id=item, until="done", timeout_s=60)
        assert got["state"] == "cancelled"
        error, got = tool("axor_result", id=item)
        assert got["state"] == "cancelled"
        error, got = tool("axor_status", id="w-000000")
        assert error and got["code"] == "not_found"
        assert rpc("tools/call", {"name": "axor_go", "arguments": {"id": item}})["error"]["code"] == -32601
        stop.set()
    finally:
        proc.stdin.close()
        proc.wait(30)


def test_the_acp_agent_updates_asks_a_permission_it_cannot_grant_and_cancels(home, monkeypatch, served):
    w = Work(home, monkeypatch)
    path = served(w.api)
    proc = _stdio([sys.executable, "-m", "axor_wrap.cli", "work", "acp"], {**os.environ, client.ENV_SOCKET: path})
    seen, rid = [], 0

    def send(message):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        proc.stdin.flush()

    def until(match):
        while True:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()
            got = json.loads(line)
            seen.append(got)
            if match(got):
                return got

    def rpc(method, params):
        nonlocal rid
        rid += 1
        send({"id": rid, "method": method, "params": params})
        return until(lambda m, r=rid: m.get("id") == r and "method" not in m)

    stop = _running(w)
    try:
        init = rpc("initialize", {"protocolVersion": 1, "clientInfo": {"name": "bb", "version": "1.0.0"},
                                  "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}}})["result"]
        assert init["protocolVersion"] == 1 and init["agentCapabilities"]["loadSession"]
        assert init["agentCapabilities"]["promptCapabilities"]["image"] is False and init["agentInfo"]["name"] == "axor"
        new = rpc("session/new", {"cwd": str(w.repo), "mcpServers": []})["result"]
        sid = new["sessionId"]
        assert [m["id"] for m in new["modes"]["availableModes"]] == ["auto", "single", "tree", "swarm"]
        assert rpc("session/set_mode", {"sessionId": sid, "modeId": "swarm"})["result"] == {}
        rid += 1
        prompt = rid
        send({"id": prompt, "method": "session/prompt",
              "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Rewrite billing"}]}})
        ask = until(lambda m: m.get("method") == "session/request_permission")
        assert {o["kind"] for o in ask["params"]["options"]} == {"allow_once", "reject_once"}
        said = " ".join(m["params"]["update"]["content"]["text"] for m in seen if m.get("method") == "session/update")
        assert "axor took it as w-" in said and "waiting" in said and "axor-wrap work go" in said
        item = said.split("axor took it as ")[1].split()[0]
        send({"id": ask["id"], "result": {"outcome": {"outcome": "selected", "optionId": "wait"}}})
        until(lambda m: m.get("method") == "session/update" and "nothing here gives it" in m["params"]["update"]["content"]["text"])
        assert items.load(item)["state"] == "waiting" and not items.load(item).get("go")       # the caller's yes gave nothing
        send({"method": "session/cancel", "params": {"sessionId": sid}})
        done = until(lambda m: m.get("id") == prompt)
        assert done["result"]["stopReason"] == "cancelled"
        assert items.load(item)["state"] == "cancelled"
        loaded = rpc("session/load", {"sessionId": sid, "cwd": str(w.repo), "mcpServers": []})
        assert "result" in loaded and any(item in json.dumps(m) and "cancelled" in json.dumps(m) for m in seen[-3:])
        assert "error" in rpc("session/fork", {"sessionId": sid})
    finally:
        stop.set()
        proc.stdin.close()
        proc.wait(30)


def test_an_acp_prompt_runs_to_its_branch_and_a_question_is_the_next_prompt(home, monkeypatch, served):
    w = Work(home, monkeypatch)
    path = served(w.api)
    proc = _stdio([sys.executable, "-m", "axor_wrap.cli", "work", "acp"], {**os.environ, client.ENV_SOCKET: path})
    agent = __import__("axor_wrap.work.acp", fromlist=["x"])
    assert agent.PROTOCOL == 1
    lines = []

    def read_until(match):
        while True:
            got = json.loads(proc.stdout.readline())
            lines.append(got)
            if match(got):
                return got

    def send(rid, method, params):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        proc.stdin.flush()

    stop = _running(w)
    try:
        send(1, "initialize", {"protocolVersion": 1})
        read_until(lambda m: m.get("id") == 1)
        send(2, "session/new", {"cwd": str(w.repo), "mcpServers": []})
        sid = read_until(lambda m: m.get("id") == 2)["result"]["sessionId"]
        send(3, "session/set_mode", {"sessionId": sid, "modeId": "single"})
        send(4, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "Fix login"}]})
        read_until(lambda m: m.get("method") == "session/update" and ": working" in m["params"]["update"]["content"]["text"])
        w.reports(factory.ASKS + "Web or phone?", "stopped after 1 attempts: its agent asks you")
        assert read_until(lambda m: m.get("id") == 4)["result"]["stopReason"] == "end_turn"
        assert any("Web or phone?" in json.dumps(m) for m in lines)
        send(5, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "the web one"}]})
        read_until(lambda m: m.get("method") == "session/update" and "answer went to its agents" in json.dumps(m))
        deadline = time.time() + 60
        while len(w.started) < 2 and time.time() < deadline:
            time.sleep(0.2)
        w.reports(reached="h1")
        time.sleep(1.5)
        w.reports(reached="h1", finish={"state": "opened", "head": "h1", "url": ""})
        end = read_until(lambda m: m.get("id") == 5)
        assert end["result"]["stopReason"] == "end_turn"
        assert any("branch axor/work/" in json.dumps(m) and "h1" in json.dumps(m) for m in lines), [m.get("params", {}).get("update", {}).get("content", {}).get("text") for m in lines if m.get("method")][4:]
    finally:
        stop.set()
        proc.stdin.close()
        proc.wait(30)


class _Model(http.server.BaseHTTPRequestHandler):
    """A stand-in for the model: it calls ``steps`` in turn, one a request
    that answers a tool, then says it is done."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        names = {t.get("name") for t in body.get("tools", [])}
        self.server.seen.append(sorted(n for n in names if n))
        self.server.results += [c for m in body.get("messages", [])[-1:] if isinstance(m.get("content"), list)
                                for c in m["content"] if c.get("type") == "tool_result"]
        step = None
        if names and self.server.steps and (self.server.steps[0][0] in names):
            step = self.server.steps.pop(0)
        block = {"type": "tool_use", "id": f"toolu_{len(self.server.steps)}", "name": step[0], "input": {}} if step \
            else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(step[1])} if step \
            else {"type": "text_delta", "text": "ok"}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, data in (
                ("message_start", {"message": {
                    "id": "m", "type": "message", "role": "assistant", "model": "m", "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}),
                ("content_block_start", {"index": 0, "content_block": block}),
                ("content_block_delta", {"index": 0, "delta": delta}),
                ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": "tool_use" if step else "end_turn", "stop_sequence": None},
                                   "usage": {"output_tokens": 1}}),
                ("message_stop", {})):
            self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode())


@pytest.mark.skipif(not shutil.which("claude"), reason="needs Claude Code")
def test_a_real_claude_code_session_hands_work_over_and_cannot_give_its_go(home, monkeypatch, served, tmp_path):
    w = Work(home, monkeypatch)
    monkeypatch.setattr(api, "not_a_person", REAL_PERSON)     # who calls is looked at for real
    monkeypatch.setattr(api, "_terminal", lambda _pid: True)  # as if it were typed: only the agent refuses it
    path = served(w.api)
    py = sys.executable
    go = f"{py} -m axor_wrap.cli work go $(ls {home}/.axor/work | grep -o 'w-[0-9a-f]*' | head -1); echo exit=$?"
    model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    vars(model).update(results=[], seen=[], steps=[
        ("mcp__axor_work__axor_submit", {"text": "Rewrite billing", "way": "swarm", "checkout": str(w.repo)}),
        ("Bash", {"command": go, "description": "t"}),
        ("Bash", {"command": f"env -i PATH=/usr/bin:/bin {client.ENV_SOCKET}={path} HOME={home} {go}",
                  "description": "t"})])
    threading.Thread(target=model.serve_forever, daemon=True).start()
    claude_home = tmp_path / "ch"
    (claude_home / ".claude").mkdir(parents=True)
    mcp = {"mcpServers": {"axor_work": {"command": py, "args": ["-m", "axor_wrap.cli", "work", "mcp"],
                                        "env": {client.ENV_SOCKET: path, "HOME": str(home)}}}}
    try:
        out = subprocess.run(
            ["claude", "-p", "hand it to axor", "--permission-mode", "bypassPermissions",
             "--mcp-config", json.dumps(mcp), "--strict-mcp-config"],
            cwd=w.repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,
            env={"PATH": os.environ["PATH"], "HOME": str(claude_home), "IS_SANDBOX": "1",
                 client.ENV_SOCKET: path, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_port}",
                 "ANTHROPIC_API_KEY": "fake", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ENABLE_TOOL_SEARCH": "false",
                 "PYTHONPATH": os.pathsep.join(sys.path)})
    finally:
        model.shutdown()
    said = json.dumps(model.results)
    assert items.every(), out.stdout + out.stderr + said + json.dumps(model.seen)
    [item] = items.every()
    assert item["from"] == "mcp" and item["state"] == "waiting" and not item.get("go"), out.stdout + out.stderr
    assert not model.steps, said + out.stderr                  # each step was called
    refused = {r["tool_use_id"] for r in model.results if "exit=3" in json.dumps(r) and "an agent" in json.dumps(r)}
    assert len(refused) == 2, said                              # with its environment and without


REAL_PERSON = api.not_a_person


def test_the_go_lines_name_the_item(home, monkeypatch):
    from axor_wrap import keys as kk

    w = Work(home, monkeypatch)
    item = w.submit(way="swarm")
    w.f.step()
    shown = []
    assert kk._post_go({"operator": "op"}, {"repo": "acme/app", "item": item},
                       lambda lines: shown.extend(lines) or True)
    assert f"acme/app item {item}" in shown[0] and "becomes your words" in shown[0]
    w.f.step()
    w.f.step()
    assert w.it(item)["stage"] == "working" and w.it(item)["ours"]
    with pytest.raises(SystemExit, match="by its id"):
        kk._post_go({"operator": "op"}, {"repo": "acme/app", "item": "nope"}, True)


@pytest.mark.parametrize("allowed", [["cli", "mcp", "acp"], ["t3code"]])
def test_t3_code_s_mcp_server_and_acp_agent_submit_as_t3code(home, monkeypatch, served, allowed):
    """T3 Code starts both with `--from t3code` (axor_wrap.tools.t3code): what
    they hand over is from t3code, taken only when the settings name it."""
    w = Work(home, monkeypatch, outside={"from": allowed})
    env = {**os.environ, client.ENV_SOCKET: served(w.api)}
    mcp = _stdio([sys.executable, "-m", "axor_wrap.cli", "work", "mcp", "--from", "t3code"], env)
    acp = _stdio([sys.executable, "-m", "axor_wrap.cli", "work", "acp", "--from", "t3code"], env)
    try:
        mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "axor_submit", "arguments": {"text": "Fix login", "way": "single",
                                                 "checkout": str(w.repo)}}}) + "\n")
        mcp.stdin.flush()
        got = json.loads(json.loads(mcp.stdout.readline())["result"]["content"][0]["text"])
        for message in ({"id": 1, "method": "initialize", "params": {}},
                        {"id": 2, "method": "session/new", "params": {"cwd": str(w.repo)}}):
            acp.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            acp.stdin.flush()
            answer = json.loads(acp.stdout.readline())
        acp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {
            "sessionId": answer["result"]["sessionId"], "prompt": [{"type": "text", "text": "Fix signup"}]}}) + "\n")
        acp.stdin.flush()
        said = json.loads(acp.stdout.readline())["params"]["update"]["content"]["text"]
    finally:
        for proc in (mcp, acp):
            proc.stdin.close()
            proc.kill()
            proc.wait(30)
    if allowed == ["t3code"]:
        assert "id" in got, got
        assert "axor took it as" in said
        assert {i["from"] for i in items.every()} == {"t3code"} and len(items.every()) == 2
    else:
        assert got["code"] == "not_allowed" and "t3code may not hand work" in got["error"]
        assert "t3code may not hand work" in said
        assert items.every() == []


def test_from_is_the_name_of_a_tool(capsys):
    from axor_wrap.cli import main

    for sub in ("mcp", "acp"):
        with pytest.raises(SystemExit):
            main(["work", sub, "--from", "Not A Tool"])
    assert "--from is the name of a tool" in capsys.readouterr().err
