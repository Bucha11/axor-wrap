"""A queued tree works on a branch of its own, in a worktree; a side-by-side
node's runs each in a worktree of their own, checked, and one kept — merged
by the worker, not by an agent. Real git in temporary folders."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from axor_wrap.agents import client, worktrees
from axor_wrap.agents.tree import TreeSpecError, parse_tree, run_tree
from axor_wrap.agents.worktrees import TreeGit, check_argv, fit, keep_choice

AGENT = str(Path(__file__).parent / "fixtures" / "attempt_agent.py")
PKG = str(Path(__file__).resolve().parents[1])
TREE = "tree-abcd1234"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "ada@acme.io")
    git(path, "config", "user.name", "Ada")
    (path / "src").mkdir()
    (path / "src" / "auth.py").write_text("def login(): ...\n")
    (path / "check_ok.py").write_text(
        "import os, sys\nsys.exit(0 if os.path.exists('tests_pass') else 1)\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    return path


def quoted(exe: str) -> str:
    return f'"{exe}"' if os.name == "nt" else shlex.quote(exe)


CHECK = f"{quoted(sys.executable)} check_ok.py"


def best_of_3(check: str = CHECK):
    cmd = [sys.executable, AGENT, "{prompt}"]
    tree = {"task": "Make login return a number", "nodes": {
        "attempt": {"agent": "claude-code", "count": 3, "access": "write", "command": cmd},
        "keep": {"agent": "claude-code", "command": cmd}}}
    if check:
        tree["check"] = check
    return parse_tree(tree)


@pytest.fixture
def repo(tmp_path, monkeypatch, stop_sidecar):
    # a socket's path has room for about a hundred characters, a Mac's tmp_path more
    short = tempfile.mkdtemp(prefix="axor-", dir=None if os.name == "nt" else "/tmp")
    sock = os.path.join(short, "side.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", sock)
    monkeypatch.setenv("AXOR_SIDECAR_IDLE", "20")
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    monkeypatch.setenv("PYTHONPATH", PKG + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("TEST_KEEP", "2")
    monkeypatch.delenv("TEST_KEEP_EDIT", raising=False)
    yield make_repo(tmp_path / "repo")
    stop_sidecar(sock)
    time.sleep(0.1)
    shutil.rmtree(short, ignore_errors=True)


async def run_best_of_3(repo: Path, check: str = CHECK):
    tg = TreeGit.start(repo, TREE, check=check)
    run = await run_tree(best_of_3(check), str(tg.workdir), tree_run=TREE, git=tg)
    return tg, run, tg.finish()


def show(repo: Path, ref: str, path: str) -> str:
    return git(repo, "show", f"{ref}:{path}")


# ── the tree's branch ────────────────────────────────────────────────────────

async def test_three_write_attempts_one_file_no_collision_kept_one_merged(repo) -> None:
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src" / "auth.py").write_text("def login(): 'mine, uncommitted'\n")
    tg, run, result = await run_best_of_3(repo)
    nodes = run.report["nodes"]
    assert [o["status"] for o in nodes["attempt"]] == ["ok"] * 3

    # each attempt worked in its own worktree, inside the repository: the
    # repository's sidecar, so its rules (the agent's own config is refused)
    answers = sorted((json.loads(o["output"]) for o in nodes["attempt"]), key=lambda a: a["run"])
    assert [Path(a["cwd"]).resolve() for a in answers] == [
        (repo / ".axor" / "worktrees" / f"{TREE}-attempt-{n}").resolve() for n in (1, 2, 3)]
    assert all(a["refused_config"] for a in answers)
    # ...each on its own branch, the same file three ways
    for n in (1, 2, 3):
        assert show(repo, f"axor/tree-abcd1234-attempt-{n}", "src/auth.py") == \
            f"def login(): return {n}"

    # the check ran in each: only run 2 left what it looks for
    attempts = result["attempts"]
    assert [(a["run"], a["check"]["ok"], a["chosen"]) for a in attempts] == [
        (1, False, False), (2, True, True), (3, False, False)]
    assert all(a["node"] == "attempt" for a in attempts)
    assert attempts[1]["branch"] == "axor/tree-abcd1234-attempt-2"
    assert attempts[0]["stat_total"] == {"files": 1, "added": 1, "removed": 1}
    assert attempts[1]["stat_total"] == {"files": 2, "added": 1, "removed": 1}
    assert isinstance(attempts[0]["check"]["tail"], str)

    # the chosen branch merged into the tree's, with a merge commit
    assert result["branch"] == "axor/tree-abcd1234" and result["base"] == base
    assert result["head"] == git(repo, "rev-parse", "axor/tree-abcd1234")
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): return 2"
    assert git(repo, "log", "--merges", "--format=%s", "axor/tree-abcd1234").startswith(
        "Keep attempt 2")
    assert {s["path"] for s in result["stat"]} == {"src/auth.py", "tests_pass"}
    assert "+def login(): return 2" in result["diff"]
    assert any("uncommitted changes" in n for n in result["notes"])

    # the attempts' worktrees are gone, their branches stay; the tree's stays
    for n in (1, 2, 3):
        assert not (repo / ".axor" / "worktrees" / f"{TREE}-attempt-{n}").exists()
        assert git(repo, "rev-parse", "--verify", f"axor/tree-abcd1234-attempt-{n}")
    assert tg.path.is_dir()

    # the person's checkout: same branch, same commit, their edit still there
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "rev-parse", "HEAD") == base
    assert (repo / "src" / "auth.py").read_text() == "def login(): 'mine, uncommitted'\n"
    assert not (repo / "tests_pass").exists()
    assert git(repo, "status", "--porcelain") == "M src/auth.py"


async def test_keep_is_shown_each_attempts_branch_stat_diff_and_check(repo) -> None:
    _, run, _ = await run_best_of_3(repo)
    keep = run.report["nodes"]["keep"][0]["output"]
    saw = json.loads(keep.splitlines()[0])
    assert saw == {"branch": True, "stat": True, "diff": True, "passed": True, "failed": True}
    assert "attempt#1/attempt" in run.report["flow"]["keep#0"]["pushed"]


async def test_no_keep_marker_merges_nothing_and_says_so(repo, monkeypatch) -> None:
    monkeypatch.setenv("TEST_KEEP", "")
    _, _, result = await run_best_of_3(repo, check="")
    assert not any(a["chosen"] for a in result["attempts"])
    assert all(a["check"] is None for a in result["attempts"])
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): ..."
    assert any("named no attempt" in n for n in result["notes"])


async def test_without_a_check_the_keepers_marker_decides(repo, monkeypatch) -> None:
    monkeypatch.setenv("TEST_KEEP", "3")
    _, _, result = await run_best_of_3(repo, check="")
    assert [a["chosen"] for a in result["attempts"]] == [False, False, True]
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): return 3"


async def test_one_attempt_alone_passing_is_kept_whatever_keep_says(repo, monkeypatch) -> None:
    monkeypatch.setenv("TEST_KEEP", "1")
    _, _, result = await run_best_of_3(repo)
    assert [a["chosen"] for a in result["attempts"]] == [False, True, False]
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): return 2"
    assert any("only attempt 2 passed the check" in n for n in result["notes"])


async def test_every_attempt_failing_its_check_merges_nothing(repo) -> None:
    failing = f"{quoted(sys.executable)} -c \"raise SystemExit(3)\""
    _, _, result = await run_best_of_3(repo, check=failing)
    assert [a["check"]["ok"] for a in result["attempts"]] == [False] * 3
    assert not any(a["chosen"] for a in result["attempts"])
    assert any("every attempt failed its check" in n for n in result["notes"])
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): ..."


async def test_a_conflicting_merge_falls_back_to_keep_by_hand(repo, monkeypatch) -> None:
    monkeypatch.setenv("TEST_KEEP_EDIT", "1")
    _, run, result = await run_best_of_3(repo)
    keeps = run.report["nodes"]["keep"]
    assert [(o["index"], o["status"]) for o in keeps] == [(0, "ok"), (1, "ok")]
    assert keeps[1]["output"] == "applied by hand"
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == \
        "def login(): return 2  # by hand"
    assert any("conflicted" in n for n in result["notes"])
    assert result["attempts"][1]["chosen"]


# ── the git underneath ───────────────────────────────────────────────────────

def test_an_attempts_worktree_shares_the_repositorys_sidecar(tmp_path) -> None:
    repo = make_repo(tmp_path / "repo")
    tg = TreeGit.start(repo, TREE)
    (a,) = tg.start_attempts("attempt", 1)
    root = os.path.realpath(repo)
    assert client.workspace_root(str(a.path)) == root
    assert client.workspace_root(str(tg.path)) == root
    # git-ignored through info/exclude; the repository's .gitignore untouched
    assert not (repo / ".gitignore").exists()
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("initialised", [False, True])
def test_a_folder_without_a_commit_starts_from_its_files(tmp_path, initialised) -> None:
    """Not a repository, or one with no commit: its files, as they are, are
    the base commit — never an empty tree. What .gitignore leaves out stays out."""
    folder = tmp_path / "plain"
    (folder / "src").mkdir(parents=True)
    (folder / "src" / "a.txt").write_text("x\n")
    (folder / ".gitignore").write_text("secret.txt\n")
    (folder / "secret.txt").write_text("s\n")
    if initialised:
        git(folder, "init", "-q")
    tg = TreeGit.start(folder, TREE)
    assert git(folder, "log", "--format=%s") == "axor: the folder before the tree"
    assert sorted(git(folder, "ls-files").splitlines()) == [".gitignore", "src/a.txt"]
    assert (tg.workdir / "src" / "a.txt").read_text() == "x\n"
    assert not (tg.workdir / "secret.txt").exists()
    (tg.workdir / "b.txt").write_text("y\n")
    result = tg.finish()
    assert result["base"] == git(folder, "rev-parse", "HEAD")
    assert [s["path"] for s in result["stat"]] == ["b.txt"]
    assert any("became a git repository: its files are the base commit" in n
               for n in result["notes"])
    # the folder's own files are where they were
    assert (folder / "secret.txt").read_text() == "s\n"
    assert git(folder, "status", "--porcelain") == ""


def test_a_result_fits_what_the_plane_takes() -> None:
    big = {"branch": "axor/tree-x", "base": "a" * 40, "head": "b" * 40,
           "stat": [{"path": "f", "added": 1, "removed": 0}], "attempts": [], "notes": [],
           "diff": '"quoted"\n' * 40_000}
    out = fit(big)
    assert len(json.dumps(out)) <= worktrees.MAX_RESULT_JSON + 400
    assert "cut to fit" in out["diff"]


@pytest.mark.parametrize(("answer", "n"), [
    ("Attempt 2 is best.\nKEEP: 2", 2), ("KEEP: 3\n\n", 3), ("**KEEP: 1**", 1),
    ("KEEP: 2\nand more", None), ("keep 2", None), ("", None),
    ("I would KEEP: 2", None)])
def test_the_keep_marker_is_the_last_line_only(answer, n) -> None:
    assert keep_choice(answer) == n


def test_a_check_is_split_never_a_shell_string() -> None:
    quote = '"' if os.name == "nt" else "'"
    assert check_argv(f"pnpm test --filter {quote}a b{quote}") == \
        ["pnpm", "test", "--filter", "a b"]
    assert check_argv("pytest -q; rm -rf /")[:2] == ["pytest", "-q;"]


def test_a_tree_takes_a_check_and_one_keeper_per_side_by_side_node() -> None:
    assert best_of_3().check == CHECK
    assert best_of_3().node("attempt").side_by_side
    with pytest.raises(TreeSpecError, match="check"):
        parse_tree({"task": "t", "check": ["pytest"], "nodes": {"a": {"agent": "codex"}}})
    with pytest.raises(TreeSpecError, match="keep one run"):
        parse_tree({"task": "t", "nodes": {
            "a": {"agent": "codex", "count": 2}, "b": {"agent": "codex", "count": 2,
                                                       "after": []},
            "k": {"agent": "codex", "after": ["a", "b"]}}})


# ── the worker's side ────────────────────────────────────────────────────────

def test_a_queued_tree_with_a_check_needs_its_owner(tmp_path, monkeypatch) -> None:
    from axor_wrap import worker as w
    from axor_wrap.agents import tree

    monkeypatch.setattr(tree, "run_tree", lambda *a, **k: pytest.fail("ran"))
    spec = {"task": "t", "check": "pytest", "nodes": {"a": {"agent": "claude-code"}}}
    with pytest.raises(TreeSpecError, match="owner"):
        w.run_tree_job({"job_id": "j", "kind": "tree_run", "spec": spec}, tmp_path,
                       "https://plane.test", "k")


def test_a_tree_job_completes_with_what_its_branch_holds(tmp_path, monkeypatch) -> None:
    from axor_wrap import worker as w
    from axor_wrap.agents import tree

    repo = make_repo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD")

    async def fake_run_tree(spec, workspace, *, tree_run=None, git=None, **_):  # noqa: ANN001, ANN202
        (Path(workspace) / "src" / "auth.py").write_text("def login(): return 1\n")
        (Path(workspace) / "new.txt").write_text("n\n")
        return tree.TreeRun(tree_run, {"nodes": {"a": [{"status": "ok"}]}}, [])

    monkeypatch.setattr(tree, "run_tree", fake_run_tree)
    calls: list[tuple[str, str, dict | None]] = []

    def http(method, path, body=None):  # noqa: ANN001, ANN202
        calls.append((method, path, body))
        return {}

    worker = w.Worker(http, repo, plane_url="https://plane.test", key="k")
    job = {"job_id": "job-t", "created_by": "ada@acme.io", "kind": "tree_run",
           "spec": {"task": "t", "nodes": {"a": {"agent": "claude-code"}}}}
    monkeypatch.setattr(w, "need_agents", lambda kind, spec: None)
    assert worker.run_job(job) == "done"
    body = next(b for m, p, b in calls if p.endswith("/complete"))
    result = body["result"]
    assert set(result) == {"branch", "base", "head", "stat", "diff", "attempts", "notes"}
    assert result["branch"].startswith("axor/tree-") and result["base"] == base
    assert result["stat"] == [{"path": "new.txt", "added": 1, "removed": 0},
                              {"path": "src/auth.py", "added": 1, "removed": 1}]
    assert "+def login(): return 1" in result["diff"] and result["attempts"] == []
    # the person's checkout is as it was
    assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "HEAD") == base
    assert not (repo / "new.txt").exists()


# ── acceptance on a single write node (plan G2) ──────────────────────────────

class _TracePlane:
    def __init__(self) -> None:
        self.lines: list = []
        plane = self

        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                pass

            @staticmethod
            async def post_trace(lines, run_id):
                plane.lines.extend(lines)

        self.connector = connector

    @staticmethod
    def posture():
        return "running"

    def submit(self, fn):
        import asyncio

        asyncio.get_event_loop().create_task(fn())


def _single(on_reject: str):
    cmd = [sys.executable, AGENT, "{prompt}"]
    return parse_tree({"task": "Make login return a number", "nodes": {
        # run 1 writes `return 1` and no tests_pass: the check fails
        "attempt": {"agent": "claude-code", "command": cmd,
                    "accept": {"command": CHECK, "eval_files": ["check_ok.py"],
                               "on_reject": on_reject}},
        "keep": {"agent": "claude-code", "command": cmd}}})


async def test_a_rejected_single_node_dropped_is_reverted_and_the_tree_goes_on(repo) -> None:
    import asyncio

    tg = TreeGit.start(repo, TREE)
    plane = _TracePlane()
    run = await run_tree(_single("drop"), str(tg.workdir), tree_run=TREE, git=tg, plane=plane)
    await asyncio.sleep(0.05)
    result = tg.finish()
    [verdict] = run.report["acceptance"]
    assert verdict["kind"] == "child_rejected" and verdict["on_reject"] == "drop"
    assert verdict["artifact_digest"].startswith("git:") and verdict["eval_ref"]
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): ..."
    assert [o["status"] for o in run.report["nodes"]["keep"]] == ["ok"]   # went on
    assert any("dropped" in n for n in result["notes"])
    # the verdict is a trace line the audit reads
    assert [ln["kind"] for ln in plane.lines if ln["kind"].startswith("child_")] == [
        "child_rejected"]


async def test_a_rejected_single_node_escalated_stops_the_tree(repo) -> None:
    tg = TreeGit.start(repo, TREE)
    run = await run_tree(_single("escalate"), str(tg.workdir), tree_run=TREE, git=tg)
    result = tg.finish()
    assert run.report["acceptance"][0]["on_reject"] == "escalate"
    assert not [o for o in run.report["nodes"].get("keep", []) if o["status"] == "ok"]
    assert any("an operator decides" in n for n in result["notes"])


def test_an_accepting_single_node_cannot_share_its_stage_with_another_writer() -> None:
    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "nodes": {
            "a": {"agent": "claude-code", "accept": {"command": "pytest"}},
            "b": {"agent": "claude-code", "after": []}}})


# ── the repository's machinery (plan E2b) ────────────────────────────────────

async def test_a_run_that_adds_merge_union_is_never_kept(repo, monkeypatch) -> None:
    # run 2 (the one that passes the check) also slips `* merge=union` into
    # .gitattributes behind the hooks' back
    monkeypatch.setenv("TEST_SNEAK", ".gitattributes")
    monkeypatch.setenv("TEST_SNEAK_RUNS", "2")
    _, run, result = await run_best_of_3(repo)
    two = result["attempts"][1]
    assert two["check"]["ok"] is False and two["check"]["protected_touched"] == [
        ".gitattributes"]
    assert not any(a["chosen"] for a in result["attempts"])
    assert ".gitattributes" not in git(repo, "ls-tree", "--name-only", "axor/tree-abcd1234")


async def test_a_single_stage_that_touches_the_machinery_is_undone(repo, monkeypatch) -> None:
    monkeypatch.setenv("TEST_SNEAK", ".gitattributes")
    cmd = [sys.executable, AGENT, "{prompt}"]
    spec = parse_tree({"task": "Make login return a number", "nodes": {
        "attempt": {"agent": "claude-code", "command": cmd},
        "keep": {"agent": "claude-code", "command": cmd}}})
    tg = TreeGit.start(repo, TREE)
    run = await run_tree(spec, str(tg.workdir), tree_run=TREE, git=tg)
    result = tg.finish()
    assert ".gitattributes" not in git(repo, "ls-tree", "--name-only", "axor/tree-abcd1234")
    assert show(repo, "axor/tree-abcd1234", "src/auth.py") == "def login(): ..."
    assert any("no node may change" in n for n in result["notes"])
    assert not [o for o in run.report["nodes"].get("keep", []) if o["status"] == "ok"]


async def test_a_stopped_stage_is_still_guarded(repo, monkeypatch) -> None:
    """Halted or not, nothing protected stays on the tree branch."""
    monkeypatch.setenv("TEST_SNEAK", ".gitattributes")
    cmd = [sys.executable, AGENT, "{prompt}"]
    spec = parse_tree({"task": "t", "nodes": {
        "attempt": {"agent": "claude-code", "command": cmd,
                    "accept": {"command": CHECK, "eval_files": ["check_ok.py"],
                               "on_reject": "escalate"}}}})
    tg = TreeGit.start(repo, TREE)
    await run_tree(spec, str(tg.workdir), tree_run=TREE, git=tg)
    tg.finish()
    assert ".gitattributes" not in git(repo, "ls-tree", "--name-only", "axor/tree-abcd1234")
