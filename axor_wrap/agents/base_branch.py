"""The branch a swarm's work starts at and its pull request goes to.

It is the remote's default branch, whatever its name, and as the remote has
it now: the branch of that name on this computer may be weeks old, or hold
commits that are nobody's but its owner's yet. Without a remote it is the
checkout's own.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import NamedTuple

from axor_wrap.agents import safe_git

log = logging.getLogger(__name__)
ASK_S = 60.0
_USUAL = ("main", "master")


class Base(NamedTuple):
    ref: str                      # as git here reads it: origin/master; master where there is no remote
    name: str                     # the branch's own name
    now: bool = True              # False: the remote did not answer, and this is what it last said
    note: str = ""                # what its owner is told of it


def _git(checkout: str | Path, *args: str) -> str | None:
    """What git says, None when it fails or takes too long."""
    try:
        got = safe_git.run(checkout, *args, timeout=ASK_S, env={"GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return None if got.returncode else got.stdout.strip()


def _there(checkout: str | Path, ref: str) -> bool:
    return _git(checkout, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") is not None


def default_name(checkout: str | Path, remote: str = "origin") -> str:
    """The default branch by the remote's word now, else by what was last
    known of it here; "" when nothing says."""
    for line in (_git(checkout, "ls-remote", "--symref", remote, "HEAD") or "").splitlines():
        if line.startswith("ref: refs/heads/"):
            return line[len("ref: refs/heads/"):].partition("\t")[0]
    held = _git(checkout, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD") or ""
    if held.startswith(f"refs/remotes/{remote}/"):
        return held[len(f"refs/remotes/{remote}/"):]
    return next((n for n in _USUAL if _there(checkout, f"refs/remotes/{remote}/{n}")), "")


def _own(checkout: str | Path, note: str = "") -> Base:
    """The checkout's own, where no remote has one."""
    names = [*_USUAL, _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD") or ""]
    for name in names:
        if name and not name.startswith("program/") and _there(checkout, f"refs/heads/{name}"):
            return Base(name, name, note=note)
    raise ValueError(f"{checkout} has no main branch to start from")


def look(checkout: str | Path, base: str = "", remote: str = "origin") -> Base:
    """``base`` brought up to date (``origin/<branch>``; any other name is taken
    as it is), or the default branch when none is named. ValueError: there is none."""
    if base and not base.startswith(f"{remote}/"):
        return Base(base, base.removeprefix("refs/heads/"))
    if remote not in (_git(checkout, "remote") or "").split():
        if base:
            raise ValueError(f"{checkout} has no remote {remote}")
        return _own(checkout)
    name = base.removeprefix(f"{remote}/") or default_name(checkout, remote)
    if not name:
        return _own(checkout, f"{remote} names no main branch: this is this computer's own")
    ref = f"{remote}/{name}"
    now = _git(checkout, "fetch", "--quiet", "--no-tags", remote,
               f"+refs/heads/{name}:refs/remotes/{ref}") is not None
    if not _there(checkout, f"refs/remotes/{ref}"):
        raise ValueError(f"{remote} did not give its branch {name} to {checkout}")
    notes = []
    if not now:
        notes.append(f"{remote} did not answer: this is {name} as this computer last saw it")
        log.warning("%s: %s", checkout, notes[0])
    ahead = _git(checkout, "rev-list", "--count", f"refs/remotes/{ref}..refs/heads/{name}")
    if ahead and ahead != "0":
        notes.append(f"{ahead} commit{'' if ahead == '1' else 's'} of {name} on this computer "
                     f"{'is' if ahead == '1' else 'are'} not on {remote}: the agents do not see "
                     f"{'it' if ahead == '1' else 'them'}")
    return Base(ref, name, now, "; ".join(notes))
