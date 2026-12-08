"""Trees queued with a recipe from the console: a new folder made on the
laptop, a fallback agent when a node's own cannot work at all, waiting for the
owner after the plan, and failures said as what to do."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from axor_wrap import folders
from axor_wrap import worker as w
from axor_wrap.agents import runners
from axor_wrap.agents.tree import TreeSpecError, parse_tree

from .test_worker import PRESET, TREE_JOB, FakePlane, _agents_here, _worker  # noqa: F401

# ── a new folder ──────────────────────────────────────────────────────────────


@pytest.fixture
def repos_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "axor-host" / "repos.json"
    monkeypatch.setattr("axor_wrap.daemon.repos_path", lambda: path)
    return path


def test_a_new_folder_is_made_git_initialised_and_remembered(tmp_path: Path,
                                                             repos_file: Path) -> None:
    folder = folders.new_folder("auth app", parent=tmp_path / "projects")
    assert folder == tmp_path / "projects" / "auth app" and folder.is_dir()
    assert json.loads(repos_file.read_text())["repos"] == [str(folder)]
    if shutil.which("git"):
        # a commit to branch a worktree from
        log = subprocess.run(["git", "log", "--oneline"], cwd=folder, capture_output=True,
                             text=True, check=True)
        assert "New folder" in log.stdout
    # asked again: the same folder, as it is, listed once
    (folder / "app.py").write_text("x = 1\n")
    assert folders.new_folder("auth app", parent=tmp_path / "projects") == folder
    assert (folder / "app.py").read_text() == "x = 1\n"
    assert json.loads(repos_file.read_text())["repos"] == [str(folder)]


@pytest.mark.parametrize("name", [
    "", ".", "..", "../etc", "a/b", "a\\b", "C:\\Users\\ada", "C:x", "/abs", "x.", "x ", " x",
    "CON", "con.txt", "Lpt1", "nul", "a" * 65, "a\nb", "a:b", "a*b", 7, None,
])
def test_only_a_plain_folder_name_is_made_on_any_system(tmp_path: Path, name: object,
                                                        repos_file: Path) -> None:
    """Nothing a Windows or POSIX laptop would read as a path, a drive or a device."""
    with pytest.raises(folders.FolderError, match="not a folder name"):
        folders.new_folder(name, parent=tmp_path)
    assert not list(tmp_path.iterdir())


def test_new_folders_go_under_the_projects_folder(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(folders.ENV_PROJECTS, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert folders.projects_dir() == tmp_path / "home" / "projects"
    monkeypatch.setenv(folders.ENV_PROJECTS, str(tmp_path / "code"))
    assert folders.projects_dir() == tmp_path / "code"
    monkeypatch.setenv(folders.ENV_PROJECTS, "relative/dir")      # not a place: the default
    assert folders.projects_dir() == tmp_path / "home" / "projects"


def test_a_file_where_the_folder_would_be_is_said(tmp_path: Path, repos_file: Path) -> None:
    (tmp_path / "notes").write_text("mine")
    with pytest.raises(folders.FolderError, match="is a file, not a folder"):
        folders.new_folder("notes", parent=tmp_path)


def test_a_tree_job_asking_for_a_new_folder_runs_there(tmp_path: Path, repos_file: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The laptop set up from a home folder knows no repository: the job that
    failed with "ValueError: the job names no repository" now makes its folder."""
    monkeypatch.setenv(folders.ENV_PROJECTS, str(tmp_path / "projects"))
    ran = []
    plane = FakePlane([{**TREE_JOB, "spec": {**PRESET, "new_folder": "auth-app"}}])
    worker = w.Worker(plane, None, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
                      machine="h-1", repos=lambda: [], sleep=lambda _s: None)
    worker.heartbeat = lambda: None
    worker.run_tree = lambda job, root, url, key, **_: ran.append((job["spec"], root))
    worker.loop(once=True)
    assert ran == [(PRESET, tmp_path / "projects" / "auth-app")]
    assert plane.completed == [{"state": "done", "error": ""}]
    assert json.loads(repos_file.read_text())["repos"] == [str(tmp_path / "projects" / "auth-app")]


def test_a_new_folder_the_laptop_cannot_make_fails_in_words(tmp_path: Path,
                                                            repos_file: Path) -> None:
    plane = FakePlane([{**TREE_JOB, "spec": {**PRESET, "new_folder": "../../etc"}},
                       {**TREE_JOB, "spec": {**PRESET, "new_folder": "x", "repo": str(tmp_path)}}])
    worker = _worker(plane, None, tmp_path)
    worker.run_tree = lambda *a, **k: pytest.fail("ran")
    worker.loop(once=True)
    first, second = plane.completed
    assert first["state"] == "failed" and first["error"].startswith("'../../etc' is not a folder name")
    assert second["error"].startswith("The job names both a folder and a new folder")


# ── a fallback agent ──────────────────────────────────────────────────────────

def _claude(result: str, *, error: bool = False) -> str:
    return json.dumps({"type": "result", "is_error": error, "result": result})


def _codex(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events)


@pytest.mark.parametrize("agent,code,out,err,why", [
    # out of quota / usage limit
    ("claude-code", 1, _claude("Claude AI usage limit reached|1767225600", error=True), "", "quota"),
    ("claude-code", 1, _claude("You've hit your limit · resets 3pm", error=True), "", "quota"),
    ("claude-code", 1, _claude("Credit balance is too low", error=True), "", "quota"),
    ("codex", 1, _codex({"type": "error", "message": "You've hit your usage limit. Try again "
                                                     "at 3:00 PM."}), "", "quota"),
    ("codex", 1, _codex({"type": "turn.failed", "error": {"message": "Quota exceeded. Check "
                                                          "your plan and billing details."}}),
     "", "quota"),
    # rate-limited
    ("codex", 1, "", "exceeded retry limit, last status: 429 Too Many Requests", "rate"),
    ("claude-code", 1, _claude('API Error: 429 {"type":"rate_limit_error"}', error=True), "",
     "rate"),
    # not logged in
    ("claude-code", 1, _claude("Not logged in · Please run /login", error=True), "", "login"),
    ("claude-code", 1, "Invalid API key · Please run /login", "", "login"),
    ("codex", 1, "", "Error: Not logged in. Run `codex login` first.", "login"),
    # a run that failed at the task, or did not fail: never a fallback
    ("claude-code", 0, _claude("Added rate limiting: 429 after 5 tries; quota per user"), "",
     None),
    ("claude-code", 1, _claude("API Error: 500 internal server error", error=True), "", None),
    ("claude-code", 1, "", "Error: tests failed (3 of 12)", None),
    ("codex", 1, _codex({"type": "item.completed", "item": {
        "type": "agent_message", "text": "The usage limit is 429 per hour; not logged in users "
                                         "get 401"}}), "boom: exit 1", None),
    ("codex", 0, _codex({"type": "item.completed", "item": {
        "type": "agent_message", "text": "rate limit added"}}), "", None),
])
def test_an_agent_that_could_not_work_is_told_from_one_that_failed_the_task(
        agent: str, code: int, out: str, err: str, why: str | None) -> None:
    assert runners.unavailable(agent, code, out, err) == why


@pytest.fixture
def fake_clis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """`claude` and `codex` on PATH that answer as told: write(name, stdout,
    exit code, stderr); an agent never written is not installed."""
    if os.name == "nt":
        pytest.skip("POSIX stand-in CLIs (the Windows run uses its own)")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    ran: list[str] = []

    def write(name: str, stdout: str, code: int = 0, stderr: str = "") -> None:
        script = bin_dir / name
        script.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"open({str(tmp_path / 'ran')!r}, 'a').write({name!r} + '\\n')\n"
            f"sys.stdout.write({stdout!r}); sys.stderr.write({stderr!r}); sys.exit({code})\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def runs() -> list[str]:
        log = tmp_path / "ran"
        return log.read_text().split() if log.exists() else ran

    write.runs = runs  # type: ignore[attr-defined]
    return write


def _agent(tmp_path: Path, agent: str, fallback: str = "", **kw) -> runners.CliAgent:  # noqa: ANN003
    return runners.CliAgent(agent, workspace=str(tmp_path), tree_run="tree-t", role="review",
                            read_only=True, report=lambda _nid: {"known": True}, fallback=fallback,
                            **kw)


def _answer(executor: runners.CliAgent) -> str:
    async def go() -> str:
        envelope = SimpleNamespace(node_id="node-1", task="review the change", lineage=None)
        return "".join([e.payload.get("text", "") async for e in executor.stream(envelope)])

    return asyncio.run(go())


def test_codex_out_of_quota_hands_the_review_to_claude(tmp_path: Path, fake_clis) -> None:  # noqa: ANN001
    fake_clis("codex", _codex({"type": "error", "message": "You've hit your usage limit."}), 1)
    fake_clis("claude", _claude("LGTM: two nits"))
    fell = []
    executor = _agent(tmp_path, "codex", "claude-code", fallback_model="claude-opus-5-5",
                      on_fallback=lambda *a: fell.append(a))
    assert _answer(executor) == "LGTM: two nits"
    assert fake_clis.runs() == ["codex", "claude"]
    assert fell == [("node-1", "codex was out of quota", "claude-code/claude-opus-5-5")]


def test_a_review_that_failed_at_the_task_is_not_rerun(tmp_path: Path, fake_clis) -> None:  # noqa: ANN001
    fake_clis("codex", _codex({"type": "item.completed", "item": {
        "type": "agent_message", "text": "the tests fail: rate limit returns 500"}}), 1,
        "error: tests failed")
    fake_clis("claude", _claude("should not run"))
    executor = _agent(tmp_path, "codex", "claude-code",
                      on_fallback=lambda *a: pytest.fail("fell back"))
    assert _answer(executor) == "the tests fail: rate limit returns 500"
    assert fake_clis.runs() == ["codex"]


def test_an_agent_not_installed_falls_back_and_with_none_the_node_fails(
        tmp_path: Path, fake_clis) -> None:  # noqa: ANN001
    fake_clis("claude", _claude("reviewed"))
    assert _answer(_agent(tmp_path, "codex", "claude-code")) == "reviewed"
    # no fallback: the node could not run, said so (the tree marks it failed)
    alone = _answer(_agent(tmp_path, "codex"))
    assert alone == f"{runners.UNAVAILABLE} — codex is not installed on this laptop]"
    # both down: said for both
    fake_clis("claude", _claude("Not logged in · Please run /login", error=True), 1)
    both = _answer(_agent(tmp_path, "codex", "claude-code"))
    assert both == (f"{runners.UNAVAILABLE} — codex is not installed on this laptop, "
                    "and claude-code was not logged in]")


def test_a_fallback_is_the_other_agent() -> None:
    nodes = {"review": {"agent": "codex", "fallback": "claude-code",
                        "fallback_model": "claude-opus-5-5"}}
    node = parse_tree({"task": "t", "nodes": nodes}).node("review")
    assert (node.fallback, node.fallback_model) == ("claude-code", "claude-opus-5-5")
    for bad in ({"fallback": "codex"}, {"fallback": "bash"}, {"fallback_model": "x"}):
        with pytest.raises(TreeSpecError, match="fallback"):
            parse_tree({"task": "t", "nodes": {"review": {"agent": "codex", **bad}}})


def test_a_tree_whose_missing_agent_has_a_fallback_here_still_runs(
        tmp_path: Path, _agents_here: set) -> None:  # noqa: F811 - the fixture
    _agents_here.discard("codex")
    nodes = {"build": {"agent": "claude-code"},
             "review": {"agent": "codex", "access": "read", "fallback": "claude-code"}}
    w.need_agents("tree_run", {"task": "t", "nodes": nodes})
    del nodes["review"]["fallback"]
    with pytest.raises(w.NotHere, match="Codex is not installed"):
        w.need_agents("tree_run", {"task": "t", "nodes": nodes})


def test_on_the_free_plan_a_fallback_to_the_other_family_is_left_out(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import tree

    nodes = {"build": {"agent": "claude-code", "fallback": "codex"},
             "review": {"agent": "claude-code", "access": "read", "fallback": "codex"}}
    monkeypatch.setattr(tree, "_fetch_entitlements", lambda url, key: {"agent_families": 1})
    spec = parse_tree({"task": "t", "nodes": nodes})
    said = w.drop_paid_fallbacks(spec, "https://plane.test", "k")
    assert said == "no fallback to Codex: one agent family per tree is the free plan"
    assert [n.fallback for n in spec.nodes] == ["", ""]
    monkeypatch.setattr(tree, "_fetch_entitlements", lambda url, key: {"agent_families": None})
    spec = parse_tree({"task": "t", "nodes": nodes})
    assert w.drop_paid_fallbacks(spec, "https://plane.test", "k") == ""
    assert [n.fallback for n in spec.nodes] == ["codex", "codex"]


def test_a_node_taken_over_by_its_fallback_is_said_on_the_run(tmp_path: Path) -> None:
    from axor_wrap.agents.tree import TreeExecutor

    spec = parse_tree({"task": "t", "nodes": {
        "build": {"agent": "claude-code"},
        "review": {"agent": "codex", "access": "read", "fallback": "claude-code"}}})
    store = SimpleNamespace(items={})
    executor = TreeExecutor(spec, store)
    lines: list[str] = []
    executor.on_note = lines.append
    executor.runs["review"][0] = {"index": 0, "node_id": "node-r", "status": "running"}
    executor.note_fallback("node-r", "codex was out of quota", "claude-code/claude-opus-5-5")
    run = executor.snapshot()["nodes"]["review"]["runs"][0]
    assert run["fallback"] == "codex was out of quota → reviewed by claude-code/claude-opus-5-5"
    assert lines == ["review: codex was out of quota → reviewed by claude-code/claude-opus-5-5"]


def test_the_notes_go_to_the_console_with_the_jobs_progress(tmp_path: Path) -> None:
    plane = FakePlane([TREE_JOB])

    def run_tree(job, root, url, key, *, on_start, on_note, **_):  # noqa: ANN001, ANN202
        on_start("tree-abc12345", 3)
        on_note("review: codex was out of quota → reviewed by claude-code")
        return "tree-abc12345"

    worker = _worker(plane, None, tmp_path)
    worker.run_tree = run_tree
    worker.loop(once=True)
    assert plane.progress[-1]["notes"] == ["review: codex was out of quota → reviewed by claude-code"]


# ── ask me after the plan ─────────────────────────────────────────────────────

class AskingPlane(FakePlane):
    """Answers progress with continue (or cancel) once the tree says it waits."""

    def __init__(self, answer: str) -> None:
        super().__init__([{**TREE_JOB, "spec": {**PRESET, "pause_after": "plan"}}])
        self.answer = answer

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        if path.endswith("/progress"):
            self.progress.append(body["progress"])
            waiting = "waiting" in body["progress"]
            return {"continue_requested": waiting and self.answer == "continue",
                    "cancel_requested": waiting and self.answer == "stop"}
        return super().__call__(method, path, body)


@pytest.mark.parametrize("answer", ["continue", "stop"])
def test_a_tree_waits_after_the_plan_for_the_owners_word(tmp_path: Path, answer: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w, "ASK_POLL_S", 0.0)
    plane = AskingPlane(answer)
    heard = []

    def run_tree(job, root, url, key, *, on_start, ask, **_):  # noqa: ANN001, ANN202
        assert parse_tree(job["spec"]).pause_after == "plan"
        on_start("tree-abc12345", 7)
        heard.append(asyncio.run(ask({"node": "plan", "plan": "1. add a limiter"}))[0])
        if heard[-1] == "stop":
            raise w.Cancelled
        return "tree-abc12345"

    worker = _worker(plane, None, tmp_path)
    worker.run_tree = run_tree
    worker.loop(once=True)
    assert heard == [answer]
    waiting = [p for p in plane.progress if "waiting" in p]
    assert waiting and waiting[0]["waiting"] == "plan" and waiting[0]["plan"] == "1. add a limiter"
    (done,) = plane.completed
    assert done["state"] == ("done" if answer == "continue" else "cancelled")


def test_pause_after_names_a_node_of_the_tree() -> None:
    assert parse_tree({**PRESET, "pause_after": "plan"}).pause_after == "plan"
    assert parse_tree(PRESET).pause_after == ""
    with pytest.raises(TreeSpecError, match="pause_after"):
        parse_tree({**PRESET, "pause_after": "ghost"})


# ── recipes as the console queues them ───────────────────────────────────────

def test_a_recipe_job_is_one_the_tree_runs_with_its_fallbacks_and_pause(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """"Claude builds, Codex reviews", as the plane expands it: the recipe's
    name rides along for the laptop to print; the rest is the tree."""
    from axor_wrap.agents import tree

    monkeypatch.setattr(tree, "_fetch_entitlements", lambda url, key: {"agent_families": None})
    seen = {}

    async def run_tree(spec, workspace, **kw):  # noqa: ANN001, ANN202
        seen.update(spec=spec, ask=kw.get("ask"))
        return tree.TreeRun(kw["tree_run"], {"nodes": {}}, [])

    monkeypatch.setattr(tree, "run_tree", run_tree)
    job = {"spec": {
        "task": "Create an auth app", "pause_after": "plan",
        "recipe": {"id": "claude-builds-codex-reviews", "name": "Claude builds, Codex reviews"},
        "nodes": {"plan": {"agent": "claude-code", "access": "read", "out": "plan",
                           "fallback": "codex"},
                  "build": {"agent": "claude-code", "fallback": "codex"},
                  "review": {"agent": "codex", "access": "read", "fallback": "claude-code"}}}}
    marker = object()
    w.run_tree_job(job, tmp_path, "https://plane.test", "k", ask=marker)
    spec = seen["spec"]
    assert spec.pause_after == "plan" and seen["ask"] is marker
    assert [(n.name, n.agent, n.fallback) for n in spec.nodes] == [
        ("plan", "claude-code", "codex"), ("build", "claude-code", "codex"),
        ("review", "codex", "claude-code")]


# ── errors in words ───────────────────────────────────────────────────────────

def test_an_unexpected_failure_reaches_the_console_without_its_exception_name(
        tmp_path: Path) -> None:
    plane = FakePlane([TREE_JOB])
    worker = _worker(plane, None, tmp_path)

    def boom(*_a, **_k):  # noqa: ANN202
        raise KeyError("nodes")

    worker.run_tree = boom
    worker.loop(once=True)
    (done,) = plane.completed
    assert "KeyError" not in done["error"] and "Traceback" not in done["error"]
    assert done["error"].startswith("The job stopped on the laptop: 'nodes' — run it again")


def test_an_agent_that_exited_saying_only_why_is_no_answer(tmp_path: Path, fake_clis) -> None:  # noqa: ANN001
    """Claude Code refusing to start (as root) exits 1 with nothing on stdout:
    the node's text says it never ran, with the agent's last lines."""
    fake_clis("claude", "", 1, "starting\n--dangerously-skip-permissions cannot be used "
              "with root/sudo privileges for security reasons\n")
    said = _answer(_agent(tmp_path, "claude-code"))
    assert said.startswith(f"{runners.EXITED} — claude-code exited 1: ")
    assert said.endswith("starting · --dangerously-skip-permissions cannot be used with "
                         "root/sudo privileges for security reasons]")
