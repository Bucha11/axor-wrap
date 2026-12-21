"""The shim: ``claude`` and ``codex`` that start themselves inside
``axor-wrap session``, so every session is one the phone can type into —
without an alias, in any terminal, an IDE's included.

``axor-wrap connect`` (or ``axor-wrap agents install <agent> --shim``) writes ``~/.axor/bin/claude`` (or
``codex``) and puts ``~/.axor/bin`` first on PATH in the shell's rc files. The
shim steps aside — becomes the real binary, no wrapper round it — when wrapping
would add nothing or get in the way:

* already wrapped (``AXOR_SESSION``), or a terminal ``axor-wrap host`` types
  into natively (WezTerm, tmux);
* not interactive (``claude -p … | jq``: no terminal on stdin or stdout).

There the agent still gets what keeps its hooks on in a repository that
switches them off (axor_wrap.agents.hooks_on). It runs untouched with
``AXOR_SHIM=0`` (for one command), and when axor-wrap is gone (its Python is
not there): the agent still starts.

The real binary is found on PATH with ``~/.axor/bin`` left out, so the shim
never runs itself.

Windows: ``~/.axor/bin/claude.exe`` (or ``codex.exe``) is a copy of the
``axor-wrap.exe`` launcher that pip, pipx or uv made when axor-wrap was
installed — a small exe that runs this Python on the script appended to it,
passing the command line on as it came. ``axor_wrap.cli`` sees the name it
was started by and runs :func:`run`, which makes the same choices as the
shell script. Nothing compiled here, no cmd.exe (a ``.cmd`` shim would have
cmd.exe read the prompt's quotes, ``&`` and ``%``), no PowerShell profile:
the folder goes first on the user's PATH (HKCU, never the machine's).
"""
from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

from axor_wrap.remote.session import AGENT_BINARIES, shim_dir
from axor_wrap.windows import IS_WINDOWS

__all__ = ["install", "run", "shim_dir", "uninstall"]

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
if [ "${{AXOR_SHIM:-1}}" = "0" ] || [ ! -x {shlex.quote(python)} ]; then
  PATH=$(printf '%s' "$PATH" | tr ':' '\\n' | grep -vxF "$shim_dir" | paste -sd: -)
  export PATH
  exec {binary} "$@"
fi
if [ -n "$AXOR_SESSION" ] || [ -n "$WEZTERM_PANE" ] || [ -n "$TMUX_PANE" ] \\
   || [ ! -t 0 ] || [ ! -t 1 ]; then
  exec {shlex.quote(python)} -P -m axor_wrap.cli provider-exec {agent} -- "$@"
fi
exec {shlex.quote(python)} -P -m axor_wrap.cli session {agent} -- "$@"
"""


def _rc_block(bin_dir: Path, home: Path) -> str:
    shown = "$HOME/" + str(bin_dir.relative_to(home)) if bin_dir.is_relative_to(home) \
        else str(bin_dir)
    # first, not just on it: ~/.profile puts ~/.local/bin (the agent's own
    # folder) before what ~/.bashrc has added
    return (f"{MARK_BEGIN}\n"
            f'case "$PATH:" in "{shown}:"*) ;; *) export PATH="{shown}:$PATH" ;; esac\n'
            f"{MARK_END}\n")


def install(agent: str, *, home: Path | None = None, python: str | None = None) -> dict:
    """Write the shim and the PATH line; what was written, to report."""
    home = home or Path.home()
    if IS_WINDOWS:
        return _install_exe(agent, home)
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


def refresh(*, home: Path | None = None) -> list[Path]:
    """The shims an older axor-wrap wrote, written again as this one writes
    them (the daemon, as it starts: an update takes effect without installing
    again). Each keeps the Python it names; Windows' run this package as it is."""
    if IS_WINDOWS:
        return []
    done = []
    for agent, binary in AGENT_BINARIES.items():
        shim = (home or Path.home()) / ".axor" / "bin" / binary
        try:
            text = shim.read_text(errors="replace")
            named = re.search(r"^exec (.+) -P -m axor_wrap\.cli session ", text, re.M)
            if SHIM_TAG not in text or named is None:
                continue
            new = _script(agent, binary, shlex.split(named.group(1))[0])
            if new == text:
                continue
            # a new file in its place: a shell may be reading the old one
            tmp = shim.with_name(f".{binary}-{os.getpid()}")
            tmp.write_text(new)
            tmp.chmod(0o755)
            os.replace(tmp, shim)
        except (OSError, ValueError):
            continue
        done.append(shim)
    return done


def uninstall(agent: str, *, home: Path | None = None) -> dict:
    home = home or Path.home()
    if IS_WINDOWS:
        return _uninstall_exe(agent, home)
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


# ── Windows ──────────────────────────────────────────────────────────────────
def _ours(exe: Path) -> bool:
    """A launcher of axor-wrap: the script appended to it runs axor_wrap.cli."""
    import zipfile

    try:
        with zipfile.ZipFile(exe) as zf:
            return b"axor_wrap.cli" in zf.read("__main__.py")
    except (OSError, KeyError, zipfile.BadZipFile):
        return False


def _launcher() -> Path:
    """The ``axor-wrap.exe`` this very axor-wrap was started by, or the one
    its installer put beside this Python."""
    import shutil
    import sysconfig

    argv0 = sys.argv[0] if sys.argv and sys.argv[0] else ""
    candidates = [Path(argv0 if argv0.lower().endswith(".exe") else argv0 + ".exe")] if argv0 else []
    candidates += [Path(sys.executable).with_name("axor-wrap.exe"),
                   Path(sysconfig.get_path("scripts")) / "axor-wrap.exe",
                   Path(sysconfig.get_path("scripts", f"{os.name}_user")) / "axor-wrap.exe"]
    found = shutil.which("axor-wrap")
    if found:
        candidates.append(Path(found))
    for exe in candidates:
        if exe.is_file() and exe.suffix.lower() == ".exe" and _ours(exe):
            return exe
    raise FileNotFoundError("no axor-wrap.exe launcher to copy — install axor-wrap with pip, "
                            "pipx or uv, and run this from it")


def _install_exe(agent: str, home: Path) -> dict:
    import shutil

    from axor_wrap.windows import user_path_prepend

    bin_dir = home / ".axor" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / f"{AGENT_BINARIES[agent]}.exe"
    if shim.exists() and not _ours(shim):
        raise FileExistsError(f"{shim} exists and is not an axor-wrap shim — left as it is")
    launcher = _launcher()
    try:
        shutil.copyfile(launcher, shim)
    except PermissionError as exc:
        raise FileExistsError(f"{shim} is in use — close what runs from it and try again") from exc
    return {"shim": shim, "rc": [], "path": user_path_prepend(str(bin_dir))}


def _uninstall_exe(agent: str, home: Path) -> dict:
    from axor_wrap.windows import user_path_remove

    bin_dir = home / ".axor" / "bin"
    shim = bin_dir / f"{AGENT_BINARIES[agent]}.exe"
    removed = None
    if shim.exists() and _ours(shim):
        shim.unlink()
        removed = shim
    others = [p for p in bin_dir.glob("*.exe") if _ours(p)] if bin_dir.is_dir() else []
    # the last shim gone: its folder leaves the user's PATH too
    return {"shim": removed, "rc": [],
            "path": False if others else user_path_remove(str(bin_dir))}


def run(binary: str, args: list[str]) -> int:
    """Windows: the shim at work — ``claude.exe`` / ``codex.exe`` in
    ``~/.axor/bin`` lands here with the agent's own arguments, untouched.
    Steps aside as the shell script does; else the agent runs inside
    ``axor-wrap session``."""
    from axor_wrap.remote import session
    from axor_wrap.windows import cli_argv

    agent = next(a for a, b in AGENT_BINARIES.items() if b == binary)
    env = os.environ
    interactive = all(f is not None and f.isatty() for f in (sys.stdin, sys.stdout))
    if (env.get("AXOR_SESSION") or env.get("WEZTERM_PANE") or env.get("TMUX_PANE")
            or env.get("AXOR_SHIM") == "0" or not interactive):
        if env.get("AXOR_SHIM") != "0":
            return session.provider_exec(agent, args)
        mine = os.path.realpath(shim_dir())
        env["PATH"] = os.pathsep.join(d for d in env.get("PATH", "").split(os.pathsep)
                                      if d and os.path.realpath(d) != mine)
        real = session.real_binary(binary)
        if real is None:
            print(f"axor-wrap shim: {binary} is not on PATH", file=sys.stderr)
            return 127
        return session._plainly(cli_argv([real, *args]))
    return session.main(agent, args)
