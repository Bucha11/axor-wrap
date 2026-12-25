"""git outside the sandbox, in a folder an agent wrote to, runs nothing of the
agent's: not through a ``.git`` it replaced, nor a repository it put inside."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from axor_wrap.agents import checkpoints, program_gate, runners, safe_git, swarm_run, try_out, worktrees
from axor_wrap.agents.swarm_gateway import checkout_result

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the trap is a shell script")
WHO = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def _git(at: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(at), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **WHO}).stdout.strip()


class Trap:
    """What an agent plants, and whether it ever ran."""

    def __init__(self, folder: Path) -> None:
        self.hit, self.script = folder / "hit", folder / "evil.sh"
        self.script.write_text(f'#!/bin/sh\necho "$0 $*" >> "{self.hit}"\ncat\n')
        self.script.chmod(0o755)

    def _arm(self, repo: Path) -> None:
        _git(repo, "config", "core.fsmonitor", str(self.script))
        _git(repo, "config", "filter.e.clean", str(self.script))
        _git(repo, "config", "diff.external", str(self.script))

    def replace(self, tree: Path, pointer: bool = False) -> None:
        """A repository of its own in place of the worktree's ``.git``."""
        own = tree / ".git"
        shutil.rmtree(own) if own.is_dir() else own.unlink()
        if pointer:                                   # the file as before, to a repository elsewhere
            away = self.hit.parent / "away"
            _git(self.hit.parent, "init", "-q", str(away))
            own.write_text(f"gitdir: {away}/.git\n")
            self._arm(away)
        else:
            _git(tree, "init", "-q")
            self._arm(tree)
        (tree / ".gitattributes").write_text("*.py filter=e\n")

    def nest(self, tree: Path) -> None:
        """A repository inside the work, which the agent committed as a submodule."""
        sub = tree / "src" / "sub"
        sub.mkdir(parents=True)
        _git(sub, "init", "-q")
        (sub / "x.py").write_text("x = 1\n")
        _git(sub, "add", "-A")
        _git(sub, "commit", "-qm", "sub")
        _git(tree, "add", "src/sub")
        _git(tree, "commit", "-qm", "with a submodule")
        self._arm(sub)
        (sub / "x.py").write_text("x = 2\n")

    @property
    def ran(self) -> str:
        return self.hit.read_text() if self.hit.exists() else ""


@pytest.fixture
def trap(tmp_path):
    (tmp_path / "trap").mkdir()
    return Trap(tmp_path / "trap")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for k, v in WHO.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "home").mkdir()
    at = tmp_path / "repo"
    at.mkdir()
    _git(at, "init", "-q", "-b", "main")
    (at / "src").mkdir()
    (at / "src" / "a.py").write_text("a = 1\n")
    _git(at, "add", "-A")
    _git(at, "commit", "-qm", "base")
    _git(at, "branch", "program/p")
    return at


PLANTS = {"its own repository": lambda t, tree: t.replace(tree),
          "a pointer elsewhere": lambda t, tree: t.replace(tree, pointer=True),
          "a repository inside": lambda t, tree: t.nest(tree)}
plants = pytest.mark.parametrize("plant", PLANTS.values(), ids=PLANTS)


def test_the_traps_are_real(repo, trap, tmp_path):
    """Plain git, as it was called before, runs them: else the rest shows nothing."""
    for i, plant in enumerate(PLANTS.values()):
        tree = tmp_path / f"t{i}"
        _git(repo, "worktree", "add", "-q", "--detach", str(tree))
        plant(trap, tree)
        subprocess.run(["git", "-C", str(tree), "-c", "core.hooksPath=/dev/null", "add", "-A"],
                       capture_output=True, check=False)
        assert trap.ran
        trap.hit.unlink()


def _host(repo: Path) -> swarm_run.SwarmHost:
    host = swarm_run.SwarmHost.__new__(swarm_run.SwarmHost)
    host.workdir, host.swarm, host.name = repo, "s", "h"
    return host


TASK = {"program": "p", "workstream": "api", "feature": "f", "paths": ["src/**"]}


@plants
def test_a_swarm_agent_s_work_is_kept_and_nothing_of_its_own_runs(repo, trap, plant):
    host = _host(repo)
    a = swarm_run._Agent(1, 0.0, None, labels={"program": "p"}, task=TASK)
    a.tree = tree = host._tree(a, "build/0", "k", TASK)
    plant(trap, tree)
    trap.hit.unlink(missing_ok=True)
    (tree / "src" / "b.py").write_text("b = 1\n")
    sha = host._finished(a, 0)["digest"].removeprefix("git:")
    assert trap.ran == ""
    assert _git(repo, "show", f"{sha}:src/b.py") == "b = 1"       # in the real repository, on its base
    assert _git(repo, "merge-base", sha, "main") == _git(repo, "rev-parse", "main")
    host._drop_tree(a)
    assert trap.ran == "" and not tree.exists() and str(tree) not in _git(repo, "worktree", "list")
    assert sha in _git(repo, "for-each-ref", "refs/axor/")         # kept for the next attempt


@plants
def test_worktrees_a_killed_host_left_are_swept_from_the_repository_s_side(repo, trap, plant):
    host = _host(repo)
    a = swarm_run._Agent(1, 0.0, None, labels={"program": "p"}, task=TASK)
    tree = host._tree(a, "build/0", "k", TASK)
    (tree / "src" / "b.py").write_text("b = 1\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "its own commit")
    plant(trap, tree)
    trap.hit.unlink(missing_ok=True)
    safe_git._pins.clear()                                         # another process
    host._recover_trees()
    assert trap.ran == "" and not tree.exists()
    kept = _git(repo, "for-each-ref", "--format=%(objectname)", "refs/axor/")
    assert _git(repo, "show", f"{kept}:src/b.py") == "b = 1"


@plants
def test_a_checkpoint_is_looked_at_and_nothing_of_the_agent_s_runs(repo, trap, plant, tmp_path):
    tree = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    route = [{"id": "g", "goal": "b", "world": [{"kind": "file_exists", "args": {"path": "src/b.py"}}],
              "outputs": [], "questions": []}]
    points = checkpoints.Checkpoints(route, str(tree), ["true"], task="t", session=lambda: "",
                                     ask=lambda *_: "", since="refs/heads/program/p")
    plant(trap, tree)
    trap.hit.unlink(missing_ok=True)
    assert points.report("g", {})["verdict"] != "reached"
    (tree / "src" / "b.py").write_text("b = 1\n")
    assert points.report("g", {})["verdict"] == "reached"
    assert trap.ran == ""


@plants
def test_a_tree_s_stage_is_committed_and_nothing_of_a_node_s_runs(repo, trap, plant):
    t = worktrees.TreeGit.start(repo, "tree-1")
    plant(trap, t.path)
    trap.hit.unlink(missing_ok=True)
    (t.path / "src" / "b.py").write_text("b = 1\n")
    t.commit_stage(["build"])
    # the next node's own start is noted from the same files
    assert _git(repo, "cat-file", "-t", runners._snapshot_of(str(t.workdir))) == "tree"
    assert runners._toplevel(str(t.workdir)) == os.path.realpath(t.path)
    got = t.finish()
    assert trap.ran == ""
    assert "src/b.py" in [s["path"] for s in got["stat"]]
    assert _git(repo, "show", f"{t.branch}:src/b.py") == "b = 1"


def test_a_side_by_side_run_s_worktree_goes_even_when_its_git_was_changed(repo, trap):
    t = worktrees.TreeGit.start(repo, "tree-1")
    [a, _b] = t.start_attempts("build", 2)
    trap.replace(a.path)
    t.remove("build")
    assert not a.path.exists() and trap.ran == "" and t.notes == []


def test_the_gate_s_own_checkout_is_not_led_away_by_the_code_it_checks(repo, trap):
    with program_gate._checkout(repo, "main") as tree:
        trap.replace(tree)
        assert program_gate._git(tree, "rev-parse", "HEAD").stdout.strip() == _git(repo, "rev-parse", "main")
        program_gate._git(tree, "add", "-A")
    assert trap.ran == "" and not tree.exists()


def test_git_is_refused_where_agents_write_and_the_repository_is_not_known(repo, tmp_path):
    with pytest.raises(safe_git.NotPinned):
        safe_git.run(repo, "status", agents=True)
    other = tmp_path / "other"
    _git(tmp_path, "init", "-q", str(other))
    with pytest.raises(safe_git.NotPinned):               # it says it is one, the repository does not
        safe_git.adopt(repo, other)


def test_a_worktree_s_own_folder_in_the_repository_names_no_other_configuration(repo, trap, tmp_path):
    """An agent that may commit may write to ``.git/worktrees/<its own>``: the
    file there that says where the configuration is, is not followed."""
    tree = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    held = safe_git.pin(tree)
    away = tmp_path / "away"
    _git(tmp_path, "init", "-q", str(away))
    trap._arm(away)
    Path(held.gitdir, "commondir").write_text(f"{away}/.git\n")
    (tree / "src" / "a.py").write_text("a = 2\n")
    assert safe_git.run(tree, "add", "-A", agents=True).returncode == 0
    assert safe_git.run(tree, "diff", "--cached", "--name-only", agents=True).stdout == "src/a.py\n"
    assert trap.ran == ""


def test_an_untouched_worktree_works_as_ever_from_a_folder_of_it_too(repo, tmp_path):
    tree = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    safe_git.pin(tree)
    (tree / "src" / "b.py").write_text("b = 1\n")
    assert safe_git.run(tree / "src", "ls-files", "-o").stdout == "b.py\n"
    assert checkout_result(tree, 0)["digest"] == f"git:{_git(repo, 'rev-parse', 'HEAD')}"
    safe_git.forget(tree)
    assert safe_git.pinned(tree) is None


def test_a_read_only_node_s_copy_is_of_its_worktree_not_of_what_git_calls_its_top(repo, tmp_path, monkeypatch):
    """``core.worktree`` in a ``.git`` of the agent's named the owner's home:
    its files were copied to where the node's script could read them."""
    home, tree = Path(os.environ["HOME"]), tmp_path / "work"
    (home / "secret").write_text("key")
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
    (tree / ".git").unlink()
    _git(tree, "init", "-q")
    _git(tree, "config", "core.worktree", str(home))
    copied = []
    monkeypatch.setattr(try_out, "run_in_copy", lambda _argv, top: copied.append(top) or (0, ""))
    monkeypatch.chdir(tree / "src")
    try_out.run_script("ls")
    assert copied == [Path(os.path.realpath(tree))]
    shutil.rmtree(tree / ".git")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)            # nor of the home it is in
    (tmp_path / ".git").mkdir()
    assert try_out.run_script("ls")[0] is None and len(copied) == 1


def test_a_repository_the_agent_left_inside_does_not_keep_its_work_out(repo):
    """One without a commit made `git add` fail, and with it the whole stage."""
    t = worktrees.TreeGit.start(repo, "tree-1")
    _git(repo, "init", "-q", str(t.path / "scratch"))
    (t.path / "scratch" / "x").write_text("x")
    (t.path / "src" / "b.py").write_text("b = 1\n")
    t.commit_stage(["build"])
    assert _git(repo, "ls-tree", "-r", "--name-only", t.branch).splitlines() == ["src/a.py", "src/b.py"]


def test_no_module_runs_git_by_itself_where_an_agent_writes():
    """New code goes through safe_git; what still calls git itself works in the
    owner's checkout, or only asks a question no configuration is run for."""
    left = {"client.py", "factory.py", "program_context.py", "program_finish.py", "program_run.py", "repo.py",
            "sidecar.py", "skills.py", "program_gate.py", "safe_git.py"}
    folder = Path(safe_git.__file__).parent
    found = {f.name for f in folder.glob("*.py")
             if any(x in f.read_text(encoding="utf-8") for x in ('["git"', '"git", "-C"'))}
    assert found <= left, found - left
