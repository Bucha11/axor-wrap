"""A Gnomish stage hands its work to the factory here: ``axor-wrap work
gnomish`` is a ``program`` executor of Gnomish's contract, run as Gnomish runs
it (the operation word appended, the request on stdin, the answer in
GNOMISH_RESULT_FILE), against a running work API whose factory's agents are
played by the test. What it writes is checked against Gnomish's own schemas
(tests/data/gnomish, copied from gnomish-factory with its licence)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from axor_wrap.agents import factory, factory_settings, program_finish
from axor_wrap.work import client, gnomish, into, items
from tests.test_work import Work, served  # noqa: F401 - the socket fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the API is a named pipe there")
SCHEMAS = Path(__file__).parent / "data" / "gnomish"
OUTSIDE = {"from": ["gnomish"], "deliver": ["into"], "ways": ["single", "tree", "swarm"]}
NAME = ["-c", "user.name=g", "-c", "user.email=g@b.invalid"]


def _schemas():
    docs = {p.name.split(".")[0].removeprefix("executor-"): json.loads(p.read_text()) for p in SCHEMAS.glob("*.json")}
    registry = Registry().with_resources((d["$id"], Resource.from_contents(d)) for d in docs.values())
    return {k: Draft202012Validator(d, registry=registry) for k, d in docs.items()}


SCHEMA = _schemas()


def _valid(kind, doc):
    errors = sorted(SCHEMA[kind].iter_errors(doc), key=str)
    assert not errors, [e.message for e in errors]
    return doc


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    (tmp_path / ".axor").mkdir()
    return tmp_path


def git(where, *a):
    return subprocess.run(["git", "-C", str(where), *NAME, *a], check=True, capture_output=True, text=True).stdout.strip()


class Stage(Work):
    """The factory's repository with a Gnomish task's worktree in it, as
    `gnomish run --mode=git` makes one, and the factory's last checks
    playing as they would: the item's branch takes the head."""

    def __init__(self, home, monkeypatch, outside=None, **settings):
        super().__init__(home, monkeypatch, outside={**OUTSIDE, **(outside or {})}, **settings)
        (self.repo / "app.py").write_text("print('hi')\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "the app")
        self.copy = home / ".gnomish" / "projects" / "app" / "worktrees" / "app" / "T-1"
        git(self.repo, "worktree", "add", "-q", "-b", "gnomish/T-1", str(self.copy))
        (self.copy / ".gnomish-task").mkdir()
        (self.copy / ".gnomish-task" / "state.json").write_text('{"round": 0}\n')
        git(self.copy, "add", "-A")
        git(self.copy, "commit", "-qm", "gnomish: task started")
        self.base = git(self.copy, "rev-parse", "HEAD")

        def run(argv, **_k):                          # git's answers are real ones here
            if "rev-parse" in argv:
                return subprocess.run(argv, capture_output=True, text=True, check=False).stdout
            return "h1\n"

        monkeypatch.setattr(factory, "_run", run)

    def finish(self, run, head):
        program_finish._into(self.repo, run["into"], head)
        return super().finish(run, head)

    def waits(self, n=1):
        """Gnomish's own commits while its stage waits (its pending-round snapshot and commit)."""
        for i in range(n):
            (self.copy / ".gnomish-task" / "state.json").write_text(json.dumps({"round": 1, "poll": i}) + "\n")
            git(self.copy, "commit", "-qam", f"gnomish: pending-snapshot implement#1 {self.base[:12]}")
            git(self.copy, "commit", "-q", "--allow-empty", "-m", f"gnomish: pending implement#1 {self.base[:12]}")

    def program(self, item_id):
        """What its agents did: a leg merged into the program's branch."""
        branch = f"program/{self.it(item_id)['program']}"
        tree = self.repo.parent / f"lane-{uuid.uuid4().hex[:6]}"
        git(self.repo, "worktree", "add", "-q", "-b", f"leg-{tree.name}", str(tree), branch)
        (tree / "login.py").write_text("def login(): return True\n")
        git(tree, "add", "-A")
        git(tree, "commit", "-qm", "login")
        git(tree, "checkout", "-q", "--detach", branch)
        git(tree, "merge", "-q", "--no-ff", "-m", "the leg", f"leg-{tree.name}")
        head = git(tree, "rev-parse", "HEAD")
        git(self.repo, "update-ref", f"refs/heads/{branch}", head)
        git(self.repo, "worktree", "remove", "--force", str(tree))
        return head

    def checked(self, head):
        """Its work is in, and its last checks passed."""
        self.reports(reached=head)
        self.f.step()
        self.reports(reached=head, finish={"state": "opened", "head": head, "url": ""})
        self.f.step()


def request(workspace, *, kind="workspaceWrite", path="", **settings):
    return _valid("request", {
        "role": "transform", "workspace": {"path": str(workspace)}, "policy": {"kind": kind, **({"path": path} if path else {})},
        "roleInputs": {"instructions": "# Login\n\nImplement the task described in .gnomish-task/task.json."},
        "settings": settings, "bounds": {"turns": 40, "overallMillis": 3600000},
        "feedback": [{"message": "test FooSpec failed", "location": "src/test/FooSpec.groovy:12"}]})


def run(op, home, socket, body=None, key=""):
    """The executor as Gnomish starts it: a process, the answer in its file."""
    out, answer = home / f"result-{uuid.uuid4().hex}.json", home / f"answer-{uuid.uuid4().hex}.json"
    env = {**os.environ, "HOME": str(home), client.ENV_SOCKET: str(socket), gnomish.RESULT: str(out),
           gnomish.ANSWER: str(answer), **({gnomish.KEY: key} if key else {})}
    proc = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "work", "gnomish", op],
                          input=json.dumps(body) if body is not None else "", env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert not answer.exists()                        # a transform answers only its status
    return _valid("describe" if op == "describe" else "result", json.loads(out.read_text()))


@pytest.fixture
def stage(home, monkeypatch, served):  # noqa: F811
    def make(**settings):
        s = Stage(home, monkeypatch, **settings)
        s.socket = served(s.api)
        return s

    return make


# ── describe ────────────────────────────────────────────────────────────

def test_describe_names_its_role_its_settings_and_its_version(home, tmp_path):
    from axor_wrap import __version__

    got = run("describe", home, tmp_path / "none.sock")
    assert got["roles"] == ["transform"] and got["capabilities"] == ["poll"] and got["version"] == __version__
    assert got["protocolVersion"] == 1 and not got["reportsUsage"]
    Draft202012Validator.check_schema(got["settingsSchema"])
    settings = Draft202012Validator(got["settingsSchema"])
    assert settings.is_valid({"way": "tree", "deliver": "into"}) and settings.is_valid({})
    assert not settings.is_valid({"way": "fast"}) and not settings.is_valid({"deliver": "pr"})


# ── a stage's work goes through the factory and into its working copy ───

def test_a_stage_is_pending_on_its_item_and_completes_with_the_work_in_its_working_copy(stage, home):
    s = stage()
    got = run("start", home, s.socket, request(s.copy, way="single"))
    assert got["status"] == "pending" and items.valid(key := got["pendingKey"])
    item = s.item(key)
    assert (item["from"], item["deliver"], item["checkout"]) == ("gnomish", "into", os.path.realpath(s.copy))
    assert item["into_base"] == s.base and item["into_ref"] == "refs/heads/gnomish/T-1"
    assert "Implement the task" in item["text"] and "FooSpec" in item["text"] and ".gnomish-task/" in item["text"]
    s.waits()                                         # Gnomish writes its pending round
    assert run("poll", home, s.socket, key=key)["status"] == "pending"
    s.f.step()
    assert s.started[-1][1]["base"] == s.base and s.started[-1][1]["into"] == f"axor/work/{key}"
    assert "pending" in (polled := run("poll", home, s.socket, key=key))["status"] and "working" in polled["reason"]
    head = s.program(key)
    s.checked(head)
    item = s.item(key)
    assert item["state"] == "done" and item["head"] == head
    now = git(s.copy, "rev-parse", "HEAD")
    assert item["into_head"] == now and git(s.copy, "symbolic-ref", "HEAD") == "refs/heads/gnomish/T-1"
    parents = git(s.copy, "log", "-1", "--format=%P").split()
    assert parents == [git(s.copy, "rev-parse", "HEAD~1")] and git(s.copy, "log", "-1", "--format=%s", "HEAD~1") \
        .startswith("gnomish: pending ")             # one parent: Gnomish's last commit
    assert not git(s.copy, "log", "-1", "--format=%s").startswith("gnomish: ")
    assert (s.copy / "login.py").read_text() == "def login(): return True\n"
    assert json.loads((s.copy / ".gnomish-task" / "state.json").read_text())["round"] == 1   # Gnomish's, as it was
    assert git(s.copy, "status", "--porcelain") == ""
    assert git(s.repo, "rev-parse", f"refs/heads/axor/work/{key}") == head
    done = run("poll", home, s.socket, key=key)
    assert done["status"] == "completed" and now in done["reason"] and head in done["reason"]
    s.tokens = 0
    assert run("poll", home, s.socket, key=key) == done          # a re-poll answers the same
    s.f.step()
    assert git(s.copy, "rev-parse", "HEAD") == now                # put there once


def test_into_refuses_a_working_copy_that_changed_under_it(stage, home):
    s = stage()
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    s.waits()
    s.f.step()
    head = s.program(key)
    (s.copy / "app.py").write_text("print('mine')\n")          # someone's edit, not committed
    s.checked(head)
    item = s.item(key)
    assert item["state"] == "stuck" and into.CHANGED in item["why"]
    assert git(s.copy, "rev-parse", "HEAD") != head and (s.copy / "app.py").read_text() == "print('mine')\n"
    assert not (s.copy / "login.py").exists()
    got = run("poll", home, s.socket, key=key)
    assert (got["status"], got["failureClass"]) == ("failed", "quality") and into.CHANGED in got["reason"]
    assert s.item(key).get("cancel")                  # Gnomish tries again with a new item: this one holds no place
    s.f.step()
    assert s.item(key)["state"] == "cancelled"
    assert run("poll", home, s.socket, key=key) == got


def test_into_refuses_a_commit_that_is_not_gnomish_s_and_a_change_of_its_record(stage, home):
    s = stage()
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    s.f.step()
    head = s.program(key)
    (s.copy / "app.py").write_text("print('theirs')\n")
    git(s.copy, "commit", "-qam", "a commit of someone's")
    s.checked(head)
    assert into.CHANGED in s.item(key)["why"] and "not Gnomish's" in s.item(key)["why"]
    item = {**s.item(key), "into_base": s.base}
    git(s.copy, "reset", "-q", "--hard", s.base)
    branch = f"refs/heads/axor/work/{key}"
    lane = s.repo.parent / "lane-task"
    git(s.repo, "worktree", "add", "-q", "--detach", str(lane), head)
    (lane / ".gnomish-task" / "state.json").write_text("{}\n")
    git(lane, "commit", "-qam", "the agents wrote Gnomish's record")
    why, put = into.put(str(s.repo), item, git(lane, "rev-parse", "HEAD"))
    assert put == "" and ".gnomish-task/state.json" in why and git(s.copy, "rev-parse", "HEAD") == s.base
    git(s.copy, "checkout", "-q", "--detach")
    why, _ = into.put(str(s.repo), item, head)
    assert why == f"{into.CHANGED}: it is on another branch now"
    assert git(s.repo, "rev-parse", branch) == head


# ── how it ends otherwise ───────────────────────────────────────────────

def test_a_stuck_item_fails_the_stage_as_quality(stage, home):
    s = stage()
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    s.f.step()
    s.reports("the checks failed three times: test_login", "stopped after 3 attempts")
    s.f.step()
    assert s.item(key)["state"] == "stuck"
    got = run("poll", home, s.socket, key=key)
    assert (got["status"], got["failureClass"]) == ("failed", "quality") and "test_login" in got["reason"]
    assert "infrastructureReason" not in got


def test_an_item_over_its_ceiling_of_tokens_fails_the_stage_as_limit(stage, home):
    s = stage(outside={"tokens_item": 5000})
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    s.f.step()
    s.tokens = 5100
    s.f.step()
    assert s.item(key)["state"] == "stuck" and s.item(key)["over"]
    got = run("poll", home, s.socket, key=key)
    assert (got["status"], got["failureClass"]) == ("failed", "limit") and "5,000" in got["reason"]
    assert got["usage"] == {"provenance": "ABSENT", "tokens": 5100}


def test_a_repository_full_of_work_from_its_tools_is_a_limit(stage, home):
    s = stage(outside={"at_once": 1})
    assert run("start", home, s.socket, request(s.copy))["status"] == "pending"
    got = run("start", home, s.socket, request(s.copy))
    assert (got["status"], got["failureClass"]) == ("failed", "limit") and "at once" in got["reason"]


def test_what_the_factory_asks_keeps_the_stage_pending_and_goes_to_the_person(stage, home):
    s = stage()
    key = run("start", home, s.socket, request(s.copy, way="swarm"))["pendingKey"]
    got = run("poll", home, s.socket, key=key)
    assert got["status"] == "pending" and got["pendingKey"] == key and f"axor-wrap work go {key}" in got["reason"]
    s.call("go", id=key)
    s.f.step()
    s.reports(factory.ASKS + "Web or phone?", "stopped after 1 attempts: its agent asks you")
    s.f.step()
    got = run("poll", home, s.socket, key=key)
    assert got["status"] == "pending" and "Web or phone?" in got["reason"] and "axor-wrap work answer" in got["reason"]
    s.f.step()
    [line] = [x for x in s.board["issues"] if x.get("item") == key]      # the console's board, and from it the phone
    assert line["from"] == "gnomish" and "Web or phone?" in line["asks"][0]["text"]


def test_a_cancel_in_axor_ends_the_stage_as_infrastructure(stage, home):
    s = stage()
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    s.call("cancel", id=key, why="not this one")
    got = run("poll", home, s.socket, key=key)
    assert (got["failureClass"], got["infrastructureReason"]) == ("infrastructure", "refused")
    assert "not this one" in got["reason"]


# ── infrastructure ──────────────────────────────────────────────────────

def test_without_a_socket_in_gnomish_s_container_it_needs_the_host_binding(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(client.ENV_SOCKET, str(tmp_path / "none.sock"))
    monkeypatch.setattr(gnomish, "_in_box", lambda: True)
    for op, body in (("start", request("/workspace")), ("poll", None)):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(body)))
        monkeypatch.setenv(gnomish.KEY, "w-abcdef")
        monkeypatch.setenv(gnomish.RESULT, str(out := tmp_path / f"{op}.json"))
        assert gnomish.main(op) == 0
        got = _valid("result", json.loads(out.read_text()))
        assert (got["status"], got["failureClass"], got["infrastructureReason"]) == ("failed", "infrastructure", "refused")
        assert "host binding" in got["reason"] and "factory.bindings.default: host" in got["reason"]


def test_without_the_daemon_on_the_host_it_says_so(home, tmp_path):
    got = run("start", home, tmp_path / "none.sock", request(tmp_path))
    assert got["failureClass"] == "infrastructure" and "daemon is not running" in got["reason"]


def test_a_repository_that_takes_nothing_from_gnomish_is_infrastructure(stage, home, tmp_path):
    s = stage(outside={"from": ["cli"], "deliver": ["branch"]})
    got = run("start", home, s.socket, request(s.copy))
    assert (got["failureClass"], got["infrastructureReason"]) == ("infrastructure", "refused")
    assert "gnomish may not hand work" in got["reason"]
    other = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    got = run("start", home, s.socket, request(other))
    assert got["failureClass"] == "infrastructure" and "no factory" in got["reason"]


def test_a_daemon_that_restarts_while_the_stage_waits_is_waited_for(stage, home, tmp_path, monkeypatch):
    s = stage()
    key = run("start", home, s.socket, request(s.copy))["pendingKey"]
    gone = tmp_path / "away.sock"
    assert run("poll", home, gone, key=key)["status"] == "pending"
    kept = json.loads((home / ".axor" / "work" / "gnomish" / f"{key}.json").read_text())
    kept["off_since"] -= gnomish.OFF_GRACE_S + 1
    (home / ".axor" / "work" / "gnomish" / f"{key}.json").write_text(json.dumps(kept))
    got = run("poll", home, gone, key=key)
    assert got["failureClass"] == "infrastructure" and "daemon is not running" in got["reason"]
    assert run("poll", home, s.socket, key=key) == got            # its end, as first said


def test_what_is_not_its_contract_is_refused_without_a_submit(stage, home):
    s = stage()
    for body, said in ((request(s.copy, kind="readOnly"), "readOnly"),
                       ({**request(s.copy), "role": "verdict", "roleInputs": {"criteria": "x"}}, "transform"),
                       (request(s.copy, deliver="branch"), "settings"),
                       ([], "contract")):
        got = run("start", home, s.socket, body)
        assert got["failureClass"] == "infrastructure" and said in got["reason"], got
    assert items.every() == []
    got = run("poll", home, s.socket, key="../x")
    assert got["infrastructureReason"] == "no-result"
    narrow = run("start", home, s.socket, request(s.copy, kind="writeExactly", path="src/a.py"))
    assert s.item(narrow["pendingKey"])["paths"] == ["src/a.py"]


# ── the settings ────────────────────────────────────────────────────────

def test_into_is_for_gnomish_alone():
    assert factory_settings.read({"outside": OUTSIDE})["outside"]["deliver"] == ["into"]
    with pytest.raises(ValueError, match="Gnomish's stages alone"):
        factory_settings.read({"outside": {"from": ["cli"], "deliver": ["branch", "into"]}})
    said = "\n".join(factory_settings.words(factory_settings.read({"outside": OUTSIDE})))
    assert "the working copy of the Gnomish stage that asked" in said


def test_into_is_refused_to_another_tool(stage, home):
    s = stage(outside={"from": ["gnomish", "cli"], "deliver": ["branch", "into"]})
    got = s.call("submit", checkout=str(s.copy), text="x", deliver="into")
    assert got["error"]["code"] == "not_allowed" and "Gnomish stage alone" in got["error"]["message"]
    got = s.call("submit", tool="gnomish", checkout=str(s.copy), text="x", deliver="into", base="main", **{"from": "gnomish"})
    assert got["error"]["code"] == "bad_request"
