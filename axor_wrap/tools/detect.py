"""Which of the person's tools are on this computer, and at what version.

Asked of the tool's own CLI (``orca --version``, ``bb --version``, ``gnomish
--version``, ``legion --version``) and, for Legion, of its Python package.
Nothing here runs a tool's agents or changes anything: it is what ``tools
list`` and the heartbeat say. A version outside the adapter's tested ones is
reported as such (``tested: false``); it runs nothing until a check passed on
it (:mod:`axor_wrap.tools.levels`).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

TOOLS = ("orca", "bb", "gnomish", "legion")
WORDS = {"orca": "Orca", "bb": "bb", "gnomish": "Gnomish", "legion": "Legion"}
# what each adapter was tested with (docs/outside-tools-v0.1.md, its head):
# Orca 1.4.214 at 10f03d37, bb 0.52.0 at 12ebafd, gnomish-factory 0.2.0,
# legion 0.0.1 at 0a195b7
TESTED = {"orca": ("1.4.214",), "bb": ("0.52.0",), "gnomish": ("0.2.0",), "legion": ("0.0.1",)}
_VERSION = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b")
_PLANE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Found:
    """A tool on this computer: the command that runs it and its version
    ("" when it did not say)."""

    name: str
    command: tuple[str, ...]
    version: str
    tested: bool
    note: str = ""
    extra: dict = field(default_factory=dict, compare=False)


def run(argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = TIMEOUT_S,
        stdin: str | None = None, cwd: str | None = None) -> tuple[int, str, str]:
    """A command's exit code, stdout and stderr; 127 when it could not start,
    124 when it ran out of time. Never raises."""
    try:
        done = subprocess.run(list(argv), env=dict(env) if env is not None else None,
                              input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False, cwd=cwd)
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} did not answer in {timeout:.0f} s"
    except OSError as exc:
        return 127, "", str(exc)
    return done.returncode, done.stdout, done.stderr


def version_in(text: str) -> str:
    """The first x.y.z in what a CLI printed, as the plane takes a version."""
    found = _VERSION.search(text or "")
    version = found.group(1) if found else ""
    return version if _PLANE_VERSION.match(version) else ""


def _which(name: str, env: Mapping[str, str]) -> str | None:
    return shutil.which(name, path=env.get("PATH"))


def orca_command(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """How Orca's CLI is run here, as its own docs resolve it:
    ``$ORCA_CLI_COMMAND``, else ``orca-ide`` on Linux (``orca`` is GNOME's
    screen reader there), else ``orca``. () when none is found."""
    env = os.environ if env is None else env
    said = (env.get("ORCA_CLI_COMMAND") or "").strip()
    if said:
        found = _which(said, env) or (said if os.path.isfile(said) else None)
        return (found,) if found else ()
    names = ("orca-ide", "orca") if sys.platform.startswith("linux") else ("orca",)
    for name in names:
        found = _which(name, env)
        if found:
            return (found,)
    return ()


def _cli(name: str, binary: str, env: Mapping[str, str]) -> Found | None:
    found = _which(binary, env)
    if not found:
        return None
    return _asked(name, (found,), env)


def _asked(name: str, command: tuple[str, ...], env: Mapping[str, str]) -> Found:
    code, out, err = run([*command, "--version"], env=env)
    version = (version_in(out) or version_in(err)) if code == 0 else ""
    note = "" if version else f"{WORDS[name]} did not say its version" + (
        f" ({(err or out).strip().splitlines()[0][:120]})" if (err or out).strip() else "")
    return Found(name, command, version, version in TESTED[name], note)


def orca(env: Mapping[str, str] | None = None) -> Found | None:
    env = os.environ if env is None else env
    command = orca_command(env)
    return _asked("orca", command, env) if command else None


def bb(env: Mapping[str, str] | None = None) -> Found | None:
    return _cli("bb", "bb", os.environ if env is None else env)


def gnomish(env: Mapping[str, str] | None = None) -> Found | None:
    return _cli("gnomish", "gnomish", os.environ if env is None else env)


def legion(env: Mapping[str, str] | None = None) -> Found | None:
    """The ``legion`` CLI, or else its Python package (installed beside
    axor-wrap, or not at all: its CLI is how axor uses it)."""
    env = os.environ if env is None else env
    found = _cli("legion", "legion", env)
    if found is not None:
        return found
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as package_version

    for dist in ("legion", "legion-swarm"):
        try:
            version = package_version(dist)
        except PackageNotFoundError:
            continue
        return Found("legion", (), version_in(version), version_in(version) in TESTED["legion"],
                     "its Python package is here, its CLI is not on PATH")
    return None


FINDERS = {"orca": orca, "bb": bb, "gnomish": gnomish, "legion": legion}


def find(name: str, env: Mapping[str, str] | None = None) -> Found | None:
    return FINDERS[name](env)


def all_found(env: Mapping[str, str] | None = None) -> list[Found]:
    return [f for name in TOOLS if (f := find(name, env)) is not None]
