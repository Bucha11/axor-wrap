"""The folders this machine's person starts agents in, for the phone's New
session: where each session was started (not where its agent went with cd),
the last used first. Remembered in ``~/.axor/host/folders.json``: a session's
record is gone a day after it ended, its folder is not. A folder that is no
repository counts too (``~/work``, with the repositories in it)."""
from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterable

from axor_wrap.remote import registry
from axor_wrap.remote.accounts import is_home_or_root

KEPT = 30                # the latest this many
SAVE_AGAIN_S = 3600.0    # the same folders in the same order: their times written this often


def _offered(folder: str) -> bool:
    """A folder still there and a person's: no scratch folder of a job or a
    swarm's agent, no worktree, not the home folder (a start there is refused)."""
    from axor_wrap.daemon import _temporary, _worktree

    return os.path.isabs(folder) and os.path.isdir(folder) and not _temporary(folder) \
        and not _worktree(folder) and not is_home_or_root(folder)


def known(started: Iterable[tuple[str, float]]) -> list[str]:
    """``started``: each session's folder and when it was last active."""
    path = registry.base_dir() / "folders.json"
    try:
        saved = {str(k): float(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        saved = {}
    when = dict(saved)
    for folder, at in started:
        if folder:
            folder = os.path.normpath(folder)
            when[folder] = max(at, when.get(folder, 0.0))
    out = [f for f in sorted(when, key=lambda f: -when[f]) if _offered(f)][:KEPT]
    if out != list(saved) or any(when[f] - saved[f] > SAVE_AGAIN_S for f in out):
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_name(f".folders-{os.getpid()}")
            tmp.write_text(json.dumps({f: when[f] for f in out}), encoding="utf-8")
            os.replace(tmp, path)
    return out
