"""git in a folder an agent writes to, run outside its sandbox.

git takes programs to run from the repository it finds: ``core.fsmonitor``,
``filter.*.clean``, ``diff.external``. In a linked worktree the way to that
repository is one small file, ``.git``, in the agent's own folder. An agent
that replaces it has our next ``git add`` run a program of its choosing, with
the owner's rights and outside every sandbox.

So the repository of such a folder is noted when the folder is made, before
an agent is in it (:func:`pin`), and named to git from then on: ``.git`` there
is not read again. :func:`adopt` finds it from the repository's side, for a
folder an earlier process made. The configuration is always the repository's
own, never what the folder says it is.

One more way in: a repository *inside* the folder. ``git add`` looks into one
the index already holds as a submodule and runs what its configuration says.
Nothing of ours adds those (:func:`nested`).

A checkout of the owner's is not pinned: there git runs what the owner's own
git runs, but for hooks and a file monitor.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# no hook fires: with a relative core.hooksPath it would be an agent's own file
_OFF = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false")


class NotPinned(OSError):
    """A folder agents write to, whose repository was not noted before."""


@dataclass(frozen=True)
class Pinned:
    work: str                     # the worktree's top
    gitdir: str                   # its own folder in the repository: HEAD, index
    common: str                   # the repository: config, objects, refs


_pins: dict[str, Pinned] = {}


def _keys(tree: str | Path) -> set[str]:
    return {os.path.abspath(tree), os.path.realpath(tree)}


def _common(gitdir: str) -> str:
    try:
        said = Path(gitdir, "commondir").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return gitdir                                 # a checkout of its own, not a linked one
    return os.path.realpath(os.path.join(gitdir, said))


def _note(tree: str | Path, gitdir: str, common: str) -> Pinned:
    held = Pinned(os.path.realpath(tree), gitdir, common)
    for key in _keys(tree):
        _pins[key] = held
    return held


def pin(tree: str | Path) -> Pinned:
    """Note the repository of ``tree`` as its ``.git`` says now: to be called
    before anything of an agent's has run there."""
    own = Path(tree, ".git")
    if own.is_dir():
        gitdir = os.path.realpath(own)
    else:
        word, _, said = own.read_text(encoding="utf-8").partition(":")
        if word != "gitdir" or not said.strip():
            raise NotPinned(f"{own} names no repository")
        gitdir = os.path.realpath(os.path.join(tree, said.strip()))
    return _note(tree, gitdir, _common(gitdir))


def adopt(repo: str | Path, tree: str | Path) -> Pinned:
    """Note the repository of a worktree an earlier process made, from what
    ``repo`` itself knows of it: an agent may have been in ``tree``."""
    said = run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if not said:
        raise NotPinned(f"{repo} is not a repository")
    common, own = os.path.realpath(said), {os.path.join(key, ".git") for key in _keys(tree)}
    for admin in sorted(Path(common, "worktrees").glob("*")):
        try:
            at = Path(admin, "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if os.path.normpath(os.path.join(admin, at)) in own:
            return _note(tree, str(admin), common)
    raise NotPinned(f"{tree} is no worktree of {repo}")


def forget(tree: str | Path) -> None:
    for key in _keys(tree):
        _pins.pop(key, None)


def pinned(cwd: str | Path) -> Pinned | None:
    """What was noted for the worktree ``cwd`` is in, by its path as written:
    a link the agent put there leads to no other one."""
    at = Path(os.path.abspath(cwd))
    held = next((held for p in (at, *at.parents) if (held := _pins.get(str(p)))), None)
    # the repository itself is in the folder too when that is no linked worktree
    return None if held is None or at.is_relative_to(held.common) else held


def command(cwd: str | Path, *args: str) -> tuple[list[str], dict[str, str]]:
    """(the argv, what its environment needs besides) for git in ``cwd``."""
    held = pinned(cwd)
    if held is None:
        return ["git", "-C", str(cwd), *_OFF, *args], {}
    # GIT_COMMON_DIR over the worktree's own ``commondir`` file: an agent whose
    # sandbox lets it commit may write there too
    return (["git", "-C", str(cwd), "--git-dir", held.gitdir, "--work-tree", held.work, *_OFF, *args],
            {"GIT_COMMON_DIR": held.common})


def run(cwd: str | Path, *args: str, env: Mapping[str, str] | None = None, agents: bool = False,
        timeout: float = 600, **kw: Any) -> subprocess.CompletedProcess:  # noqa: ANN401
    """git in ``cwd``; never raises for its exit code unless ``check``. ``env``
    goes on top of this process's own. ``agents``: agents write there, so it is
    refused unless its repository was noted."""
    if agents and pinned(cwd) is None:
        raise NotPinned(f"the repository of {cwd} is not known: git is not run there")
    argv, more = command(cwd, *args)
    if "input" not in kw:
        kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("check", False)
    if not kw.get("text", True):
        kw.pop("text")
    else:
        kw = {"encoding": "utf-8", "errors": "surrogateescape", **kw}      # any file name
    return subprocess.run(argv, capture_output=True, timeout=timeout,
                          env={**os.environ, **(env or {}), **more}, **kw)


def nested(cwd: str | Path, env: Mapping[str, str] | None = None) -> set[str]:
    """The repositories inside ``cwd``'s worktree, submodules too, relative to
    ``cwd``. Told from the index and by git's own listing, so one that an agent
    puts there a moment later is in no index yet: git does not look into it."""
    held = run(cwd, "ls-files", "-s", "-z", env=env).stdout.split("\0")
    out = {x.split("\t", 1)[1] for x in held if x.startswith("160000 ") and "\t" in x}
    new = run(cwd, "ls-files", "-o", "-z", "--exclude-standard", env=env).stdout.split("\0")
    return out | {x.rstrip("/") for x in new if x.endswith("/")}


def but(paths: Iterable[str]) -> list[str]:
    """Pathspecs that leave ``paths`` out."""
    return [f":(exclude,literal){p}" for p in sorted(paths)]


def top_of(cwd: str | Path) -> str:
    """The top of the worktree ``cwd`` is in, "" for none: found by its
    ``.git``, not asked of git, whose answer (``core.worktree``) may be the
    agent's. Never the home folder or one above it."""
    at, home = Path(os.path.realpath(cwd)), Path(os.path.realpath(Path.home()))
    for p in (at, *at.parents):
        if p == home or p in home.parents:
            return ""
        if os.path.lexists(p / ".git"):
            return str(p)
    return ""
