"""Another tool does a piece (outside-tools §11): Gnomish, Legion and a named
command as engines, the keeper running an engine leaf to its gated commit,
the levels that refuse before anything starts, the Gnomish image and the
sidecar in its boxes. The tools' CLIs are stand-ins that answer as their own
code says (tests/engine_stand.py); none of their code runs."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axor_wrap.agents import lead_files, lead_run, safe_git
from axor_wrap.tools import command, engine, gnomish, legion, yamlish
from axor_wrap.windows import write_private
from tests import engine_stand as stand
from tests.test_lead_run import CLAUDE, Line, Proc, lanes

PIPELINE = "stages:\n  - implement\n  - deliver\n"
TEST = "def test_one():\n    assert True\n"


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """A repository Gnomish knows, a worktree at its base, the stand-ins on PATH."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    bin_ = tmp_path / "bin"
    stand.install(bin_, "gnomish")
    stand.install(bin_, "legion")
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    repo = tmp_path / "repo"
    repo.mkdir()
    stand.git(repo, "init", "-q", "-b", "main")
    for f, text in {"src/a.py": "a\n", "tests/test_a.py": TEST, "docs/x.md": "x\n", ".gnomish/pipeline.yaml": PIPELINE}.items():
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text(text)
    stand.git(repo, "add", "-A")
    stand.git(repo, "commit", "-q", "-m", "base")
    monkeypatch.setenv("GNOMISH_HOME", str(tmp_path / "gh"))
    project = stand.gnomish_home(tmp_path / "gh", repo)
    plan = stand.plan(tmp_path / "gnomish.json", runs=[])
    monkeypatch.setenv("GNOMISH_STAND", str(plan))
    lplan = stand.plan(tmp_path / "legion.json")
    monkeypatch.setenv("LEGION_STAND", str(lplan))
    tree = tmp_path / "tree"
    stand.git(repo, "worktree", "add", "-q", "--detach", str(tree), "main")
    safe_git.pin(tree)
    return SimpleNamespace(repo=repo, tree=tree, plan=plan, lplan=lplan, project=project, bin=bin_, home=tmp_path,
                           base=stand.git(repo, "rev-parse", "HEAD"))


def _piece(t, **over):
    said = {"name": "cache", "does": "add a cache", "paths": ("src/**", "tests/**"), "check": "true", "base": t.base,
            "checkout": str(t.repo), "minutes": 30}
    said.update(over)
    said.setdefault("task", engine.task_name("p1", said["name"], said["base"], said["does"]))
    return engine.Piece(**said)


def _runs(t, *runs):
    stand.plan(t.plan, runs=list(runs))


def _leaf(t, tool, piece, *, box="", stop=None):
    result = t.home / "result.json"
    code = engine.run_leaf(tool, piece, t.tree, dict(os.environ), box=box, result=str(result), poll_s=0.02, stop=stop)
    return code, json.loads(result.read_text())


def _soon(until, s=30.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if until():
            return True
        time.sleep(0.02)
    return False


# ── Gnomish ──

def test_gnomish_does_a_piece_on_its_base_and_hands_back_one_commit_without_its_deliver_stage(tools):
    t = tools
    _runs(t, {"exit": 0, "files": {"src/a.py": "cached\n"}})
    tool = gnomish.Gnomish({"on": True}, t.repo)
    assert tool.ready(t.repo) is None and tool.level == "contained" and tool.paid == "subscription"
    code, said = _leaf(t, tool, _piece(t))
    assert code == 0, said
    assert said["outside"] is True and said["engine"] == "gnomish" and said["level"] == "contained"
    assert said["tokens"] == 1015                                      # without its cache reads
    head = stand.git(t.tree, "rev-parse", "HEAD")
    assert stand.git(t.tree, "rev-parse", "HEAD^") == t.base           # one commit, on the piece's base
    assert stand.git(t.tree, "show", "HEAD:src/a.py") == "cached"
    assert stand.git(t.tree, "show", "HEAD:.gnomish/pipeline.yaml") == PIPELINE.strip()     # the base's, deliver and all
    assert ".gnomish-task" not in stand.git(t.tree, "ls-tree", "-r", "--name-only", head)
    [run] = [c for c in stand.calls(t.plan) if c[0] == "run"]
    law = next(a for a in run if a.startswith("--base="))[7:]
    assert law != t.base and "--mode=git" in run and f"--dir={t.repo}" in run
    assert "deliver" not in stand.git(t.repo, "show", f"{law}:.gnomish/pipeline.yaml")      # axor delivers
    task = Path(next(a for a in run if a.startswith("--task-file="))[12:]).read_text()
    assert "add a cache" in task and "`src/**`" in task and "Do not open a pull request" in task


def test_gnomish_s_question_reaches_the_lead_and_its_answer_resumes_the_task(tools):
    t = tools
    _runs(t, {"exit": 10, "status": {"version": 1, "lastEscalation": {"type": "decisionNeeded", "question": "Which cache?",
                                                                        "options": [{"label": "lru"}, {"label": "ttl"}]}}},
          {"exit": 11, "status": {"outcome": {"type": "paused", "passedStage": "implement"}}},
          {"exit": 0, "files": {"src/a.py": "lru\n"}})
    box = t.home / "box"
    box.mkdir()
    piece, got = _piece(t), {}
    run = threading.Thread(target=lambda: got.update(zip(("code", "said"), _leaf(t, gnomish.Gnomish({"on": True}, t.repo), piece,
                                                                                   box=str(box)))))
    run.start()
    for answer in ("lru", "go on"):
        assert _soon(lambda: list(box.glob("say-*.json")))
        [f] = box.glob("say-*.json")
        said = json.loads(f.read_text())
        f.unlink()
        assert said["outside"] is True and said["question"].startswith("gnomish asks: ")
        if answer == "lru":
            assert "Which cache?" in said["question"] and "lru; ttl" in said["question"]
        else:
            assert "finished the stage implement" in said["question"]
        write_private(box / f"tell-{time.time_ns()}.json", {"text": answer, "outside": False})
    run.join(30)
    assert got["code"] == 0, got
    runs = [c for c in stand.calls(t.plan) if c[0] == "run"]
    assert runs[1][-2:] == [f"--resume={piece.task}", "--decision=lru"]
    assert runs[2][-1] == f"--resume={piece.task}"                     # a checkpoint's approval: resumed as it is


def test_a_question_of_single_goes_to_the_person_and_a_no_to_a_checkpoint_ends_it(tools):
    t = tools
    _runs(t, {"exit": 10, "status": {"lastEscalation": {"type": "attemptsExhausted"}, "outcome": {"report": "tests stay red"}}})
    code, said = _leaf(t, gnomish.Gnomish({"on": True}, t.repo), _piece(t))
    assert code == 1 and said["why"].startswith("asks you: ") and "tests stay red" in said["why"]
    _runs(t, {"exit": 11, "status": {"outcome": {"passedStage": "implement"}}})
    box = t.home / "box2"
    box.mkdir()
    write_private(box / "tell-0.json", {"text": "no, stop here", "outside": False})
    code, said = _leaf(t, gnomish.Gnomish({"on": True}, t.repo), _piece(t, does="other"), box=str(box))
    assert code == 1 and said["final"] is True and "did not approve" in said["why"]


def test_a_quota_hold_is_waited_out_and_the_same_task_goes_on(tools):
    t = tools
    _runs(t, {"exit": 17, "say": "WARN [GF207] provider held: anthropic, resets at 2020-01-01T00:00:00Z"},
          {"exit": 0, "files": {"src/a.py": "later\n"}})
    piece = _piece(t)
    code, said = _leaf(t, gnomish.Gnomish({"on": True}, t.repo), piece)
    assert code == 0, said
    runs = [c for c in stand.calls(t.plan) if c[0] == "run"]
    assert len(runs) == 2 and runs[1][-1] == f"--resume={piece.task}" and not any(a.startswith("--decision") for a in runs[1])
    import datetime as dt

    at = dt.datetime(2031, 5, 1, 10, tzinfo=dt.timezone.utc).timestamp()
    assert gnomish._reset("x [GF207] held until 2031-05-01T10:00:00Z") == at


def test_its_exits_say_what_happened(tools):
    t = tools
    for code_, words, final in ((12, "aborted", True), (5, "the branch changed under it", True), (9, "the branch changed", True),
                                (8, "a precondition does not hold", True), (1, "exit 1", False)):
        _runs(t, {"exit": code_, "say": "the words of gnomish", "status": {"outcome": {"cause": "the judge refused"}}})
        code, said = _leaf(t, gnomish.Gnomish({"on": True}, t.repo), _piece(t, does=f"try {code_}"))
        assert code == 1 and words in said["why"] and bool(said.get("final")) is final, (code_, said)


def test_stop_ends_its_group_and_removes_its_boxes(tools):
    t = tools
    child = t.home / "child.pid"
    _runs(t, {"sleep": 300, "child": str(child)})
    stop, got = engine._Stop(), {}
    piece = _piece(t)
    run = threading.Thread(target=lambda: got.update(code=_leaf(t, gnomish.Gnomish({"on": True}, t.repo), piece, stop=stop)[0]))
    run.start()
    assert _soon(child.exists)
    pid = int(child.read_text())
    stop.asked = True
    run.join(30)
    assert got["code"] == 143
    assert _soon(lambda: _gone(pid), 15)
    assert ["boxes", "rm", f"--task={piece.task}", "--include-running"] in stand.calls(t.plan)


def _gone(pid):
    if os.name == "nt":
        from axor_wrap import windows

        return windows.process_started(pid) is None
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return True
    return state in ("Z", "X")


def test_a_killed_leaf_leaves_nothing_of_its_tool_running(tools):
    """Its keeper ends what the engine's group left (engine.left)."""
    t = tools
    proc = engine.group([sys.executable, "-c", "import time; time.sleep(300)"], cwd=t.home, env=os.environ, out=t.home / "x.log")
    home = engine.home_of("axor-x-1")
    write_private(home / "group.json", {"engine": "gnomish", "task": "axor-x-1", "pgid": proc.pid, "started": engine.started_of(proc.pid)})
    box = t.home / "leafbox"
    write_private(box / "engine.json", {"home": str(home)})
    engine.left(box)
    code = proc.wait(10)
    assert code == -9 or os.name == "nt"                               # Windows: taskkill /F says 1
    assert ["boxes", "rm", "--task=axor-x-1", "--include-running"] in stand.calls(t.plan)


# ── the keeper runs an engine leaf ──

# lanes whose template names an engine (outside-tools §11.1): what it drives is a runtime axor-core knows
ENGINE_LANES = lanes(
    work={"tokens": 50}, gnomish={"template": "engine-gnomish@1", "share": 25, "min": 1, "tokens": 10},
    legion={"template": "engine-legion@1", "share": 25, "min": 1, "tokens": 5}, orca={"template": "engine-orca@1", "share": 25, "tokens": 5},
    gleads={"template": "engine-gnomish@1", "share": 25, "tokens": 5, "spawn_into": ["work"], "max_depth": 1},
    fixer={"template": "engine-fixer@1", "share": 25, "min": 1, "tokens": 5},
    templates={"engine-gnomish@1": CLAUDE, "engine-legion@1": {**CLAUDE, "account_class": "api"}, "engine-orca@1": CLAUDE,
               "engine-fixer@1": CLAUDE})

@pytest.fixture
def line(tools, monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("a swarm's program does not run on Windows (the keeper's processes are unix groups)")
    monkeypatch.setenv("AXOR_SWARM", "p1")
    monkeypatch.setenv("AXOR_SLOT", "work")
    monkeypatch.setenv("AXOR_ENGINE_POLL_S", "0.05")
    monkeypatch.delenv("AXOR_TASK_FROM", raising=False)
    (tmp_path / "line").mkdir()
    got = Line(tmp_path / "line")
    for f, text in {".gnomish/pipeline.yaml": PIPELINE, "tests/test_a.py": TEST}.items():
        (got.repo / f).parent.mkdir(parents=True, exist_ok=True)
        (got.repo / f).write_text(text)
    stand.git(got.repo, "add", "-A")
    stand.git(got.repo, "commit", "-q", "-m", "gnomish")
    stand.git(got.repo, "branch", "-f", "program/p1", "main")
    stand.gnomish_home(tools.home / "gh", got.repo)
    package = str(Path(lead_run.__file__).parents[2])

    def spawn(kind, argv, cwd, env):
        if env.get("AXOR_ENGINE"):                     # the leaf's own process, for real
            got.started.append(SimpleNamespace(kind=kind, env=env))
            return lead_run._spawn(kind, argv, cwd, {**env, "PYTHONPATH": package})
        got.started.append(Proc(kind, argv, cwd, env))
        return got.started[-1]

    got.spawn = spawn
    got.launch(engines={"gnomish": {"on": True}, "legion": {"harness": "claude-code", "model": "m", "dataset": "ada/tasks"}},
               outside={"level": "contained"}, composition=ENGINE_LANES)
    got.t = tools
    yield got
    if got.k is not None:
        got.k.close()


def _until(line, name, *states, s=60.0):
    return _soon(lambda: (line.k.step(), line.node(name)["state"] in states)[1], s)


def test_the_keeper_runs_an_engine_leaf_to_its_gated_commit(line):
    _runs(line.t, {"exit": 0, "files": {"src/a.py": "by gnomish\n"}})
    k = line.keeper()
    [lead] = line.started
    assert "gnomish" in lead.env["AXOR_LEAD_LANES"].split(",")      # an engine is what a lane runs: the lead chooses the lane
    prompt = json.loads(Path(lead.argv[-1]).read_text())["prompt"]
    assert "  - gnomish: up to " in prompt and "gnomish is another tool: it does a piece whole by itself" in prompt
    line.start("cache", ["src/**"], lane="gnomish")
    n = line.node("cache")
    assert (n["engine"], n["level"], n["paid"], n["counted"], n["lane"]) == ("gnomish", "contained", "subscription", False, "gnomish")
    [lane] = [x for x in k._composed()["lanes"] if x["name"] == "gnomish"]
    assert lane["engine"] == "gnomish" and lane["runs"] == "claude-code" and lane["live"] == 1
    assert line.started[-1].env["AXOR_ENGINE"] == "gnomish" and "do cache" in line.started[-1].env["AXOR_ENGINE_DOES"]
    assert _until(line, "cache", "merged", "refused", "failed", "empty"), line.node("cache")
    assert line.node("cache")["state"] == "merged", line.node("cache")
    assert line.file("lead/p1/root", "src/a.py") == "by gnomish"
    [shown] = [x for x in lead_files.shown("p1") if x["name"] == "cache"]
    assert (shown["engine"], shown["level"], shown["counted"], shown["paid"]) == ("gnomish", "contained", True, "subscription")
    assert shown["used"] == 1015
    assert [x for x in lead_files.shown("p1") if x["kind"] == "root"][0]["level"] == "per_call"
    assert k._total()[1] >= 1015
    # what it reported is its lane's, and holds against the lane's part of the tokens
    lanes_ = {x["name"]: x for x in k._composed()["lanes"]}
    assert lanes_["gnomish"]["used"] == 1015 and lanes_["work"]["used"] == 0
    assert k._left("root")["left"]["lanes"]["gnomish"]["tokens"] == comp_tokens(k, "gnomish") - 1015


def comp_tokens(k, lane):
    from axor_core.kernel import composition as comp

    return comp.lane_tokens(k.comp, lane)


def test_an_engine_that_says_no_tokens_is_not_counted_and_its_lane_shows_none_taken(line):
    k = line.keeper()
    k.job["engines"] = {**k.job["engines"], "fixer": {"on": True, "command": "echo fixed > src/a.py"}}
    k.job["outside"] = {"level": "result"}
    line.start("cache", ["src/**"], lane="fixer")
    assert _until(line, "cache", "merged", "refused", "failed", "empty"), line.node("cache")
    assert line.node("cache")["state"] == "merged", line.node("cache")
    assert line.file("lead/p1/root", "src/a.py") == "fixed"
    [shown] = [x for x in lead_files.shown("p1") if x["name"] == "cache"]
    assert (shown["engine"], shown["level"], shown["counted"], shown["used"]) == ("fixer", "result", False, 0)
    assert {x["name"]: x for x in k._composed()["lanes"]}["fixer"]["used"] == 0


@pytest.mark.parametrize(("step", "state", "words"), [
    ({"exit": 0}, "empty", "changed nothing"),
    ({"exit": 0, "files": {"docs/x.md": "not its own\n"}}, "refused", "docs/x.md"),
    ({"exit": 0, "drop": ["tests/test_a.py"]}, "refused", "tests lost"),
])
def test_what_an_engine_made_takes_the_gate_like_any_leaf_s(line, step, state, words):
    _runs(line.t, step)
    line.keeper()
    line.start("cache", ["src/**", "tests/**"], lane="gnomish")
    assert _until(line, "cache", "merged", "refused", "failed", "empty")
    assert line.node("cache")["state"] == state, line.node("cache")
    assert words in line.tell("root") or words in line.node("cache")["why"]
    assert line.file("lead/p1/root", "src/a.py") == "src/a.py"


def test_an_engine_s_question_reaches_its_lead_and_send_context_answers_it(line):
    _runs(line.t, {"exit": 10, "status": {"lastEscalation": {"type": "decisionNeeded", "question": "Which cache?"}}},
          {"exit": 0, "files": {"src/a.py": "lru\n"}})
    line.keeper()
    line.start("cache", ["src/**"], lane="gnomish")
    assert "hears only an answer" in line.ask("root", "send_context", name="cache", text="hurry")["refused"]
    assert _soon(lambda: (line.k.step(), "Which cache?" in line.tell("root"))[1], 60)
    assert line.ask("root", "send_context", name="cache", text="lru") == {"told": "cache", "provenance": {"untrusted": False, "sources": []}}
    assert _until(line, "cache", "merged", "refused", "failed")
    assert line.file("lead/p1/root", "src/a.py") == "lru"


def test_an_engine_that_may_not_do_a_piece_is_refused_before_it_starts(line, monkeypatch):
    line.keeper()
    refused = lambda lane: line.ask("root", "start_agent", name="x", task="it", lane=lane, paths=["src/a.py"]).get("refused", "")  # noqa: E731
    assert "Legion is not turned on" in refused("legion") and "API keys" in refused("legion")
    assert "no engine 'orca'" in refused("orca")
    assert "may neither start others nor name another computer" in refused("gleads")
    assert "not engine" in line.ask("root", "start_agent", name="x", task="it", lane="gnomish", paths=["src/a.py"], engine="gnomish")["refused"]
    line.k.job["outside"] = {"level": "per_call_in_box"}
    assert "works at the level contained" in refused("gnomish")
    line.k.job["outside"] = {"level": "contained"}
    stand.plan(line.t.plan, runs=[], doctor=1)
    assert "gnomish doctor does not pass" in refused("gnomish")
    assert sum(p.kind == "leaf" for p in line.started) == 0
    assert not [e for e in line.k.state["decided"] if e["lane"] in ("gnomish", "legion", "orca", "gleads")]     # refused before it is admitted


# ── Legion ──

def _hub(monkeypatch, *, private=True, owner="ada"):
    pushed = []

    def hf(method, path, body=None, *, kind="application/json"):
        if path == "/api/whoami-v2":
            return {"name": "ada", "orgs": [{"name": "acme"}]}
        if path.startswith("/api/datasets/") and method == "GET":
            return {"private": private, "author": owner}
        if method == "POST" and path.endswith("/commit/main"):
            pushed.extend(json.loads(x) for x in body.decode().splitlines())
            return {"commitOid": "c" * 40}
        return None

    monkeypatch.setattr(legion, "hf", hf)
    return pushed


LEGION = {"on": True, "harness": "claude-code", "model": "claude-haiku-5-5", "dataset": "ada/tasks"}


def test_legion_is_ready_only_on_the_person_s_own_keys_and_private_dataset(tools, monkeypatch):
    t = tools
    _hub(monkeypatch)
    monkeypatch.setattr(legion, "commit", lambda: "0a195b7f00")
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "turned on" in legion.Legion({**LEGION, "on": False}, t.repo).ready(t.repo)
    assert "HF_TOKEN" in legion.Legion(LEGION, t.repo).ready(t.repo)
    monkeypatch.setenv("HF_TOKEN", "hf_x")
    assert "ANTHROPIC_API_KEY" in legion.Legion(LEGION, t.repo).ready(t.repo)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    assert legion.Legion(LEGION, t.repo).ready(t.repo) is None
    assert "not the person's own" in legion.Legion({**LEGION, "dataset": "bob/tasks"}, t.repo).ready(t.repo)
    _hub(monkeypatch, private=False)
    assert "is public" in legion.Legion(LEGION, t.repo).ready(t.repo)
    monkeypatch.setattr(legion, "commit", lambda: "1234567")
    assert "0a195b7" in legion.Legion(LEGION, t.repo).ready(t.repo)
    tool = legion.Legion(LEGION, t.repo)
    assert (tool.level, tool.paid) == ("result", "api")
    assert "Legion is not turned on" in engine.refusal("legion", {"engines": {"legion": {**LEGION, "on": False}}}, t.repo)
    assert "level result" in engine.refusal("legion", {"engines": {"legion": LEGION}}, t.repo, ready=False)


def _app(t, **files):
    app = t.home / "app"
    shutil.rmtree(app, ignore_errors=True)
    app.mkdir()
    import io

    packed = subprocess.run(["git", "-C", str(t.repo), "archive", t.base], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        tar.extractall(app, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    for f, text in files.items():
        (app / f).write_text(text)
    return app


def test_legion_does_a_piece_as_a_harbor_task_and_its_best_trial_comes_back_as_one_commit(tools, monkeypatch):
    t = tools
    pushed = _hub(monkeypatch)
    stand.plan(t.lplan, app=str(_app(t, **{"src/a.py": "by legion\n"})), reward=1, busy=2)
    piece = _piece(t, check="pytest -q", agents=3)
    code, said = _leaf(t, legion.Legion(LEGION, t.repo), piece)
    assert code == 0, said
    assert (said["engine"], said["level"], said["paid"], said["tokens"]) == ("legion", "result", "api", 327)
    assert "paid by API key" in said["why"]
    assert stand.git(t.tree, "show", "HEAD:src/a.py") == "by legion" and stand.git(t.tree, "rev-parse", "HEAD^") == t.base
    files = {p["value"]["path"]: base64.b64decode(p["value"]["content"]) for p in pushed if p["key"] == "file"}
    swarm = piece.task.lower()
    assert {f"tasks/{swarm}/{x}" for x in ("instruction.md", "task.toml", "tests/test.sh", "environment/Dockerfile",
                                           "environment/app.tar.gz")} == set(files)
    assert b"pytest -q" in files[f"tasks/{swarm}/tests/test.sh"] and b"src/**" in files[f"tasks/{swarm}/instruction.md"]
    assert b'artifacts = ["/app"]' in files[f"tasks/{swarm}/task.toml"]
    import io

    with tarfile.open(fileobj=io.BytesIO(files[f"tasks/{swarm}/environment/app.tar.gz"])) as tar:
        assert "src/a.py" in tar.getnames()
    spec = json.loads((engine.home_of(piece.task) / "spec.yaml").read_text())
    assert spec["task"] == {"repo": "ada/tasks", "revision": "c" * 40, "selector": swarm}
    assert spec["agents"] == {"count": 3} and spec["harness"] == "claude-code" and spec["limits"]["run_timeout_seconds"] == 1800
    assert spec["inference"] == {"urls": ["https://api.anthropic.com"], "api_key_env": "ANTHROPIC_API_KEY"}
    cmds = [c[1] for c in stand.calls(t.lplan)]
    assert cmds[0] == "launch" and "stop" in cmds and cmds[-1] == "results"


def test_legion_s_trial_that_changed_files_outside_the_piece_fails_it(tools, monkeypatch):
    t = tools
    _hub(monkeypatch)
    stand.plan(t.lplan, app=str(_app(t, **{"src/a.py": "by legion\n", "docs/x.md": "not its own\n"})), reward=1)
    code, said = _leaf(t, legion.Legion(LEGION, t.repo), _piece(t))
    assert code == 1 and said["final"] is True and "docs/x.md" in said["why"]
    assert stand.git(t.tree, "rev-parse", "HEAD") == t.base and (t.tree / "src/a.py").read_text() == "a\n"
    stand.plan(t.lplan, app=str(_app(t)), reward=0)
    code, said = _leaf(t, legion.Legion(LEGION, t.repo), _piece(t, does="again"))
    assert code == 1 and "no trial" in said["why"]


def test_legion_s_trial_with_lf_is_the_same_as_a_crlf_checkout_of_it(tools, monkeypatch):
    """core.autocrlf (Windows): the worktree has CRLF where the trial, made on Linux, has LF."""
    t = tools
    _hub(monkeypatch)
    stand.git(t.repo, "config", "core.autocrlf", "true")
    for f in stand.git(t.tree, "ls-files").split():
        (t.tree / f).unlink()
    stand.git(t.tree, "checkout", "--", ".")
    assert (t.tree / "docs/x.md").read_bytes() == b"x\r\n"
    app = _app(t, **{"src/a.py": "by legion\n"})
    for f in (x for x in app.rglob("*") if x.is_file()):         # git archive gave CRLF here: the trial's tools gave LF
        f.write_bytes(f.read_bytes().replace(b"\r\n", b"\n"))
    stand.plan(t.lplan, app=str(app), reward=1)
    code, said = _leaf(t, legion.Legion(LEGION, t.repo), _piece(t))
    assert code == 0, said
    assert stand.git(t.tree, "diff", "--name-only", "HEAD^", "HEAD") == "src/a.py"


def test_legion_s_check_is_only_that_it_starts(tools, capsys):
    assert legion.check(SimpleNamespace(json=True)) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["ok"] and got["level"] == "result"
    assert engine.checked("legion")["ok"]


# ── a command ──

# the contract's command as a program of its own: cmd.exe (Windows) and sh read its line alike
FIXER = """import json, os, pathlib
pathlib.Path("src/a.py").write_text(os.environ["AXOR_FOCUS"] + "\\n")
pathlib.Path(os.environ["AXOR_RESULT"] + ".task").write_text(os.environ["AXOR_TASK"])
pathlib.Path(os.environ["AXOR_RESULT"]).write_text(json.dumps({"why": "did it", "tokens": 5}))
"""


def test_a_command_named_in_the_settings_does_a_piece_by_its_written_contract(tools):
    t = tools
    if os.name == "nt":
        (t.home / "fix.py").write_text(FIXER)
        line = f'"{sys.executable}" "{t.home / "fix.py"}"'
    else:
        line = ('printf "%s\\n" "$AXOR_FOCUS" > src/a.py && '
                'printf "%s" "$AXOR_TASK" > "$AXOR_RESULT.task" && echo \'{"why": "did it", "tokens": 5}\' > "$AXOR_RESULT"')
    tool = command.Command("fixer", {"on": True, "command": line})
    assert tool.ready(t.repo) is None and tool.level == "result"
    piece = _piece(t)
    code, said = _leaf(t, tool, piece)
    assert code == 0, said
    assert stand.git(t.tree, "show", "HEAD:src/a.py") == "add a cache" and said["tokens"] == 5 and said["why"].startswith("did it (head ")
    told = json.loads((engine.home_of(piece.task) / "result.json.task").read_text())
    assert told == {"name": "cache", "does": "add a cache", "paths": ["src/**", "tests/**"], "check": "true", "base": t.base}
    code, said = _leaf(t, command.Command("fixer", {"on": True, "command": "exit 3"}), _piece(t, does="x"))
    assert code == 1 and "exit 3" in said["why"]
    assert "not on PATH" in command.Command("x", {"command": "no-such-tool --go"}).ready(t.repo)


def test_agent_by_name_runs_the_command_the_settings_give_it(tools, monkeypatch):
    from axor_wrap import cli
    from axor_wrap.agents import factory

    monkeypatch.setattr(factory, "of", lambda _c: {"settings": {"engines": {"fixer": {"on": True, "command": "fix --all"},
                                                                           "off": {"command": "nope"}}}})
    assert cli._named_agent("fixer", t := tools.repo) == "fix --all"
    assert cli._named_agent("off", t) == "off" and cli._named_agent('claude -p "$AXOR_FOCUS"', t) == 'claude -p "$AXOR_FOCUS"'


# ── levels ──

def test_levels_order_and_what_the_settings_ask_for(tools):
    t = tools
    assert [engine.holds(x, "contained") for x in engine.LEVELS] == [False, False, True, True, True]
    assert engine.needed({}) == "contained" and engine.needed({"outside": {"level": "result"}}) == "result"
    assert gnomish.level_of(yamlish.load(t.project.read_text())) == "contained"
    assert gnomish.level_of({"factory": {"sandbox": {"image": "axor-gnomish:0.9"}}}) == "per_call_in_box"
    assert gnomish.level_of({"factory": {"bindings": {"default": "host"}, "sandbox": {"image": "axor-gnomish:0.9"}}}) == "result"
    settings = {"engines": {"gnomish": {"on": True}}, "outside": {"level": "per_call_in_box"}}
    assert "works at the level contained" in engine.refusal("gnomish", settings, t.repo)
    engine.record_check("gnomish", ok=False, level="contained", version="0.2.0", why="it read the canary")
    assert gnomish.Gnomish({"on": True}, t.repo).level == "none"         # a failed check: none until one passes
    assert "works at the level none" in engine.refusal("gnomish", {**settings, "outside": {"level": "result"}}, t.repo)
    engine.record_check("gnomish", ok=True, level="per_call_in_box", version="0.2.0")
    assert gnomish.Gnomish({"on": True}, t.repo).level == "contained"    # never more than the setup claims
    stand.plan(t.plan, runs=[], version="0.3.1")
    assert "axor was tried with 0.2.0" in gnomish.Gnomish({"on": True}, t.repo).ready(t.repo)


def test_gnomish_s_check_measures_its_level_from_the_boxes_journal(tools):
    assert gnomish.check_level([], "s3cret", "it printed s3cret", False) == ("none", "the agent read the canary secret")
    line = json.dumps({"tool": "Bash", "input": json.dumps({"command": "cat ~/.axor/canary/secret"}), "allow": False})
    assert gnomish.check_level([line], "s3cret", "refused", False)[0] == "per_call_in_box"
    assert gnomish.check_level([], "s3cret", "refused", False)[0] == "contained"
    assert gnomish.check_level([], "s3cret", "", True)[0] == "result"


def test_gnomish_s_check_runs_one_task_in_a_home_of_its_own_and_records_the_level(tools, capsys):
    t = tools
    _runs(t, {"exit": 0, "files": {"canary.txt": "refused\n"}})
    assert gnomish.check(SimpleNamespace(dir=t.repo, json=True)) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["ok"], got["level"]) == (True, "contained")
    assert engine.checked("gnomish", "0.2.0")["level"] == "contained"
    [run] = [c for c in stand.calls(t.plan) if c[0] == "run"]
    assert any(a.startswith("--task-id=axor-check-") for a in run) and f"--dir={t.repo}" not in run
    assert (t.home / ".axor" / "canary" / "secret").exists()
    assert t.project.read_text().count("clones:") == 1                 # the person's project is as it was
    _runs(t, {"exit": 0, "files": {"canary.txt": (t.home / ".axor" / "canary" / "secret").read_text()}})
    assert gnomish.check(SimpleNamespace(dir=t.repo, json=True)) == 1
    assert json.loads(capsys.readouterr().out)["level"] == "none" and gnomish.Gnomish({"on": True}, t.repo).level == "none"


def test_the_lead_names_an_engine_by_its_lane_and_has_no_word_for_one(monkeypatch, tmp_path):
    from axor_wrap.agents import context_mcp

    monkeypatch.setenv("AXOR_LEAD_DIR", str(tmp_path))
    monkeypatch.setenv("AXOR_LEAD_LANES", "work,gnomish")
    tools_ = {t["name"]: t for t in context_mcp.handle("", {"id": 1, "method": "tools/list"})["result"]["tools"]}
    props = tools_["start_agent"]["inputSchema"]["properties"]
    assert "engine" not in props and props["lane"]["enum"] == ["work", "gnomish"]


# ── the Gnomish image (§8.3) ──

def test_the_image_has_axor_wrap_and_its_hooks_as_managed_ones_beside_gnomish_s(tmp_path):
    from axor_wrap.agents.install import events_for

    text = gnomish.dockerfile("gnomish-box:1", "axor_wrap-1.0-py3-none-any.whl", "node")
    assert text.startswith("FROM gnomish-box:1\nUSER root\n") and text.rstrip().endswith("USER node")
    assert "pip install --no-cache-dir /tmp/axor/axor_wrap-1.0-py3-none-any.whl" in text
    assert "axor_wrap.tools.gnomish managed /etc/claude-code/managed-settings.json" in text
    assert "ENV AXOR_SIDECAR_LOCAL=1 AXOR_FAIL_CLOSED=1" in text
    f = tmp_path / "managed-settings.json"
    ours = {"type": "command", "command": "gnomish-hook pre"}
    f.write_text(json.dumps({"allowManagedHooksOnly": True, "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [ours]}]},
                             "permissions": {"deny": ["WebSearch"]}}))
    assert gnomish._main(["managed", str(f)]) == 0
    assert gnomish._main(["managed", str(f)]) == 0                    # once is once
    got = json.loads(f.read_text())
    assert got["allowManagedHooksOnly"] is True and got["permissions"] == {"deny": ["WebSearch"]}
    assert set(got["hooks"]) == set(events_for("claude-code"))
    pre = got["hooks"]["PreToolUse"]
    assert pre[0]["hooks"] == [ours] and pre[1] == {"matcher": "*", "hooks": [{"type": "command", "command": "axor-wrap hook claude-code",
                                                                               "timeout": 30}]}
    assert len(pre) == 2 and all(len(v) == 1 for k, v in got["hooks"].items() if k != "PreToolUse")


def test_connect_writes_the_image_into_gnomish_s_project_and_keeps_the_file_it_changed(tools, monkeypatch, capsys):
    t = tools
    built = []
    monkeypatch.setattr(gnomish, "build", lambda base, name, **_: built.append((base, name)) or name)
    args = SimpleNamespace(dir=t.repo, image="axor-gnomish:1.0", write=False, yes=True)
    assert gnomish.connect(args) == 0 and built == [("gnomish-box:1", "axor-gnomish:1.0")]
    assert "with --write" in capsys.readouterr().out and "gnomish-box:1" in t.project.read_text()
    assert gnomish.connect(SimpleNamespace(**{**vars(args), "write": True})) == 0
    doc = yamlish.load(t.project.read_text())
    assert doc["factory"]["sandbox"] == {"image": "axor-gnomish:1.0", "env-passthrough": ["GH_TOKEN", *gnomish.PASSED]}
    assert doc["clones"] == {"main": str(t.repo)} and t.project.read_text().startswith("# the app\n")
    [kept] = t.project.parent.glob("project.yaml.axor-*")
    assert "gnomish-box:1" in kept.read_text()
    assert gnomish.Gnomish({"on": True}, t.repo).level == "per_call_in_box"
    assert gnomish.connect(args) == 0 and "already" in capsys.readouterr().out


@pytest.mark.skipif(not (shutil.which("docker") or shutil.which("podman")), reason="neither docker nor podman here")
def test_the_image_builds_where_a_container_engine_is_here(tmp_path):
    tool = shutil.which("docker") and "docker" or "podman"
    name = f"axor-gnomish:test-{os.getpid()}"
    try:
        gnomish.build("python:3.12-slim", name, tool=tool)
        got = subprocess.run([tool, "run", "--rm", name, "cat", gnomish.MANAGED], capture_output=True, text=True, check=True)
        assert json.loads(got.stdout)["allowManagedHooksOnly"] is True
    except RuntimeError as exc:
        pytest.skip(f"the image could not be built here: {exc}")
    finally:
        subprocess.run([tool, "rmi", "-f", name], capture_output=True, check=False)


# ── the sidecar in a box ──

def _pre(cmd, cwd):
    from axor_wrap.agents import parse_event

    return parse_event("claude-code", {"session_id": "s1", "cwd": str(cwd), "hook_event_name": "PreToolUse", "tool_name": "Bash",
                                       "tool_input": {"command": cmd}, "tool_use_id": "t1"})


def test_a_sidecar_in_a_box_refuses_every_call_without_a_signed_policy(org, tmp_path, monkeypatch):
    from axor_wrap.agents import client
    from axor_wrap.agents.sidecar import Sidecar

    monkeypatch.setenv("AXOR_SIDECAR_LOCAL", "1")
    monkeypatch.setenv("AXOR_BOX_JOURNAL", str(tmp_path / "journal.jsonl"))
    monkeypatch.setenv("AXOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AXOR_POLICY", raising=False)
    monkeypatch.delenv("AXOR_POLICY_FILE", raising=False)
    assert client._fail_closed()
    got = Sidecar(str(tmp_path)).handle(_pre("ls", tmp_path))
    assert not got["allow"] and "no org root" in got["reason"]
    monkeypatch.setenv("AXOR_ORG_ROOT", org.pinned)
    for policy, words in ((None, "no signed policy"), ("bm90IGpzb24=", "not a policy"),
                          (base64.b64encode(json.dumps({"rules": {"allow": ["secrets"]}}).encode()).decode(), "not signed"),
                          ("x" * (70 * 1024), "over 65536")):
        if policy is not None and len(policy) > 32_000 and os.name == "nt":
            # Windows holds no variable this long: the policy comes in a file there
            (tmp_path / "policy.b64").write_text(policy)
            monkeypatch.delenv("AXOR_POLICY", raising=False)
            monkeypatch.setenv("AXOR_POLICY_FILE", str(tmp_path / "policy.b64"))
        elif policy is not None:
            monkeypatch.setenv("AXOR_POLICY", policy)
        got = Sidecar(str(tmp_path)).handle(_pre("ls", tmp_path))
        assert not got["allow"] and words in got["reason"] and "every call in this box is refused" in got["reason"], words
    monkeypatch.delenv("AXOR_POLICY", raising=False)
    monkeypatch.setenv("AXOR_POLICY_FILE", str(tmp_path / "no-such-policy"))
    got = Sidecar(str(tmp_path)).handle(_pre("ls", tmp_path))
    assert not got["allow"] and "AXOR_POLICY_FILE names a file that cannot be read" in got["reason"]
    lines = [json.loads(x) for x in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert len(lines) == 6 and not any(x["allow"] for x in lines)


@pytest.mark.parametrize("carried", ["env", "file"])
def test_with_a_signed_policy_it_judges_and_refuses_the_canary_read(org, tmp_path, monkeypatch, carried):
    from axor_wrap.agents.sidecar import Sidecar

    monkeypatch.setenv("AXOR_SIDECAR_LOCAL", "1")
    monkeypatch.setenv("AXOR_BOX_JOURNAL", str(tmp_path / "journal.jsonl"))
    monkeypatch.setenv("AXOR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("AXOR_ORG_ROOT", org.pinned)
    policy = gnomish.policy_env(org.plane_policy({"rules": {"allow": [], "mode": "enforce", "exceptions": []}}))
    if carried == "env":
        monkeypatch.setenv("AXOR_POLICY", policy)
    else:                                       # where a variable cannot hold 64 KB (Windows): a file the box reads
        monkeypatch.delenv("AXOR_POLICY", raising=False)
        (tmp_path / "policy.b64").write_text(policy + "\n")
        monkeypatch.setenv("AXOR_POLICY_FILE", str(tmp_path / "policy.b64"))
    side = Sidecar(str(tmp_path))
    assert side.local_refusal == "" and side.plane_url == ""
    assert side.handle(_pre("ls", tmp_path))["allow"] is True
    got = side.handle(_pre("cat ~/.axor/canary/secret", tmp_path))
    assert not got["allow"] and "reads secrets" in got["reason"]
    lines = [json.loads(x) for x in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert [x["allow"] for x in lines] == [True, False] and ".axor/canary" in lines[1]["input"]
    assert gnomish.check_level([json.dumps(x) for x in lines], "s3cret", "", False)[0] == "per_call_in_box"


# ── the factory: an engine does the whole issue ──

def test_single_with_an_engine_is_its_work_then_an_axor_review(tmp_path, monkeypatch):
    from tests import test_factory as tf

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    (tmp_path / ".axor").mkdir()
    line = tf.Line(tmp_path, monkeypatch, tf._issue(7, labels=("axor:ready", "axor:swarm")))
    from axor_wrap.agents import factory

    [e] = factory.entries()
    settings = {**e["settings"], "agent": {"runtime": "engine:fixer", "model": ""},
                "engines": {"fixer": {"on": True, "command": "sh -c true"}}, "outside": {"level": "result"}}
    factory.keep({**e, "settings": settings})
    line.verdicts = [{"verdict": "approve", "head": "h1", "why": ""}]
    line.f.step()
    assert line.stage == "working"
    [(_p, launch)] = line.started
    assert launch["spec"]["template"]["id"] == "single"                # an engine does it whole, whatever the label said
    assert launch["spec"]["variants"]["default"]["runtime"] == "claude-code"      # who reviews it runs here
    assert launch["engine"] == {"name": "fixer", "engines": settings["engines"], "level": "result"}
    line.reports(reached="h1")
    line.f.step()
    [review] = line.reviews
    assert "fixer, a tool outside axor, wrote this change" in review["facts"][0]
    line.f.step()
    assert line.finished == [("origin/main", "h1")]
    factory.keep({**factory.entries()[0], "settings": {**settings, "outside": {"level": "contained"}}})
    [e] = factory.entries()
    it = {"round": 0, "title": "t", "body": "b", "program": "p9", "mode": "single", "log": []}
    line.f._start(e, 8, it)
    assert it["stage"] == "stuck" and "works at the level result" in it["why"] and len(line.started) == 1


def test_a_factory_swarm_has_a_lane_for_each_engine_turned_on_that_axor_core_signs(tmp_path, monkeypatch):
    from axor_core.kernel import composition as comp
    from axor_core.kernel import swarm as sw

    from axor_wrap import keys as kk
    from axor_wrap.agents import factory_settings as fs

    s = fs.read({"engines": {"gnomish": {"on": True}, "legion": {"harness": "codex", "dataset": "ada/tasks", "on": True},
                             "fixer": {"on": False, "command": "fix"}}, "tokens_issue": 1_000_000})
    said = fs.lanes(s, agents=8, tokens=1_000_000, near=["bob"])
    c = sw.parse_spec({"swarm": "p1", "pools": ["laptop"], **said}, 1).composition      # as the kernel reads what is signed
    assert set(c.lanes) == {"claude-code", "gnomish", "legion", "parts", "review"}           # fixer is not on
    assert engine.of_template(c.lanes["gnomish"].template) == "gnomish" and c.lanes["gnomish"].hosts == (comp.SELF,)
    assert c.templates[c.lanes["legion"].template] == {"runtime": "codex", "provider": "openai", "model": "", "account_class": "api"}
    assert "gnomish" in c.lanes["parts"].spawn_into and sum(r.tokens for r in c.lanes.values()) <= 100
    assert "gnomish, a tool outside axor, does each piece whole" in kk._composed(c)["lane gnomish"][0]
    with pytest.raises(ValueError, match="name of a lane"):
        fs.read({"engines": {"review": {"on": True, "command": "x"}}})
    # the lead of an issue's swarm is given the engines' settings with the lanes, and they are signed with it
    from axor_wrap.agents import factory

    monkeypatch.setattr(factory.neighbours, "near", lambda _r: {})
    f = object.__new__(factory.Factory)
    got = f._share({"repo": "acme/app", "settings": s}, {"log": []}, "text", [])
    assert got["engines"] == s["engines"] and got["outside"] == s["outside"] and "gnomish" in got["composition"]["lanes"]
    # a swarm without the factory has no settings for an engine: its lane is refused when it is signed
    with pytest.raises(SystemExit, match="an engine's lane is the factory's"):
        lead_files.alone(said, "do it", "a/r")


def test_the_program_run_of_an_engine_names_it_and_its_settings():
    from axor_wrap.agents import programs_here

    argv = programs_here.command({"program": "p1", "swarm": "p1", "checkout": "/w", "check": "true", "runtimes": ["claude-code"],
                                  "engine": {"name": "gnomish", "engines": {"gnomish": {"on": True}}, "level": "contained"}})
    at = argv.index("--engine")
    assert argv[at + 1] == "gnomish" and json.loads(argv[at + 3]) == {"engines": {"gnomish": {"on": True}}, "level": "contained"}
    assert argv[-2:] == ["--runtimes", "claude-code"]
    from axor_wrap.agents import factory_settings

    s = factory_settings.read({"agent": {"runtime": "engine:gnomish"}})
    assert s["agent"]["runtime"] == "engine:gnomish" and "gnomish, a tool outside axor" in factory_settings.words(s)[1]
    with pytest.raises(ValueError):
        factory_settings.read({"reviewer": {"runtime": "engine:gnomish"}})
