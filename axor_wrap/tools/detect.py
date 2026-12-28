"""Which of the person's tools are on this computer, and at what version.

Asked of the tool's own CLI (``orca --version``, ``bb --version``, ``t3
--version``, ``gnomish --version``, ``legion --version``, ``symphony`` bare) and, for
Legion, of its Python package.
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

TOOLS = ("orca", "bb", "t3code", "paseo", "vibekanban", "symphony", "gastown", "claudesquad", "gnomish", "legion")
WORDS = {"orca": "Orca", "bb": "bb", "t3code": "T3 Code", "paseo": "Paseo", "vibekanban": "Vibe Kanban",
         "symphony": "Symphony", "gastown": "Gas Town", "claudesquad": "Claude Squad", "gnomish": "Gnomish",
         "legion": "Legion"}
# what each adapter was tested with (docs/outside-tools-v0.1.md, its head):
# Orca 1.4.214 at 10f03d37, bb 0.52.0 at 12ebafd, T3 Code 0.1.17 at a9964d7d,
# Paseo 0.23.0 at cd5885b9, Vibe Kanban 0.1.48 at 09576b3e, Symphony 0.0.3 at be10a1b,
# Gas Town 1.2.1 at c781c120, Claude Squad 1.0.20 at 070eb938, gnomish-factory 0.2.0, legion 0.0.1 at 0a195b7
# the versions each adapter was tried with; Gnomish's and Legion's are their engines' (tools/gnomish.py, legion.py)
TESTED = {"orca": ("1.4.214",), "bb": ("0.52.0",), "t3code": ("0.1.17",), "paseo": ("0.23.0",),
          "vibekanban": ("0.1.48",), "symphony": ("0.0.3+be10a1b",), "gastown": ("1.2.1",),
          "claudesquad": ("1.0.20",), "gnomish": ("0.2.0",), "legion": ("0a195b7",)}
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


def t3_command(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """T3 Code's CLI ``t3``: on PATH, else where ``t3 install`` puts it
    (``$T3CODE_INSTALL_BIN_DIR``, else ``~/.local/bin``). () when none is."""
    env = os.environ if env is None else env
    found = _which("t3", env)
    if found:
        return (found,)
    folder = (env.get("T3CODE_INSTALL_BIN_DIR") or "").strip() or os.path.join(
        env.get("HOME") or os.path.expanduser("~"), ".local", "bin")
    for name in ("t3", "t3.exe"):
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return (path,)
    return ()


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def t3code(env: Mapping[str, str] | None = None) -> Found | None:
    """T3 Code says ``t3 v0.1.17``; another program named ``t3`` is not it."""
    env = os.environ if env is None else env
    command = t3_command(env)
    if not command:
        return None
    code, out, err = run([*command, "--version"], env={**env, "NO_COLOR": "1"})
    said = _ANSI.sub("", out or err).strip()
    if code != 0 or not said.startswith("t3 "):
        return None
    version = version_in(re.sub(r"\bv(?=\d)", "", said))
    note = "" if version else f"T3 Code did not say its version ({said.splitlines()[0][:120]})"
    return Found("t3code", command, version, version in TESTED["t3code"], note)


def paseo_command(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Paseo's CLI ``paseo``: on PATH (``npm install -g @getpaseo/cli``), else
    where its desktop app puts it (``~/.local/bin``). () when none is."""
    env = os.environ if env is None else env
    found = _which("paseo", env)
    if found:
        return (found,)
    folder = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "bin")
    for name in ("paseo", "paseo.cmd"):
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return (path,)
    return ()


_BARE_VERSION = re.compile(r"v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")


def paseo(env: Mapping[str, str] | None = None) -> Found | None:
    """Paseo says its version alone (``0.23.0``); a program named ``paseo``
    that says more is not it."""
    env = os.environ if env is None else env
    command = paseo_command(env)
    if not command:
        return None
    code, out, _err = run([*command, "--version"], env={**env, "NO_COLOR": "1"})
    lines = _ANSI.sub("", out or "").strip().splitlines()
    said = _BARE_VERSION.fullmatch(lines[0].strip()) if code == 0 and len(lines) == 1 else None
    if said is None:
        return None
    version = said.group(1) if _PLANE_VERSION.match(said.group(1)) else ""
    return Found("paseo", command, version, version in TESTED["paseo"])


def _release_version(tag: str) -> str:
    """The version in a Vibe Kanban release's tag: ``v0.1.48-<time>``, or
    ``v0.1.49-beta.0.<time>`` before a release."""
    said = tag[1:]
    cut = re.fullmatch(r"(.+?)[-.](\d{6,})", said)
    version = cut.group(1) if cut else said
    return version if re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", version) and _PLANE_VERSION.match(version) else ""


def vibekanban(env: Mapping[str, str] | None = None) -> Found | None:
    """Vibe Kanban: its npm CLI ``vibe-kanban`` on PATH says
    ``vibe-kanban/0.1.48 …``; else the release ``npx vibe-kanban`` keeps in
    ``~/.vibe-kanban/bin/v0.1.48-<time>``, read from the folder's name (the
    server binary there is never run: it would start the server)."""
    env = os.environ if env is None else env
    exe = _which("vibe-kanban", env)
    if exe:
        code, out, err = run([exe, "--version"], env={**env, "NO_COLOR": "1"})
        said = _ANSI.sub("", out or err).strip()
        if code == 0 and said.startswith("vibe-kanban/"):
            version = version_in(said)
            return Found("vibekanban", (exe,), version, version in TESTED["vibekanban"],
                         "" if version else f"Vibe Kanban did not say its version ({said.splitlines()[0][:120]})")
    folder = os.path.join(env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~"), ".vibe-kanban", "bin")
    try:
        tags = [n for n in os.listdir(folder) if n.startswith("v") and os.path.isdir(os.path.join(folder, n))]
    except OSError:
        return None
    found = sorted(((tuple(int(x) for x in v.split("-")[0].split(".")), v, t) for t in tags
                    if (v := _release_version(t))), reverse=True)
    if not found:
        return None
    _, version, tag = found[0]
    return Found("vibekanban", ("npx", "vibe-kanban"), version, version in TESTED["vibekanban"],
                 extra={"release": os.path.join(folder, tag)})


def claudesquad(env: Mapping[str, str] | None = None) -> Found | None:
    """Claude Squad's ``cs`` or ``claude-squad`` (axor_wrap.tools.claudesquad)."""
    from axor_wrap.tools import claudesquad as tool

    return tool.find(env)


def gnomish(env: Mapping[str, str] | None = None) -> Found | None:
    return _cli("gnomish", "gnomish", os.environ if env is None else env)


def legion(env: Mapping[str, str] | None = None) -> Found | None:
    """The ``legion`` CLI. Legion has no releases: its version is the commit
    it was installed from, as axor_wrap.tools.legion keeps its checks."""
    from axor_wrap.tools import legion as engine_legion

    env = os.environ if env is None else env
    exe = _which("legion", env)
    if not exe:
        return None
    at = engine_legion.commit_of(exe)[:7]
    if not at:
        return Found("legion", (exe,), "", False, "Legion did not say the commit it was installed from")
    return Found("legion", (exe,), at, at in TESTED["legion"])


def symphony(env: Mapping[str, str] | None = None) -> Found | None:
    """Symphony's ``symphony`` on PATH (its escript, or a release's binary).
    It has no --version: run bare, it prints its warning and exits 1 having
    started nothing; another program named symphony does not. Its version is
    its file's (axor_wrap.tools.symphony.version_of). Not on Windows: it runs
    its agents through bash, on macOS and Linux only."""
    from axor_wrap.tools import symphony as tool

    env = os.environ if env is None else env
    if sys.platform.startswith("win"):
        return None
    exe = _which("symphony", env)
    if not exe:
        return None
    _code, out, err = run([exe], env={**env, "NO_COLOR": "1"}, timeout=30)
    if tool.BANNER not in out + err:
        return None
    version, note = tool.version_of(exe)
    return Found("symphony", (exe,), version, version in TESTED["symphony"], note)


def gt_command(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Gas Town's CLI: ``$GT_COMMAND`` (the name it was installed as) or
    ``gt`` on PATH, else where ``make install`` and ``go install`` put it
    (``~/.local/bin``, ``~/go/bin``). () when none is."""
    env = os.environ if env is None else env
    names = [n for n in ((env.get("GT_COMMAND") or "").strip(), "gt") if n]
    for name in dict.fromkeys(names):
        found = _which(name, env)
        if found:
            return (found,)
    home = env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~")
    for folder in (os.path.join(home, ".local", "bin"), os.path.join(home, "go", "bin")):
        for name in ("gt", "gt.exe"):
            path = os.path.join(folder, name)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return (path,)
    return ()


def gastown(env: Mapping[str, str] | None = None) -> Found | None:
    """Gas Town says ``gt version 1.2.1 (dev: main@c781c120)``; another
    ``gt`` (Graphite's) is not it."""
    env = os.environ if env is None else env
    command = gt_command(env)
    if not command:
        return None
    code, out, err = run([*command, "version"], env={**env, "NO_COLOR": "1"})
    said = _ANSI.sub("", out).strip()
    if code != 0 or not said.startswith("gt version "):
        return None
    version = version_in(said)
    note = "" if version else f"Gas Town did not say its version ({said.splitlines()[0][:120]})"
    return Found("gastown", command, version, version in TESTED["gastown"], note)


FINDERS = {"orca": orca, "bb": bb, "t3code": t3code, "paseo": paseo, "vibekanban": vibekanban,
           "symphony": symphony, "gastown": gastown, "claudesquad": claudesquad, "gnomish": gnomish, "legion": legion}


def find(name: str, env: Mapping[str, str] | None = None) -> Found | None:
    return FINDERS[name](env)


def all_found(env: Mapping[str, str] | None = None) -> list[Found]:
    return [f for name in TOOLS if (f := find(name, env)) is not None]
