"""A read-only node tries the code out: a shell script run on a copy of its
worktree, in the gate's sandbox (:func:`axor_wrap.agents.program_gate.sandboxed`:
no network, the owner's dotfiles hidden, nothing written but the copy, which is
gone afterwards). The only code such a node may run. It is a tool of the node's
context server (``axor_context``), not a shell command: Claude Code's own
sandbox, which its shell is in, lets no other be made inside it.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import BinaryIO

from axor_wrap.agents import limits

TIMEOUT_S = 90.0
MAX_OUTPUT = 20_000
# no file it writes, its output too, grows past about a gigabyte. .NET needs two
# things for that and for a read-only /run: no W^X (it maps a file of two
# gigabytes in memory) and a folder of its own for its locks
_LIMITED = ["sh", "-c", 'ulimit -f 2097152; export DOTNET_EnableWriteXorExecute=0 XDG_RUNTIME_DIR="$(mktemp -d)"; exec "$@"', "sh"]


def available() -> bool:
    return bool(shutil.which("bwrap") or shutil.which("sandbox-exec"))


def run_in_copy(command: list[str], tree: Path, *, timeout: float = TIMEOUT_S) -> tuple[int | None, str]:
    """``command`` on a copy of ``tree`` without its git: exit code and output;
    no code when it did not finish."""
    from axor_wrap.agents.program_gate import _check_env, sandboxed

    try:
        scratch = Path(tempfile.mkdtemp(prefix="axor-try-"))
    except OSError as exc:
        return None, f"it did not run: {exc}"
    copy = scratch / "tree"
    try:
        shutil.copytree(tree, copy, symlinks=True, ignore=_left_out)
        argv = sandboxed([*_LIMITED, *command], copy)
        if argv is None:
            return None, "there is no sandbox on this machine (bwrap or sandbox-exec)"
        with open(scratch / "out", "w+b") as out:
            with limits.check_slot():
                done = subprocess.run(argv, cwd=copy, env=_check_env(True, copy), stdin=subprocess.DEVNULL,
                                      stdout=out, stderr=subprocess.STDOUT, timeout=timeout, check=False)
            return done.returncode, _ends(out)
    except subprocess.TimeoutExpired:
        return None, f"it did not finish in {timeout:.0f} s"
    except (OSError, shutil.Error) as exc:
        return None, f"it did not run: {exc}"
    finally:
        for folder, inner, _ in os.walk(copy):       # one it left read-only
            for d in inner:
                if not os.path.islink(path := os.path.join(folder, d)):
                    os.chmod(path, 0o700)
        shutil.rmtree(scratch, ignore_errors=True)


def _left_out(folder: str, names: list[str]) -> list[str]:
    """Git's own, and what is no file, folder or link: the agent's sandbox
    puts devices in place of the files it hides (.mcp.json, .bashrc)."""
    modes = {n: os.lstat(os.path.join(folder, n)).st_mode for n in names}
    return [n for n, m in modes.items() if n == ".git" or not (
        stat.S_ISREG(m) or stat.S_ISDIR(m) or stat.S_ISLNK(m))]


def _ends(out: BinaryIO) -> str:
    """The output, or its first and last part when it is long."""
    size, half = out.seek(0, os.SEEK_END), MAX_OUTPUT // 2
    out.seek(0)
    if size <= MAX_OUTPUT:
        return out.read().decode(errors="replace")
    first = out.read(half)
    out.seek(size - half)
    return (f"{first.decode(errors='replace')}\n[... {size - MAX_OUTPUT} bytes left out ...]\n"
            f"{out.read(half).decode(errors='replace')}")


def run_script(script: str) -> tuple[int | None, str]:
    """A shell script on a copy of the worktree this runs in, in the same folder of it."""
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                         stdin=subprocess.DEVNULL, check=False).stdout.strip()
    if not top:
        return None, "this runs in a git worktree only"
    here = os.path.relpath(os.path.realpath("."), os.path.realpath(top))
    return run_in_copy(["sh", "-c", 'cd "$1" && exec sh -c "$2"', "sh", here, script], Path(top))
