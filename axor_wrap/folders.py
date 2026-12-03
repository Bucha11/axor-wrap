"""A new folder for a job, made on this laptop when the console asks for one.

A tree run queued with "new folder" names only the folder (``new_folder``):
no path comes from the browser. It is made under the projects folder —
``AXOR_PROJECTS_DIR`` when set, else ``~/projects`` — git-initialised with one
empty commit (so worktrees work there), and remembered with the machine's
other repositories, so the console offers it next time. A folder of that name
already there is used as it is.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import threading
from pathlib import Path

# a plain folder name on every system: no separators, no "..", nothing
# Windows refuses (a trailing dot or space, a device name)
NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._ -]{0,62}[A-Za-z0-9_-])?$")
_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
            *(f"lpt{i}" for i in range(1, 10))}
ENV_PROJECTS = "AXOR_PROJECTS_DIR"


class FolderError(Exception):
    """The folder could not be made; the message is the sentence for the console."""


def check_name(name: object) -> str:
    if not isinstance(name, str) or not NAME.match(name) or ".." in name \
            or name.split(".")[0].strip().lower() in _DEVICES:
        raise FolderError(f"{str(name)[:64]!r} is not a folder name this laptop can make — "
                          "use letters, digits, spaces, . _ and -, then run it again")
    return name


def projects_dir() -> Path:
    """Where new folders go: AXOR_PROJECTS_DIR (an absolute path), else ~/projects."""
    configured = os.environ.get(ENV_PROJECTS, "").strip()
    if configured and os.path.isabs(configured):
        return Path(configured)
    return Path.home() / "projects"


def _git(folder: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True,
                          timeout=60, check=False)


def git_init(folder: Path) -> bool:
    """A repository with one empty commit (a worktree needs a commit to
    branch from); the person's own git identity when they have one. False
    when git is not there or refused: the folder works without it."""
    try:
        if _git(folder, "init", "-q").returncode != 0:
            return False
        who: list[str] = []
        if not _git(folder, "config", "user.email").stdout.strip():
            who = ["-c", "user.name=axor-wrap", "-c", "user.email=axor-wrap@localhost"]
        done = _git(folder, *who, "commit", "-q", "--allow-empty", "-m", "New folder")
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def remember(folder: Path) -> None:
    """Listed with the machine's repositories from now on (the daemon's
    ``repos.json``, read by every heartbeat)."""
    from axor_wrap.daemon import repos_path

    path = repos_path()
    try:
        seen = [str(r) for r in json.loads(path.read_text(encoding="utf-8"))["repos"]]
    except (OSError, ValueError, KeyError, TypeError):
        seen = []
    if str(folder) in seen:
        return
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".repos-{os.getpid()}-{threading.get_ident()}")
        tmp.write_text(json.dumps({"repos": [*seen, str(folder)]}), encoding="utf-8")
        os.replace(tmp, path)


def new_folder(name: object, parent: Path | None = None) -> Path:
    """The folder ``name`` under ``parent`` (default: :func:`projects_dir`),
    made and git-initialised if it is not there; remembered either way."""
    name = check_name(name)
    base = Path(parent) if parent is not None else projects_dir()
    folder = base / name
    try:
        base.mkdir(parents=True, exist_ok=True)
        if folder.exists() and not folder.is_dir():
            raise FolderError(f"{folder} is a file, not a folder — pick another name "
                              "and run it again")
        folder.mkdir(exist_ok=True)
    except FolderError:
        raise
    except OSError as exc:
        raise FolderError(f"the laptop could not make the folder {folder} "
                          f"({exc.strerror or exc}) — pick another name, or set "
                          f"{ENV_PROJECTS} on the laptop to a folder you can write to") from None
    if folder.resolve().parent != base.resolve():
        raise FolderError(f"{name!r} does not stay inside {base} — pick another name")
    if not (folder / ".git").exists():
        git_init(folder)
    remember(folder)
    return folder
