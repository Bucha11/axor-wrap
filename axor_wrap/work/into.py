"""``deliver: into``: the work goes into the working copy it was asked from,
a Gnomish stage's (outside-tools §6.3). Only the Gnomish executor asks for it.

The work starts at the commit that working copy had when it was submitted
(``into_base``). After the last checks passed, its branch there is moved on
by one commit holding the work, when nothing changed under it: the copy is
clean, its branch is the one it had, and its head is that commit still, or
that commit with only Gnomish's own commits above it, which it writes while
the stage waits (``gnomish: pending``, under ``.gnomish-task/``). Gnomish
takes a stage's commits only with one parent each, so the program's merges
are not brought in as they are: the one commit has the program's tree, with
Gnomish's record of the task as the copy has it now.

The copy is a folder Gnomish's agents wrote to: git runs there on the
repository the checkout knows it by (agents/safe_git), never on what its
``.git`` says.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from axor_wrap.agents import safe_git

CHANGED = "the stage's working copy changed under it"
TASK = ".gnomish-task/"                   # Gnomish's record of the task: none of axor's to change
THEIRS = ("gnomish: pending ", "gnomish: pending-snapshot ")     # what Gnomish commits while a stage waits
WORK, HEAD = "Axor-Work", "Axor-Head"     # the trailers that say which item a commit holds


class _Git:
    def __init__(self, checkout: str, copy: str) -> None:
        self.copy, self.agents = copy, True
        try:
            safe_git.adopt(checkout, copy)
        except (safe_git.NotPinned, OSError, subprocess.SubprocessError):
            if os.path.realpath(copy) != os.path.realpath(checkout):
                raise
            self.agents = False                       # the person's own checkout: their git runs there

    def run(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return safe_git.run(self.copy, *args, env=env, agents=self.agents, timeout=120)

    def out(self, *args: str, env: dict | None = None) -> str:
        got = self.run(*args, env=env)
        return got.stdout.strip() if got.returncode == 0 else ""


def copy_of(checkout: str, copy: str) -> tuple[str, str]:
    """(the commit, the branch: refs/heads/…, "" when its head is detached) of
    the working copy now; ValueError when it has none."""
    try:
        git = _Git(checkout, copy)
    except (safe_git.NotPinned, OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{copy} is no worktree of {checkout}: {exc}") from None
    at = git.out("rev-parse", "--verify", "-q", "HEAD^{commit}")
    if not at:
        raise ValueError(f"{copy} has no commit to start from")
    return at, git.out("symbolic-ref", "-q", "HEAD")


def start(checkout: str, branch: str, at: str) -> str:
    """The program's branch, made at ``at`` when it is not there yet: ``at``."""
    have = safe_git.run(checkout, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").stdout.strip()
    if not have:
        made = safe_git.run(checkout, "branch", "--no-track", "--", branch, at)
        if made.returncode:
            raise RuntimeError(f"{branch} was not made at {at}: {made.stderr.strip()[:300]}")
    return at


def _trailers(git: _Git, commit: str) -> dict[str, str]:
    said = git.out("log", "-1", "--format=%(trailers:only,unfold)", commit)
    return {k.strip(): v.strip() for k, _, v in (x.partition(":") for x in said.splitlines()) if v}


def _paths(git: _Git, since: str, to: str) -> list[str]:
    return [p for p in git.out("diff", "--no-renames", "--name-only", "-z", since, to).split("\0") if p]


def _gnomish_only(git: _Git, base: str, now: str) -> bool:
    """Whether everything above ``base`` up to ``now`` is Gnomish's own, of a stage that waits."""
    if git.run("merge-base", "--is-ancestor", base, now).returncode:
        return False
    for line in git.out("rev-list", "--format=%P%x09%s", "--no-commit-header", f"{base}..{now}").splitlines():
        parents, _, subject = line.partition("\t")
        if len(parents.split()) != 1 or not subject.startswith(THEIRS):
            return False
    return all(p.startswith(TASK) for p in _paths(git, base, now))


def put(checkout: str, item: dict, head: str) -> tuple[str, str]:
    """``head``, checked, into the item's working copy: ("", the commit its
    branch is at now), or (why not, "")."""
    copy, base, branch = item["checkout"], item.get("into_base") or "", item.get("into_ref") or ""
    try:
        git = _Git(checkout, copy)
    except (safe_git.NotPinned, OSError, subprocess.SubprocessError):
        return f"{CHANGED}: {copy} is no worktree of this repository any more", ""
    now = git.out("rev-parse", "--verify", "-q", "HEAD^{commit}")
    if not now or not base:
        return f"{CHANGED}: it has no commit", ""
    if git.out("symbolic-ref", "-q", "HEAD") != branch:
        return f"{CHANGED}: it is on another branch now", ""
    held = _trailers(git, now)
    if held.get(WORK) == item["id"] and held.get(HEAD) == head:
        return "", now                                # put there before a restart
    git.run("update-index", "-q", "--refresh")
    if git.run("status", "--porcelain").stdout.strip():
        return f"{CHANGED}: it has changes nobody committed", ""
    if now != base and not _gnomish_only(git, base, now):
        return f"{CHANGED}: its branch has commits that are not Gnomish's own", ""
    if mine := [p for p in _paths(git, base, head) if p.startswith(TASK)]:
        return (f"axor's work changed {', '.join(mine[:5])}, Gnomish's record of the task: "
                "it was not put into the stage's working copy"), ""
    with tempfile.TemporaryDirectory(prefix="axor-into-") as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if git.run("read-tree", now, env=index).returncode or git.run(
                "read-tree", "-m", "-i", "--aggressive", base, now, head, env=index).returncode:
            return f"{CHANGED}: the work and the copy could not be put together", ""
        tree = git.out("write-tree", env=index)
    if not tree:
        return f"{CHANGED}: the work and the copy change the same files", ""
    title = " ".join(str(item.get("title") or "the stage's work").split())[:90]
    who = [] if git.out("config", "user.email") else ["-c", "user.name=axor-wrap", "-c", "user.email=axor-wrap@localhost"]
    message = (f"axor: {title}\n\nThe work of axor's factory ({item['id']}); every check passed at {head}.\n\n"
               f"{WORK}: {item['id']}\n{HEAD}: {head}\n")
    new = git.out(*who, "commit-tree", tree, "-p", now, "-m", message)
    if not new:
        return "the commit with the work could not be written in the stage's working copy", ""
    if git.run("read-tree", "-m", "-u", now, new).returncode:
        return f"{CHANGED}: its files changed while the work was put in", ""
    moved = git.run("update-ref", "-m", f"axor: {item['id']}", *([branch] if branch else ["--no-deref", "HEAD"]), new, now)
    if moved.returncode:
        git.run("read-tree", "-m", "-u", new, now)    # its files as they were: the branch moved meanwhile
        return f"{CHANGED}: its branch moved while the work was put in", ""
    return "", new
