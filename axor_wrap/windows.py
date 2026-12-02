"""What native Windows needs that macOS and Linux do not, in one place.

The hooks, the workspace sidecar, the job worker and the background service
run on Windows too (not only under WSL); every other module asks
``IS_WINDOWS`` and calls one of these, and on macOS and Linux nothing here
changes what they did before.

Remote terminal sessions from the phone (axor_wrap.remote: a pty, a unix
socket, the terminal's own CLI) are not on Windows yet: the daemon leaves
them out of what it tells the plane, and ``axor-wrap host`` / ``session``
say :data:`NO_SESSIONS`.
"""
from __future__ import annotations

import contextlib
import getpass
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"
NO_SESSIONS = "sessions from the phone: not on Windows yet"

# CreateProcess flags (the subprocess module defines them on Windows only)
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000


def machine_traits() -> dict[str, Any]:
    """What a machine's heartbeat says of it: its system, and what it offers
    beyond jobs — remote sessions everywhere but Windows."""
    import platform

    return {"platform": platform.system().lower() or "unknown",
            "capabilities": [] if IS_WINDOWS else ["remote_sessions"]}


def user_tag() -> str:
    """This user, for a per-user folder's name: the uid, or the account name
    where there is no uid."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    return re.sub(r"[^A-Za-z0-9_.-]", "_", getpass.getuser()) or "user"


def protect(path: str | os.PathLike[str]) -> None:
    """On Windows, an ACL on ``path`` that lets this user alone in: the
    inherited entries go, this user gets full control. A file under the user
    profile is already closed to other users; this also shuts out what the
    folder lets in beyond them. Elsewhere the caller's 0600 / 0700 does it,
    and this is nothing. Best effort: a file icacls cannot change keeps the
    profile's ACL."""
    if not IS_WINDOWS:
        return
    user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN", "")
    who = f"{domain}\\{user}" if domain else user
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:F"],
                       capture_output=True, timeout=10, check=False,
                       creationflags=CREATE_NO_WINDOW)


def spawn_detached(argv: list[str], **kwargs: Any) -> subprocess.Popen:  # noqa: ANN401
    """Start a process that outlives this one (the hook that starts a
    sidecar). POSIX: a session of its own. Windows: a process group of its
    own, so Ctrl+C in the agent's terminal does not reach it, and a console
    no one sees, so it opens no window and neither do the git commands it
    runs; out of the agent's job object where that job allows it."""
    if not IS_WINDOWS:
        return subprocess.Popen(argv, start_new_session=True, **kwargs)
    flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        return subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except OSError:
        return subprocess.Popen(argv, creationflags=flags, **kwargs)


# npm's .cmd shim ends in: "%_prog%"  "%dp0%\node_modules\…\cli.js" %*
_NPM_TARGET = re.compile(r'"%dp0%\\([^"%]+)"\s*%\*', re.IGNORECASE)


def cli_argv(argv: list[str]) -> list[str]:
    """The command line for an agent CLI named by its bare name (``claude``,
    ``codex``). Elsewhere as given. On Windows the name is looked up with the
    extensions PATH lookup tries (CreateProcess alone finds only an .exe), and
    npm's ``.cmd`` shim is run as the script it wraps: through cmd.exe, a
    prompt's quotes, ``&``, ``|`` and ``%`` would be read as cmd's own."""
    if not IS_WINDOWS or not argv:
        return argv
    found = shutil.which(argv[0])
    if found is None:
        return argv
    if found.lower().endswith((".cmd", ".bat")):
        try:
            match = _NPM_TARGET.search(Path(found).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            match = None
        target = Path(found).parent / match.group(1).replace("\\", "/") if match else None
        if target is not None and target.is_file():
            if target.suffix.lower() == ".exe":
                return [str(target), *argv[1:]]
            local = Path(found).with_name("node.exe")
            node = str(local) if local.is_file() else shutil.which("node")
            if node:
                return [node, str(target), *argv[1:]]
    return [found, *argv[1:]]


def _short_path(path: str) -> str:
    """The 8.3 name of an existing path (no spaces), or the path where the
    volume keeps none."""
    import ctypes

    size = ctypes.windll.kernel32.GetShortPathNameW(path, None, 0)  # type: ignore[attr-defined]
    if not size:
        return path
    buf = ctypes.create_unicode_buffer(size)
    ctypes.windll.kernel32.GetShortPathNameW(path, buf, size)  # type: ignore[attr-defined]
    return buf.value or path


def command_word(path: str) -> str:
    """A Windows program path as the first word of a hook's command line,
    which Claude Code runs in Git Bash and other agents in cmd.exe or
    PowerShell: forward slashes (bash reads a backslash as an escape), the
    8.3 name when the path has a space, double quotes when it still has one
    (bash and cmd.exe read those; PowerShell would need ``&`` before them)."""
    if " " in path:
        with contextlib.suppress(OSError, AttributeError, ValueError):
            path = _short_path(path)
    path = path.replace("\\", "/")
    return f'"{path}"' if re.search(r"[\s&|<>^%()]", path) else path
