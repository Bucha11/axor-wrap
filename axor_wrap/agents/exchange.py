"""Code between two computers, through the remote both have.

A lead (agents/lead_run) gives a piece to another computer's swarm. What the
piece builds on is on the lead's own branch, which is on its computer alone,
and what comes of it is on the other's. Both go through the repository's
``origin``: neither computer has to reach the other's files.

    refs/axor/share/<program>/<token>/from    the lead's branch as it was then
    refs/axor/share/<program>/<token>/made    what was made of it: one commit

These are no branches. A push there starts no workflow, so what an agent wrote
runs on no CI before the pull request, and the list of branches stays as it
was. Whoever may read the repository can read them. Each is written once, and
both are taken away when the piece is done.

Who works on the piece takes only what is on the remote under the name it was
told: a task may name any commit, and one that is on its computer alone is
nobody else's to see. What it gives back is one commit on that one, without
the history of its worktree, and only when it changed nothing but its files.
"""
from __future__ import annotations

import contextlib
import os
import re
import secrets
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import safe_git

REMOTE = "origin"
NET_S = 120.0
PUT = "_put"                  # in a result that waits here: what is to be sent before it (swarm_gateway)
_REF = r"refs/axor/share/[a-z0-9][a-z0-9._-]{0,63}/[0-9a-f]{16}"
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_QUIET = {"GIT_TERMINAL_PROMPT": "0"}


class Failed(Exception):
    """The code did not get there, or may not go: said to who asked for the piece."""


def start(program: str, head: str) -> dict[str, str]:
    """What a task says of where its work begins and where it goes."""
    at = f"refs/axor/share/{program}/{secrets.token_hex(8)}"
    return {"head": head, "from": f"{at}/from", "made": f"{at}/made"}


def of(task: Mapping[str, Any]) -> dict[str, str] | None:
    """The same, as another computer's task has it; None when it says nothing."""
    said = task.get("start")
    if said is None or isinstance(task.get("review"), dict):
        return None
    if not isinstance(said, dict) or not all(isinstance(said.get(k), str) for k in ("head", "from", "made")) \
            or not _SHA.fullmatch(said["head"]) or not re.fullmatch(f"{_REF}/from", said["from"]) \
            or said["made"] != f"{said['from'][:-5]}/made":
        raise Failed("the task does not say plainly where its work begins")
    return {k: said[k] for k in ("head", "from", "made")}


def _net(repo: str | Path, *args: str) -> str:
    """git over the network: why it failed, "" when it did not."""
    try:
        got = safe_git.run(repo, *args, timeout=NET_S, env=_QUIET)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    return (got.stderr.strip()[-300:] or f"exit {got.returncode}") if got.returncode else ""


def cannot_send(repo: str | Path) -> str:
    """Why nothing could be sent from here ("": it could). Sends nothing."""
    return _net(repo, "push", "--dry-run", "--quiet", "--no-verify", REMOTE, f"HEAD:refs/axor/share/try/{secrets.token_hex(8)}/made")


def put(repo: str | Path, head: str, ref: str) -> None:
    """``head`` at ``ref`` on the remote, where nothing or the same is yet."""
    if why := _net(repo, "push", "--quiet", "--no-verify", f"--force-with-lease={ref}:", REMOTE, f"{head}:{ref}"):
        raise Failed(f"{REMOTE} did not take it: {why}")


def take(repo: str | Path, ref: str, head: str, into: str) -> None:
    """``ref`` of the remote as ``into`` here, when it is at ``head``."""
    if why := _net(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", REMOTE, f"+{ref}:{into}"):
        raise Failed(f"{REMOTE} did not give {ref}: {why}")
    got = safe_git.run(repo, "rev-parse", "--verify", "--quiet", f"{into}^{{commit}}").stdout.strip()
    if got != head:
        safe_git.run(repo, "update-ref", "-d", into)
        raise Failed(f"{REMOTE} has another commit at {ref} than was said")


def one_commit(tree: str | Path, begun: str, paths: Iterable[str], message: str) -> str:
    """What was made in ``tree`` since ``begun``, as one commit on it; ``begun``
    itself when nothing was. :class:`Failed` when other files are changed too."""
    from axor_core.kernel.program_gate import matches

    def git(*args: str, **kw: Any) -> str:  # noqa: ANN401
        got = safe_git.run(tree, *args, agents=True, **kw)
        if got.returncode:
            raise Failed(f"what was made could not be read: {got.stderr.strip()[:200]}")
        return got.stdout

    paths = [str(p) for p in paths]
    changed = [f for f in git("diff", "--no-renames", "--name-only", "-z", begun, "HEAD").split("\0") if f]
    if not changed:
        return begun
    if other := [f for f in changed if not matches(f, paths)]:
        raise Failed(f"files that are not of the piece were changed: {', '.join(other[:8])}")
    who = {f"GIT_{x}_{y}": v for x in ("AUTHOR", "COMMITTER") for y, v in (("NAME", "axor swarm"), ("EMAIL", "swarm@axor.invalid"))}
    return git("commit-tree", "HEAD^{tree}", "-p", begun, "-m", message, env=who).strip()


def drop(repo: str | Path, *starts: Mapping[str, str] | None) -> None:
    """Both names of each go from the remote. Nobody waits for it, and it goes
    on when who asked for it ends: at worst a name stays that nothing reads."""
    refs = [f":{s[k]}" for s in starts if s for k in ("from", "made")]
    if refs:
        argv, more = safe_git.command(repo, "push", "--quiet", "--no-verify", REMOTE, *refs)
        with contextlib.suppress(OSError):
            subprocess.Popen(argv, env={**os.environ, **more, **_QUIET}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
