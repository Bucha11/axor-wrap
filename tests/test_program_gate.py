"""Plan PG4, PG5 on a laptop: the program gate trains members' heads into the
integration branch, one at a time, and it never breaks."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from axor_core.kernel import program as pg

from axor_wrap.agents.program_gate import Candidate, ProgramGateRunner, command_check

PROGRAM = {
    "kind": "program", "org": "acme", "doc_id": "program/auth", "seq": 1, "issued_at": 1,
    "not_after": 2**40, "namespace": "program/auth", "scope": {"program": "auth"},
    "program": {"id": "auth", "feature": "SSO", "repo": "acme/app"},
    "route": {"route_id": "auth", "version": 1, "gates": [
        {"id": "api", "world": [{"kind": "tests_pass", "args": {"path": "server"}}]},
        {"id": "ui", "world": [{"kind": "tests_pass", "args": {"path": "web"}}]},
        {"id": "ship", "after": ["api", "ui"],
         "world": [{"kind": "approved_by", "args": {"who": "ada"}}]}]},
    "ceiling": {"protected_paths": ["check.py"]},
    "workstreams": {
        "api": {"paths": ["server/**"], "gates": ["api"], "members": ["ada"],
                "fallback_member": "bob"},
        "ui": {"paths": ["web/**"], "gates": ["ui"], "members": ["bob"],
               "fallback_member": "ada"}},
    "members": {"ada": {"operator": "ada", "workstreams": ["api"]},
                "bob": {"operator": "bob", "workstreams": ["ui"]}}}
# the program's check: server and web must not both turn their flag on
CHECK = "import os, sys; sys.exit(os.path.exists('server/on') and os.path.exists('web/on'))\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c",
                           "user.email=t@t", *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _commit(repo: Path, branch: str, files: dict[str, str], start: str = "main") -> str:
    _git(repo, "checkout", "-q", "-B", branch, start)
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", branch)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return sha


@pytest.fixture
def gate(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "check.py").write_text(CHECK)
    (repo / "server").mkdir()
    (repo / "web").mkdir()
    (repo / "server" / "a.py").write_text("")
    (repo / "web" / "a.ts").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "program/auth")
    program = pg.parse_program(PROGRAM)
    assert isinstance(program, pg.Program), program
    holders = {"api": "ada", "ui": "bob"}
    runner = ProgramGateRunner(program, repo, command_check([sys.executable, "check.py"]),
                               holder=holders.get,
                               admitted={"ada": "sha256:a", "bob": "sha256:b"}.get)
    return repo, runner, holders


def test_pg5_2_two_heads_that_break_together_are_caught_and_integration_never_breaks(gate):
    repo, runner, _ = gate
    ada = _commit(repo, "ada", {"server/on": "1"})
    bob = _commit(repo, "bob", {"web/on": "1"})
    first, second = runner.train([
        Candidate("ada", "api", ada, spawn_digests=("sha256:a",)),
        Candidate("bob", "ui", bob, spawn_digests=("sha256:b",), claimed=("ui",))])
    assert first.merged and not second.merged
    assert runner.head() == first.head
    assert second.cases and second.cases[0]["peer"] == "bob"     # bob claimed ui: refuted
    tree = _git(repo, "ls-tree", "-r", "--name-only", runner.head()).split()
    assert "server/on" in tree and "web/on" not in tree


def test_checks_run_ahead_of_their_turn_decide_as_they_would_in_it(gate, monkeypatch):
    repo, runner, _ = gate
    ran, check = [], runner.check

    def counted(tree, name, *report):
        ran.append(_git(tree, "rev-parse", "HEAD"))
        return check(tree, name, *report)

    counted.reports = True
    runner.check = counted
    good = [Candidate("ada", "api", _commit(repo, "ada", {"server/on": "1"}), spawn_digests=("sha256:a",)),
            Candidate("bob", "ui", _commit(repo, "bob", {"web/b": "1"}), spawn_digests=("sha256:b",))]
    runner.ahead(good)
    runner.ahead(good)                                                # asked again, not run again
    assert len(ran) == 2 and _git(repo, "rev-parse", "program/auth") == _git(repo, "rev-parse", "main")
    first, second = runner.train(good)
    assert (first.merged, second.merged) == (True, True) and {first.head, second.head} == set(ran[:2])
    assert ran[2:] in ([], [_git(repo, "rev-parse", "main")])        # none again but the base's, for its tests

    bad = [Candidate("bob", "ui", _commit(repo, "bob2", {"web/on": "1"}), spawn_digests=("sha256:b",)),
           Candidate("ada", "api", _commit(repo, "ada2", {"server/c": "1"}), spawn_digests=("sha256:a",))]
    runner.ahead(bad)
    first, second = runner.train(bad)
    assert not first.merged and second.merged                         # its head is another one now: checked by itself
    assert ran[-1] == second.head and "web/on" not in _git(repo, "ls-tree", "-r", "--name-only", runner.head())


def test_pg5_1_work_outside_the_workstream_needs_the_owner_s_review(gate):
    repo, runner, _ = gate
    sha = _commit(repo, "bob2", {"web/b.ts": "x", "server/b.py": "x"})
    got = runner.one(Candidate("bob", "ui", sha, spawn_digests=("sha256:b",)))
    assert not got.merged and got.reasons == ["server/b.py is api's: it needs a review from api"]
    ok = runner.one(Candidate("bob", "ui", sha, spawn_digests=("sha256:b",),
                              reviewed_by=("api",)))
    assert ok.merged


def test_pg8_pg2_only_the_leg_s_holder_under_its_admitted_spec_gets_in(gate):
    repo, runner, holders = gate
    sha = _commit(repo, "dave", {"web/c.ts": "x"})
    holders["ui"] = "ada"                                 # bob's leg moved: his push is late
    assert "does not hold" in runner.one(
        Candidate("bob", "ui", sha, spawn_digests=("sha256:b",))).reasons[0]
    holders["ui"] = "bob"
    assert "not admitted" in runner.one(
        Candidate("bob", "ui", sha, spawn_digests=("sha256:x",))).reasons[0]


def test_pg5_a_conflict_goes_back_naming_the_files(gate):
    repo, runner, _ = gate
    one = _commit(repo, "one", {"web/a.ts": "one"})
    two = _commit(repo, "two", {"web/a.ts": "two"})
    assert runner.one(Candidate("bob", "ui", one, spawn_digests=("sha256:b",))).merged
    got = runner.one(Candidate("bob", "ui", two, spawn_digests=("sha256:b",)))
    assert not got.merged and got.conflicts == ["web/a.ts"]
    assert not _git(repo, "worktree", "list").count("program-gate-")


def test_a_moved_file_shows_both_paths_and_a_flag_in_a_sha_is_refused(gate):
    repo, runner, _ = gate
    _git(repo, "checkout", "-q", "-B", "mv", "main")
    _git(repo, "mv", "server/a.py", "web/moved.py")
    _git(repo, "commit", "-q", "-m", "mv")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    got = runner.one(Candidate("bob", "ui", sha, spawn_digests=("sha256:b",)))
    assert got.reasons == ["server/a.py is api's: it needs a review from api"]
    for bad in (Candidate("bob", "ui", "--upload-pack=x", spawn_digests=("sha256:b",)),
                Candidate("bob", "ui", sha, fetch="--upload-pack=x",
                          spawn_digests=("sha256:b",))):
        assert "full commit id" in runner.one(bad).reasons[0]


def test_a_check_that_could_never_start_is_said_before_any_agent_works(tmp_path):
    from axor_wrap.agents.program_gate import cannot_start

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    script = tmp_path / "check.sh"
    script.write_text("#!/bin/sh\n")
    assert "not committed" in cannot_start(["./check.sh"], tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "add", "check.sh"], check=True)
    assert cannot_start(["./check.sh"], tmp_path) is None
    assert cannot_start(["sh", "-c", "exit 1"], tmp_path) is None     # it runs; that it fails is the agents' work
    if not (shutil.which("bwrap") or shutil.which("sandbox-exec")):
        return
    assert "not found" in cannot_start(["/no/such/python", "-m", "pytest"], tmp_path)
    assert "no module nosuchmod" in cannot_start([sys.executable, "-m", "nosuchmod"], tmp_path)
    assert cannot_start([sys.executable, "-m", "pytest", "-q"], tmp_path) is None


@pytest.mark.skipif(not (shutil.which("bwrap") or shutil.which("sandbox-exec")),
                    reason="no sandbox on this machine")
def test_pg4_a_member_s_check_never_sees_the_owner_s_keys(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".axor").mkdir(parents=True)
    (home / ".axor" / "keys.json").write_text("{}")
    (home / "work").mkdir()
    (home / ".gitconfig").write_text("[credential]")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AXOR_SECRET_TOKEN", "x")
    # the scratch folder a check may write in: nobody's home is inside it
    (tmp_path / "scratch").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))
    tree = tmp_path / "tree"
    tree.mkdir()
    probe = ("import os, pathlib, sys\n"
             "seen = os.path.exists(os.path.expanduser('~/.axor/keys.json'))"
             " or os.path.exists(os.path.expanduser('~/.gitconfig'))\n"
             "env = 'AXOR_SECRET_TOKEN' in os.environ\n"
             "try:\n"
             f"    pathlib.Path({str(home / 'work' / 'x')!r}).write_text('x'); wrote = True\n"
             "except OSError:\n"
             "    wrote = False\n"
             "pathlib.Path('ok').write_text('x')\n"
             "sys.exit(1 if seen or env or wrote else 0)\n")
    assert not command_check([sys.executable, "-c", probe], sandbox=False)(tree, "g")[0]
    passed, saw = command_check([sys.executable, "-c", probe])(tree, "g")
    assert passed, saw
    assert (tree / "ok").exists()
