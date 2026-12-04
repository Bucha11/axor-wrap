"""Where a queued tree works: a git worktree of its own, never the person's checkout.

A tree run records the repository's HEAD (its base) and runs in a worktree at
``<repo>/.axor/worktrees/<tree run>`` on a new branch ``axor/tree-<id>``. The
person's own checkout is not touched — and what is uncommitted there is not in
the tree's worktree either. After each stage the tree's changes are committed
on its branch.

A node run several times side by side with write access (``count > 1``,
``access: write``) gives each run a worktree of its own, next to the tree's
(``<tree run>-<node>-<n>``, branch ``axor/tree-<id>-<node>-<n>``), from the
tree branch's commit at that stage; a run's changes are committed on its branch
when it ends. Every worktree is inside the repository, so its agents share the
repository's sidecar (``client.workspace_root``): the same rules and hooks.

The tree's ``check`` (the owner's own test command) runs in each attempt's
worktree; the node that keeps one names it, and the chosen branch is merged
into the tree branch here (``git merge --no-ff``), not by an agent.
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXCLUDE = "/.axor/worktrees/"
CHECK_TIMEOUT_S = 600.0
CHECK_TAIL = 2048
MAX_DIFF = 200_000
# the plane takes a job's result up to 256 000 bytes of JSON
MAX_RESULT_JSON = 250_000
# a keep node's answer ends with this line: KEEP: <attempt number, from 1>
KEEP_LINE = re.compile(r"KEEP:\s*(\d+)")
_GIT_OPTS = ("-c", "core.longpaths=true", "-c", "commit.gpgsign=false")


class GitError(RuntimeError):
    """git failed; the message is git's own."""


def git(cwd: str | Path, *args: str, check: bool = True, timeout: float = 120) -> str:
    try:
        out = subprocess.run(["git", *_GIT_OPTS, *args], cwd=str(cwd), capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             stdin=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {args[0]}: {exc}") from None
    if check and out.returncode != 0:
        raise GitError(f"git {' '.join(args[:2])}: {(out.stderr or out.stdout).strip()[:400]}")
    return out.stdout.strip() if out.returncode == 0 else ""


def _who(cwd: str | Path) -> list[str]:
    """Commit as the person when git knows who they are, else as axor-wrap."""
    if git(cwd, "config", "user.email", check=False):
        return []
    return ["-c", "user.name=axor-wrap", "-c", "user.email=axor-wrap@localhost"]


def commit_all(cwd: str | Path, message: str, leave: tuple[str, ...] = ()) -> bool:
    """Commit everything in the worktree at ``cwd`` but the paths in
    ``leave``; True when there was something to commit. The repository's own
    commit hooks are not run: nobody is there to answer them."""
    spec = ["--", ".", *(f":(exclude){p}" for p in leave)]
    git(cwd, "add", "-A", *spec)
    if not git(cwd, "diff", "--cached", "--name-only", check=False):
        return False
    git(cwd, *_who(cwd), "commit", "-q", "--no-verify", "-m", message)
    return True


def numstat(cwd: str | Path, a: str, b: str) -> list[dict]:
    out = []
    for line in git(cwd, "diff", "--numstat", "--no-renames", a, b, check=False).splitlines():
        added, removed, path = (line.split("\t", 2) + ["", ""])[:3]
        out.append({"path": path, "added": int(added) if added.isdigit() else 0,
                    "removed": int(removed) if removed.isdigit() else 0})
    return out


def total(stat: list[dict]) -> dict:
    return {"files": len(stat), "added": sum(s["added"] for s in stat),
            "removed": sum(s["removed"] for s in stat)}


def diff_text(cwd: str | Path, a: str, b: str, limit: int = MAX_DIFF) -> str:
    text = git(cwd, "diff", "--no-renames", a, b, check=False, timeout=300)
    if len(text) <= limit:
        return text
    return (text[:limit] + f"\n… cut: the diff is {len(text) // 1000} KB, the first "
            f"{limit // 1000} KB are above — `git diff {a[:12]} {b}` has all of it\n")


def check_argv(command: str) -> list[str]:
    """The owner's check as an argument list — never a shell string."""
    if os.name != "nt":
        return shlex.split(command)
    return [p[1:-1] if len(p) > 1 and p[0] == p[-1] == '"' else p
            for p in shlex.split(command, posix=False)]


def keep_choice(answer: str) -> int | None:
    """The attempt a keep node chose: its answer's last line is ``KEEP: <n>``
    (``n`` from 1). Anything else is no choice."""
    lines = [s.strip() for s in answer.strip().splitlines() if s.strip()]
    if not lines:
        return None
    found = KEEP_LINE.fullmatch(lines[-1].strip("`*_ ").strip())
    return int(found.group(1)) if found else None


@dataclass
class Attempt:
    node: str
    run: int                      # 1..count
    branch: str
    path: Path
    fork: str                     # the tree branch's commit it started from
    workdir: Path                 # where its agent works (the job's folder in it)
    head: str = ""
    stat: list = field(default_factory=list)
    check: dict | None = None
    chosen: bool = False
    removed: bool = False

    def view(self) -> dict:
        return {"node": self.node, "run": self.run, "branch": self.branch,
                "stat_total": total(self.stat), "check": self.check, "chosen": self.chosen}


class TreeGit:
    """One tree run's branch and worktrees. ``start`` makes them; the tree
    runs in ``workdir``; ``finish`` commits and says what changed."""

    def __init__(self, repo: Path, tree_run: str, base: str, path: Path, sub: str,
                 check: str = "", codex: bool = False) -> None:
        self.repo, self.tree_run, self.base, self.path = repo, tree_run, base, path
        self.short = tree_run.removeprefix("tree-")
        self.branch = f"axor/tree-{self.short}"
        self.sub = sub
        self.workdir = path / sub if sub else path
        self.check = check
        self.codex = codex
        self.attempts: dict[str, list[Attempt]] = {}
        self.notes: list[str] = []
        self._ours: dict[Path, tuple[str, ...]] = {}

    @classmethod
    def start(cls, folder: Path, tree_run: str, *, check: str = "",
              codex: bool = False) -> TreeGit:
        from axor_wrap.folders import git_init

        folder = Path(folder)
        notes = []
        if not git(folder, "rev-parse", "--is-inside-work-tree", check=False):
            if not git_init(folder):
                raise GitError(f"{folder} is not a git repository and git could not make it "
                               "one — install git, or run `git init` there")
            notes.append(f"{folder} was not a git repository: it was made one, with an empty "
                         "first commit — its files are not in it, so the tree started from "
                         "an empty folder")
        elif not git(folder, "rev-parse", "--verify", "-q", "HEAD", check=False):
            git_init(folder)        # a repository with no commit: one to branch from
        top = Path(git(folder, "rev-parse", "--show-toplevel"))
        sub = os.path.relpath(Path(folder).resolve(), top.resolve())
        sub = "" if sub == "." or sub.startswith("..") else sub
        base = git(top, "rev-parse", "HEAD")
        exclude = Path(git(top, "rev-parse", "--path-format=absolute", "--git-path",
                           "info/exclude"))
        try:
            have = exclude.read_text(encoding="utf-8").splitlines()
        except OSError:
            have = []
        if EXCLUDE not in have:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with open(exclude, "a", encoding="utf-8") as fh:
                fh.write(("\n" if have and have[-1] else "") + EXCLUDE + "\n")
        path = top / ".axor" / "worktrees" / tree_run
        self = cls(top, tree_run, base, path, sub, check=check, codex=codex)
        self.notes = notes
        if git(top, "status", "--porcelain", "--untracked-files=normal", check=False):
            self.notes.append(f"uncommitted changes in {top} are not part of this run: the "
                              f"tree started from the last commit ({base[:8]})")
        self._add(path, self.branch, base)
        return self

    def _add(self, path: Path, branch: str, start: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        git(self.repo, "worktree", "add", "-q", "-b", branch, str(path), start)
        if self.codex:
            # Codex reads its hooks from the project it runs in: a worktree gets
            # them, and they are never committed when the repository has none
            from axor_wrap.agents.install import config_path, install

            hooks = config_path("codex", path, user=False)
            if not hooks.exists():
                install("codex", path)
                self._ours[path] = (hooks.relative_to(path).as_posix(),)

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD")

    def commit_stage(self, names: list[str]) -> None:
        commit_all(self.path, f"axor {self.tree_run}: {', '.join(names)}",
                   self._ours.get(self.path, ()))

    # ── a node run side by side, one worktree per run ───────────────────────

    def start_attempts(self, node: str, count: int) -> list[Attempt]:
        fork = self.head()
        made = []
        for n in range(1, count + 1):
            path = self.path.parent / f"{self.tree_run}-{node}-{n}"
            branch = f"{self.branch}-{node}-{n}"
            self._add(path, branch, fork)
            made.append(Attempt(node, n, branch, path, fork,
                                path / self.sub if self.sub else path))
        self.attempts[node] = made
        return made

    async def collect(self, node: str) -> list[Attempt]:
        """Each run's changes committed on its branch; the check run in each."""
        for a in self.attempts.get(node, []):
            commit_all(a.path, f"axor {self.tree_run}: {node} {a.run}",
                       self._ours.get(a.path, ()))
            a.head = git(a.path, "rev-parse", "HEAD")
            a.stat = numstat(self.repo, a.fork, a.head)
            if self.check:
                a.check = await run_check(self.check, a.workdir)
        return self.attempts.get(node, [])

    def diff(self, a: Attempt, limit: int = MAX_DIFF) -> str:
        return diff_text(self.repo, a.fork, a.head or a.branch, limit)

    def merge(self, a: Attempt) -> bool:
        """The chosen attempt merged into the tree branch; False on a conflict
        (the merge is undone)."""
        self.commit_stage([f"before keeping {a.node} {a.run}"])
        msg = f"Keep {a.node} {a.run} of {self.tree_run} ({a.branch})"
        try:
            git(self.path, *_who(self.path), "merge", "--no-ff", "--no-verify", "-q",
                "-m", msg, a.branch)
        except GitError:
            git(self.path, "merge", "--abort", check=False)
            return False
        return True

    def remove(self, node: str) -> None:
        """The attempts' worktrees go; their branches stay."""
        for a in self.attempts.get(node, []):
            if a.removed:
                continue
            try:
                git(self.repo, "worktree", "remove", "--force", str(a.path))
                a.removed = True
            except GitError as exc:
                self.notes.append(f"the worktree of {node} {a.run} could not be removed ({exc})")
        git(self.repo, "worktree", "prune", check=False)

    # ── after the run ────────────────────────────────────────────────────────

    def finish(self) -> dict:
        """Everything committed on the tree branch; the job's result."""
        try:
            self.commit_stage(["the end of the run"])
        except GitError as exc:
            self.notes.append(f"the last changes could not be committed ({exc})")
        for node in list(self.attempts):
            self.remove(node)
        head = git(self.path, "rev-parse", "HEAD", check=False) or self.base
        result: dict[str, Any] = {
            "branch": self.branch, "base": self.base, "head": head,
            "stat": numstat(self.repo, self.base, head),
            "diff": diff_text(self.repo, self.base, head),
            "attempts": [a.view() for runs in self.attempts.values() for a in runs],
            "notes": list(self.notes)}
        return fit(result)


def fit(result: dict) -> dict:
    """Within what the plane takes: the diff is cut further, then the file list."""
    import json

    size = len(json.dumps(result))
    if size <= MAX_RESULT_JSON:
        return result
    over = size - MAX_RESULT_JSON
    diff = result["diff"]
    keep = max(0, len(diff) - over * 2 - 200)   # escaping makes JSON longer than text
    result["diff"] = diff[:keep] + ("\n… cut to fit the result: `git diff "
                                    f"{result['base'][:12]} {result['branch']}` has all of it\n")
    if len(json.dumps(result)) > MAX_RESULT_JSON:
        result["diff"] = ""
        n = len(result["stat"])
        while n and len(json.dumps(result)) > MAX_RESULT_JSON:
            n //= 2
            result["stat"] = result["stat"][:n]
        result["notes"].append("the diff and part of the file list did not fit the result: "
                               f"the branch {result['branch']} has them")
    return result


async def run_check(command: str, cwd: Path, timeout: float = CHECK_TIMEOUT_S) -> dict:
    """The owner's check in ``cwd``: {ok, tail} — the last 2 KB of its output."""
    from axor_wrap.windows import cli_argv

    try:
        argv = check_argv(command)
    except ValueError as exc:
        return {"ok": False, "tail": f"the check could not be read: {exc}"}
    if not argv:
        return {"ok": False, "tail": "the check is empty"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *cli_argv(argv), cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as exc:
        return {"ok": False, "tail": f"{argv[0]} could not start: {exc}"}
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "tail": f"the check timed out after {timeout:.0f}s"}
    text = out.decode("utf-8", errors="replace")
    return {"ok": proc.returncode == 0, "tail": text[-CHECK_TAIL:]}
