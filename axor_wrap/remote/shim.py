"""The shim: ``claude`` and ``codex`` that start themselves inside
``axor-wrap session``, so every session is one the phone can type into —
without an alias, in any terminal, an IDE's included.

``axor-wrap agents install <agent> --shim`` writes ``~/.axor/bin/claude`` (or
``codex``) and puts ``~/.axor/bin`` first on PATH in the shell's rc files. The
shim steps aside — runs the real binary untouched — when wrapping would add
nothing or get in the way:

* already wrapped (``AXOR_SESSION``), or a terminal ``axor-wrap host`` types
  into natively (WezTerm, tmux);
* not interactive (``claude -p … | jq``: no terminal on stdin or stdout);
* ``AXOR_SHIM=0`` for one command.

The real binary is found on PATH with ``~/.axor/bin`` left out, so the shim
never runs itself.
"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

from axor_wrap.remote.session import AGENT_BINARIES, shim_dir

__all__ = ["install", "shim_dir", "uninstall"]

MARK_BEGIN = "# >>> axor-wrap shim >>>"
MARK_END = "# <<< axor-wrap shim <<<"
SHIM_TAG = "# axor-wrap shim"
RC_FILES = (".zshrc", ".bashrc", ".bash_profile", ".profile")


def _script(agent: str, binary: str, python: str) -> str:
    return f"""#!/bin/sh
{SHIM_TAG} for {binary} — `axor-wrap agents uninstall {agent} --shim` removes it.
# Runs {binary} inside `axor-wrap session` so axor-wrap host can type into it
# from your phone; steps aside when that adds nothing (see axor_wrap/remote/shim.py).
shim_dir=$(cd "$(dirname "$0")" && pwd -P)
if [ -n "$AXOR_SESSION" ] || [ -n "$WEZTERM_PANE" ] || [ -n "$TMUX_PANE" ] \\
   || [ "${{AXOR_SHIM:-1}}" = "0" ] || [ ! -t 0 ] || [ ! -t 1 ]; then
  PATH=$(printf '%s' "$PATH" | tr ':' '\\n' | grep -vxF "$shim_dir" | paste -sd: -)
  export PATH
  exec {binary} "$@"
fi
exec {shlex.quote(python)} -m axor_wrap.cli session {agent} -- "$@"
"""


def _rc_block(bin_dir: Path, home: Path) -> str:
    shown = "$HOME/" + str(bin_dir.relative_to(home)) if bin_dir.is_relative_to(home) \
        else str(bin_dir)
    return (f"{MARK_BEGIN}\n"
            f'case ":$PATH:" in *":{shown}:"*) ;; *) export PATH="{shown}:$PATH" ;; esac\n'
            f"{MARK_END}\n")


def install(agent: str, *, home: Path | None = None, python: str | None = None) -> dict:
    """Write the shim and the PATH line; what was written, to report."""
    home = home or Path.home()
    binary = AGENT_BINARIES[agent]
    bin_dir = home / ".axor" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / binary
    if shim.exists() and SHIM_TAG not in shim.read_text(errors="replace"):
        raise FileExistsError(f"{shim} exists and is not an axor-wrap shim — left as it is")
    shim.write_text(_script(agent, binary, python or sys.executable))
    shim.chmod(0o755)
    rcs = [home / name for name in RC_FILES if (home / name).exists()]
    if not rcs:   # no rc file at all: the login shell's default on macOS is zsh
        rcs = [home / (".zshrc" if sys.platform == "darwin" else ".bashrc")]
    touched = []
    block = _rc_block(bin_dir, home)
    for rc in rcs:
        text = rc.read_text() if rc.exists() else ""
        if MARK_BEGIN in text:
            continue
        rc.write_text(text + ("" if text.endswith("\n") or not text else "\n") + block)
        touched.append(rc)
    return {"shim": shim, "rc": touched}


def uninstall(agent: str, *, home: Path | None = None) -> dict:
    home = home or Path.home()
    bin_dir = home / ".axor" / "bin"
    shim = bin_dir / AGENT_BINARIES[agent]
    removed = None
    if shim.exists() and SHIM_TAG in shim.read_text(errors="replace"):
        shim.unlink()
        removed = shim
    others = [p for p in bin_dir.glob("*") if p.is_file()
              and SHIM_TAG in p.read_text(errors="replace")] if bin_dir.is_dir() else []
    cleaned = []
    if not others:   # the last shim gone: the PATH line goes too
        for name in RC_FILES:
            rc = home / name
            if not rc.exists():
                continue
            text = rc.read_text()
            start, end = text.find(MARK_BEGIN), text.find(MARK_END)
            if start < 0 or end < start:
                continue
            rc.write_text(text[:start] + text[end + len(MARK_END):].lstrip("\n"))
            cleaned.append(rc)
    return {"shim": removed, "rc": cleaned}
