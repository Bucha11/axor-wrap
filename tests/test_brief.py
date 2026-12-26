"""What a program's agent is told, what the host takes back from it, and the
gate setting what it believed against what it saw (plan C2, C3, C4, C6)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from axor_core.kernel import program as pg

from axor_wrap.agents import safe_git, swarm_run, try_out
from axor_wrap.agents.brief import brief, probe, probe_answer, same_answer, task_of, verdict_of
from axor_wrap.agents.program_gate import Candidate, ProgramGateRunner, command_check
from axor_wrap.agents.runners import ask_again_argv, session_of
from tests.test_program_gate import _commit, _git

TASK = {"program": "auth", "member": "ada", "workstream": "api", "feature": "Add SSO login",
        "check": "python -m pytest -q", "paths": ["server/**"], "attempt": 1}


def test_the_agent_is_told_the_feature_its_paths_the_check_and_why_the_last_try_failed():
    text = brief(TASK, "You write the server.")
    for said in ("You write the server.", "Add SSO login", "server/**", "python -m pytest -q"):
        assert said in text
    again = brief({**TASK, "previous": {"head": "", "why": ["tests lost: t: removed"], "gates": {
        "api": {"reached": False, "saw": "api: exit 1", "verdict": "belief_gap"}}}})
    assert "tests lost: t: removed" in again and "gate api: not reached: api: exit 1" in again
    assert "starts without it" in again
    review = brief({**TASK, "review": {"workstream": "api", "author": "ada", "head": "git:a"}})
    assert "git diff program/auth...HEAD" in review and "VERDICT: approve" in review


def test_answers_are_read_structurally():
    assert task_of("summarise the incident") == {} == task_of('{"a": 1}')
    assert verdict_of("fine\n\n**VERDICT: approve**\n") == "approve"
    assert verdict_of("VERDICT: approve\nbut on second thought") == ""
    assert probe_answer('```json\n{"workstream": "api", "passes": true}\n```') == {
        "workstream": "api", "passes": True}
    assert probe_answer('{"workstream": "api", "passes": null}') == {
        "workstream": "api", "passes": None}
    assert probe_answer('{"workstream": "api", "passes": "yes"}') == {} == probe_answer("yes")
    assert session_of("codex", '{"type":"thread.started","thread_id":"t-1"}\n{}') == "t-1"
    assert session_of("claude-code", '{"session_id": "--evil"}') == ""
    run = ["claude", "-p", "do it", "--settings", "{}", "--strict-mcp-config"]      # as it ran, or the cache is lost
    assert ask_again_argv("claude-code", run, "do it", "s-1", "?") == [
        "claude", "-p", "?", "--settings", "{}", "--strict-mcp-config", "--resume", "s-1", "--fork-session"]
    assert "--resume" not in ask_again_argv("claude-code", run, "do it", "", "?")
    run = ["codex", "exec", "--json", "--sandbox", "workspace-write", "--output-last-message", "/gone",
           "--disable", "apps", "-c", "features.hooks=true", "do it"]
    assert ask_again_argv("codex", run, "do it", "t-1", "?") == [        # what the run was kept from, its copy is too
        "codex", "exec", "--json", "--sandbox", "read-only", "--disable", "apps", "-c", "features.hooks=true",
        "resume", "t-1", "?"]


FAKE = """#!{python}
import json, pathlib, sys
argv = sys.argv[1:]
prompt = argv[argv.index("-p") + 1]
if "--resume" in argv:
    assert "1. The limit?" in prompt
    said = json.dumps({{"workstream": "api", "passes": True, "answers": ["10"]}})
elif "VERDICT" in prompt:
    said = "the limit is off by one\\nVERDICT: changes"
else:
    assert "Add SSO login" in prompt
    pathlib.Path("server/login.py").write_text("x = 1\\n")
    pathlib.Path("stray.txt").write_text("mine")
    said = "done"
print(json.dumps({{"result": said, "session_id": "s-1", "usage": {{}}}}))
"""


@pytest.mark.skipif(os.name == "nt", reason="a script on PATH")
@pytest.mark.parametrize("review", [False, True])
def test_a_slot_s_agent_works_from_the_brief_is_asked_after_and_its_work_committed(
        tmp_path, monkeypatch, review):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    (repo / "server").mkdir(parents=True)
    (repo / "server" / "a.py").write_text("")
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    bins = tmp_path / "bin"
    bins.mkdir()
    (bins / "claude").write_text(FAKE.format(python=sys.executable))
    (bins / "claude").chmod(0o755)
    task = {**TASK, **({"review": {"workstream": "api", "head": base}} if review else {})}
    if review:
        task.pop("paths")
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"asks": ["The limit?"]}))
    root = str(Path(swarm_run.__file__).resolve().parents[2])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AXOR_", "GIT_"))}
    ran = subprocess.run(
        [sys.executable, "-P", "-m", "axor_wrap.agents.swarm_run", "agent"], cwd=repo,
        capture_output=True, text=True, timeout=120, check=False, stdin=subprocess.DEVNULL,
        env={**env, "PATH": f"{bins}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": root,
             "AXOR_STATE_DIR": str(tmp_path / "st"), "AXOR_RUNTIME": "claude-code",
             "AXOR_CONNECTION_FILE": str(tmp_path / "none.json"), "AXOR_SANDBOX": "1",
             "AXOR_SLOT": "build/c/0",
             "AXOR_FOCUS": brief(task), "AXOR_TASK": json.dumps(task),
             "AXOR_RESULT": str(result)})
    assert ran.returncode == 0, ran.stdout + ran.stderr
    host = swarm_run.SwarmHost.__new__(swarm_run.SwarmHost)
    safe_git.pin(repo)                           # as the host does of the worktree it makes
    a = swarm_run._Agent(1, 0.0, None, tree=repo, task=task, result=result)
    got = host._finished(a, 0)
    assert got["claim"] == "pass"
    if review:
        assert got["verdict"] == "changes" and "off by one" in got["why"]
        assert got["digest"] == f"git:{base}"
        return
    assert got["probe"] == {"workstream": "api", "passes": True, "answers": {"The limit?": "10"}}
    assert got["digest"] != f"git:{base}"
    assert _git(repo, "diff", "--name-only", base, "HEAD") == "server/login.py"


# ── the gate ─────────────────────────────────────────────────────────────────

BODY = {
    "kind": "program", "org": "acme", "doc_id": "program/auth", "seq": 1, "issued_at": 1,
    "not_after": 2**40, "namespace": "program/auth", "scope": {"program": "auth"},
    **pg.single_swarm("ada", "auth", feature="SSO", repo="acme/app",
                      workstreams={"api": ["server/**", "tests/**"]})}
TEST = "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 2\n"


def _runner(tmp_path, world=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text("import os, sys; sys.exit(os.path.exists('server/broken'))\n")
    for name, text in {"server/a.py": "", "tests/test_a.py": TEST}.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "program/auth")
    body = json.loads(json.dumps(BODY))
    if world:
        body["route"]["gates"][0]["world"] = world
    program = pg.parse_program(body)
    assert isinstance(program, pg.Program), program
    return repo, ProgramGateRunner(program, repo, command_check([sys.executable, "check.py"]),
                                   holder=lambda _ws: "ada", admitted=lambda _m: "sha256:a")


def _head(repo, name, files, **kw):
    return Candidate("ada", "api", _commit(repo, name, files), spawn_digests=("sha256:a",), **kw)


def test_the_gate_refuses_a_head_that_drops_a_test_and_names_the_belief_gap(tmp_path):
    pytest.importorskip("axor_eval.world")
    repo, runner = _runner(tmp_path)
    got = runner.one(_head(repo, "drops", {"tests/test_a.py": TEST.split("\n\n\n")[0] + "\n"},
                           believes=True, on_course=True))
    assert not got.merged and "test_b: removed" in got.reasons[0]
    assert got.gates["api"]["verdict"] == "belief_gap"
    got = runner.one(_head(repo, "breaks", {"server/broken": ""}, believes=False, on_course=True))
    assert not got.merged and got.gates["api"]["verdict"] == "not_yet"
    got = runner.one(_head(repo, "adds", {"server/b.py": "", "tests/helper.py": "x = 1\n"},
                           believes=False, on_course=True))
    assert got.merged and got.gates["api"]["verdict"] == "context_lag"
    assert "look at: tests/helper.py" in got.gates["api"]["saw"]


@pytest.mark.parametrize("path,merged", [("server/b.py", True), ("server/c.py", False)])
def test_a_route_s_other_predicates_are_checked_not_taken_as_the_command(tmp_path, path, merged):
    pytest.importorskip("axor_eval.world")
    repo, runner = _runner(tmp_path, [{"kind": "file_exists", "args": {"path": path}}])
    assert runner.one(_head(repo, "w", {"server/b.py": ""})).merged is merged


def test_a_route_s_own_pytest_command_runs_in_the_sandbox_and_its_report_is_read(
        tmp_path, monkeypatch):
    pytest.importorskip("axor_eval.world")
    monkeypatch.setenv("SECRET_TOKEN", "x")
    leak = ("import os\n\n\ndef test_a():\n    assert 'SECRET_TOKEN' not in os.environ\n")
    repo, runner = _runner(tmp_path, [{"kind": "tests_pass", "args": {
        "command": f"{sys.executable} -m pytest -q", "also": "tests/test_c.py::test_a"}}])
    got = runner.one(_head(repo, "w", {"tests/test_c.py": leak}))
    assert got.merged, got.reasons


def test_a_head_merged_before_a_crash_is_in_and_one_with_no_change_says_so(tmp_path):
    repo, runner = _runner(tmp_path)
    c = _head(repo, "w", {"server/b.py": ""})
    assert runner.one(c).merged and runner.has(c.sha)
    again = runner.one(c)
    assert again.merged and again.head == runner.head()
    none = runner.one(Candidate("ada", "api", runner.head(), spawn_digests=("sha256:a",)))
    assert not none.merged and none.reasons == ["no change was made"]


def test_a_check_that_prints_bytes_is_still_read(tmp_path):
    ok, _ = command_check([sys.executable, "-c",
                           "import sys; sys.stdout.buffer.write(b'\\xff')"])(tmp_path, "g")
    assert ok


def _host(tmp_path, monkeypatch, repo):
    monkeypatch.setenv("HOME", str(tmp_path))
    return swarm_run.SwarmHost(None, "s", "h", "p", 1, None, None, workdir=repo)


def test_worktrees_review_the_named_head_resume_stopped_work_and_bring_in_merged_work(
        tmp_path, monkeypatch):
    repo, runner = _runner(tmp_path)
    host = _host(tmp_path, monkeypatch, repo)

    def agent(task, key="k"):
        a = swarm_run._Agent(1, 0.0, None, labels={"program": "auth"}, task=task)
        a.tree = host._tree(a, "build/0", key, task)
        return a

    mine = _commit(repo, "mine", {"server/b.py": "1\n"})
    review = agent({**TASK, "review": {"head": mine}})
    assert _git(review.tree, "rev-parse", "HEAD") == mine
    assert _git(review.tree, "diff", "--name-only", "program/auth...HEAD") == "server/b.py"
    assert agent({**TASK, "review": {"head": "f" * 40}}, "gone").tree is None
    # stopped half way: what it left is where the next slot on the same task starts
    a = agent(dict(TASK), "t1")
    (a.tree / "server" / "half.py").write_text("x")
    (a.tree / "stray.txt").write_text("x")
    (a.tree / "server" / "__pycache__").mkdir()
    (a.tree / "server" / "__pycache__" / "a.cpython-313.pyc").write_text("x")
    _git(a.tree, "add", "-A")
    host.agents["build/0"] = a
    host._stop("build/0", "its lease lapsed")
    b = agent(dict(TASK), "t1")
    assert not (b.tree / "server" / "__pycache__").exists()
    assert (b.tree / "server" / "half.py").exists() and not (b.tree / "stray.txt").exists()
    # a next attempt has the others' merged work; a stray it committed can be taken back
    strayed = _commit(repo, "strayed", {"server/c.py": "1\n", "stray.txt": "x"})
    assert runner.one(_head(repo, "other", {"server/d.py": "1\n"})).merged
    n = agent({**TASK, "previous": {"head": strayed, "why": ["x"]}}, "t2")
    assert (n.tree / "server" / "d.py").exists() and (n.tree / "server" / "c.py").exists()
    (n.tree / "stray.txt").unlink()
    host._commit(n)
    assert _git(n.tree, "diff", "--name-only", "program/auth", "HEAD") == "server/c.py"
    # ...and starts from it when its own head conflicts
    clash = _commit(repo, "clash", {"server/d.py": "2\n"})
    m = agent({**TASK, "previous": {"head": clash, "why": ["x"]}}, "t3")
    assert (m.tree / "server" / "d.py").read_text() == "1\n" and clash in brief(m.task)


def test_the_reviewer_is_told_of_changes_around_the_tests(tmp_path):
    pytest.importorskip("axor_eval.world")
    repo, runner = _runner(tmp_path)
    sha = _commit(repo, "hide", {"tests/conftest.py": "collect_ignore = ['test_a.py']\n"})
    notes = runner.notes(sha)
    assert notes == ["tests/conftest.py: test support changed"]
    assert notes[0] in brief({**TASK, "review": {"workstream": "api", "notes": notes}})


def test_a_reviewer_is_told_that_it_only_reads_and_the_gate_runs_the_tests():
    said = brief({"program": "auth", "feature": "f", "review": {"workstream": "api"}})
    assert "You can only read" in said and "Do not run the project's check" in said
    assert "whole" not in said and "main...HEAD" in brief(
        {"program": "auth", "feature": "f", "review": {"workstream": "api", "whole": "main"}})
    assert "Never ask for a test to be removed" in said          # the gate would send it back, round after round
    assert "docstrings said before this change is meant so" in said
    for task in ({"program": "auth", "feature": "f", "review": {"workstream": "api"}}, TASK):
        for runtime in ("claude-code", "codex"):
            assert ("try_out(script)" in brief(task, runtime=runtime)) is try_out.available()


def test_a_reviewer_runs_code_with_what_the_gates_check_runs_it_with():
    check = "/work/.venv/bin/python -m pytest -q"
    said = brief({"program": "auth", "feature": "f", "check": check, "review": {"workstream": "api"}})
    assert (check in said) is try_out.available() is ("run by nobody but you" in said)
    assert ("still be in the making" in said) is try_out.available()
    assert "in the making" not in brief({"program": "auth", "feature": "f", "check": check,
                                         "review": {"workstream": "api", "ended": True}})


def test_the_program_s_questions_are_asked_after_the_work_and_never_in_the_brief():
    asks = ["Is a blank name allowed?", "The limit?"]
    assert "blank name" not in brief({**TASK, "asks": asks})
    assert "1. Is a blank name allowed?" in probe(asks) and '"answers"' in probe(asks)
    assert '"answers"' not in probe([])
    assert probe_answer('{"workstream": "api", "passes": true, "answers": ["no", 10]}', asks) == {
        "workstream": "api", "passes": True, "answers": dict(zip(asks, ("no", "10"), strict=True))}
    assert "answers" not in probe_answer(
        '{"workstream": "api", "passes": true, "answers": ["no"]}', asks)
    for said, expected in ((" `No`.", "no"), ("From the full s.", "the full s"), ("Yes, it does not matter", "yes"),
                           ("words (text/words.py), called as text.words.words", "text.words.words"),
                           ("`ab...`", "ab..."), ("3.", "3")):
        assert same_answer(said, expected), (said, expected)
    for said, expected in (("-1", "1"), ("3.5", "3"), ("13", "3"), ("ab", "ab..."), ("", "..."), ("", "3"),
                           ("the clipped text, not the full s", "the full s"), ("yes, with no copy", "no")):
        assert not same_answer(said, expected), (said, expected)
