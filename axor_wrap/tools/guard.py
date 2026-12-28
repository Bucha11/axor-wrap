"""axor's guard for the agents another tool starts (outside-tools §8.1).

Orca and bb start the person's own ``claude`` and ``codex``, which load the
person's user settings: the guard is axor's hooks there (``agents install
<runtime> --user``) and the shim first on PATH (``--shim``), which keeps the
hooks on in a repository that switches them off. The shim does so in every
way these tools start an agent: in a terminal through ``axor-wrap session``,
and without one (bb's Agent SDK, ``codex app-server``, Orca's structured
chats) through ``provider-exec``; both put the agent's command line through
axor_wrap.agents.hooks_on.

Codex in Orca: Orca writes its own managed entries into the Codex
``hooks.json``, the person's and the one of the Codex home Orca keeps for its
own launches. axor's entries go next to them (agents.install keeps every
entry that is not axor's), and :func:`missing` says when they are gone.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from pathlib import Path

from axor_wrap.agents import install as hooks
from axor_wrap.remote import shim
from axor_wrap.remote.session import AGENT_BINARIES, real_binary, shim_dir

RUNTIMES = ("claude-code", "codex")
WORDS = {"claude-code": "Claude Code", "codex": "Codex"}


def runtimes_here() -> list[str]:
    """The agent CLIs on this computer, the shim left out."""
    return [r for r in RUNTIMES if real_binary(AGENT_BINARIES[r])]


def orca_codex_homes(home: Path | None = None) -> list[Path]:
    """The Codex homes Orca keeps for its own launches, where they exist
    (Orca's user data, then ``codex-runtime-home/home``)."""
    home = home or Path.home()
    roots = [home / ".config" / "Orca", home / ".config" / "orca",
             home / "Library" / "Application Support" / "Orca",
             home / "Library" / "Application Support" / "orca",
             home / "AppData" / "Roaming" / "Orca", home / "AppData" / "Roaming" / "orca"]
    out: list[Path] = []
    for root in roots:
        folder = root / "codex-runtime-home" / "home"
        if folder.is_dir() and folder.resolve() not in {p.resolve() for p in out}:
            out.append(folder)
    return out


def _shim_in_place(runtime: str) -> bool:
    binary = AGENT_BINARIES[runtime]
    folder = shim_dir()
    for name in (binary, f"{binary}.exe"):
        path = folder / name
        if not path.is_file():
            continue
        if name.endswith(".exe"):
            return shim._ours(path)
        try:
            return shim.SHIM_TAG in path.read_text(errors="replace")
        except OSError:
            return False
    return False


def _hooks_in(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    entries = data.get("hooks") if isinstance(data, dict) else None
    return isinstance(entries, dict) and any(
        hooks._ours(e) for each in entries.values() if isinstance(each, list)
        for e in each if isinstance(e, dict))


def missing(runtime: str, *, orca: bool = False) -> str:
    """What of the guard is not in place for ``runtime``, in words; "" when
    it all is. ``orca``: also the Codex home Orca keeps for itself."""
    gone = []
    if not hooks.has_hooks(runtime, Path.home(), user=True):
        gone.append(f"axor's hooks are not in {hooks.config_path(runtime, Path.home(), True)}")
    if not _shim_in_place(runtime):
        gone.append(f"the shim is not in {shim_dir()}")
    if orca and runtime == "codex":
        for folder in orca_codex_homes():
            if (folder / "hooks.json").exists() and not _hooks_in(folder / "hooks.json"):
                gone.append(f"axor's hooks are gone from {folder / 'hooks.json'}")
    return "; ".join(gone)


def install(runtime: str, *, orca: bool = False) -> list[str]:
    """``agents install <runtime> --user --shim``: the lines it did. With
    ``orca``, Codex's hooks also go into the Codex home Orca keeps, beside
    Orca's own managed entries."""
    done = [f"axor's hooks in {hooks.install(runtime, Path.home(), user=True)}"]
    hooks.install_mcp(runtime, Path.home(), user=True)
    if orca and runtime == "codex":
        for folder in orca_codex_homes():
            done.append(f"axor's hooks in {hooks.install(runtime, Path.home(), config_dir=folder)} "
                        "(beside Orca's)")
    put = shim.install(runtime)
    done.append(f"the shim in {put['shim']}")
    done += [f"~/.axor/bin first on PATH in {rc}" for rc in put.get("rc", [])]
    if put.get("path"):
        done.append("~/.axor/bin first on your user PATH")
    return done


def _uninstall_in(folder: Path, runtime: str) -> Path | None:
    path = hooks.config_path(runtime, Path.home(), True, folder)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("hooks", {})
    for event in list(entries):
        entries[event] = [e for e in entries[event] if not hooks._ours(e)]
        if not entries[event]:
            del entries[event]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def uninstall(runtime: str, *, orca: bool = False) -> list[str]:
    done = []
    path = hooks.uninstall(runtime, Path.home(), user=True)
    if path:
        done.append(f"axor's hooks out of {path}")
    hooks.uninstall_mcp(runtime, Path.home(), user=True)
    if orca and runtime == "codex":
        for folder in orca_codex_homes():
            if (gone := _uninstall_in(folder, runtime)) is not None:
                done.append(f"axor's hooks out of {gone}")
    out = shim.uninstall(runtime)
    if out.get("shim"):
        done.append(f"the shim {out['shim']} removed")
    done += [f"the PATH line out of {rc}" for rc in out.get("rc", [])]
    return done


def holds(runtimes: Iterable[str], *, orca: bool = False) -> dict[str, str]:
    return {r: missing(r, orca=orca) for r in runtimes}


def command() -> list[str]:
    """How a tool's plugin runs axor-wrap: this interpreter, this package
    (a desktop app's PATH rarely has the person's virtualenv on it)."""
    return [sys.executable, "-P", "-m", "axor_wrap.cli"]
