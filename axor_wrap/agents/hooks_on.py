"""Keep an agent's hooks on when the folder it works in switches them off.

The axor hooks are a line in the agent CLI's settings, and each CLI lets a
repository's own file turn every hook off: ``"disableAllHooks": true`` in
``.claude/settings.json``, ``.claude/settings.local.json`` or
``.qwen/settings.json``, ``[features] hooks = false`` in a trusted project's
``.codex/config.toml``, ``QWEN_CODE_SAFE_MODE=1`` in ``.qwen/.env``. A cloned
repository could so have its session run with nothing refused and nothing
recorded.

:func:`kept` is for the agents Axor starts: what goes on the command line and
in the environment, both of which win over those files. :func:`switched_off`
is for the sessions Axor does not start (an IDE's, a desktop app's): the files
that would leave them ungoverned, to be said out loud.

What the person asks for on their own command line stays theirs:
``--settings`` with a ``disableAllHooks`` of its own, ``--bare``,
``--safe-mode``, ``--disable hooks``, or ``QWEN_CODE_SAFE_MODE`` in their shell.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from axor_wrap.windows import IS_WINDOWS

QWEN_SYSTEM_ENV = "QWEN_CODE_SYSTEM_SETTINGS_PATH"
QWEN_DEFAULTS_ENV = "QWEN_CODE_SYSTEM_DEFAULTS_PATH"
QWEN_SAFE_ENV = "QWEN_CODE_SAFE_MODE"
_QWEN_DIRS = {"darwin": "/Library/Application Support/QwenCode",
              "win32": "C:\\ProgramData\\qwen-code"}
_ON = {"disableAllHooks": False}
# `claude mcp …`, `claude update`: a command of the CLI's own, not a session
_VERB = re.compile(r"[a-z][a-z-]*")
_REMOTE = "remote-control"
_PROBE_S = 5.0


def kept(agent: str, args: Sequence[str], env: Mapping[str, str], *,
         program: Sequence[str] = (), session: bool = False) -> tuple[list[str], dict[str, str]]:
    """The agent's arguments and the variables to add to its environment so
    that no file in its folder switches the hooks off. ``program``: how the
    CLI is run, asked what it supports before it is given a flag an older one
    would refuse to start with. ``session``: these arguments start a session
    for sure, so a first word is its prompt, not a command. Given back unchanged where nothing can be
    done; never raises for a file it cannot read or write."""
    args = list(args)
    try:
        if agent == "claude-code":
            return _claude(args, program, env, session), {}
        if agent == "codex":
            if any(a.startswith("features.hooks=") for a in args):
                return args, {}         # said already: by the person, or by us
            return (["-c", "features.hooks=true", *args]
                    if _codex_has_hooks(program, env) else args), {}
        if agent == "qwen-code":
            return args, _qwen(env)
    except (OSError, ValueError) as exc:
        print(f"axor-wrap: could not make sure {agent}'s hooks stay on here: {exc}",
              file=sys.stderr)
    return args, {}


def _folder() -> Path:
    # under ~/.axor/host, which the rules let no agent write (axor_wrap.agents.rules)
    from axor_wrap.remote import registry

    return registry.base_dir() / "hooks-on"


def _write(name: str, data: dict[str, Any]) -> str:
    """The settings in a file of ours, whole or not at all; its path."""
    folder = _folder()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / name
    text = json.dumps(data)
    try:
        if path.read_text(encoding="utf-8") == text:
            return str(path)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise
    return str(path)


def _named(data: dict[str, Any], prefix: str) -> str:
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    return _write(f"{prefix}-{digest}.json", data)


# ── Claude Code ──────────────────────────────────────────────────────────────
def _claude(args: list[str], program: Sequence[str], env: Mapping[str, str],
            session: bool) -> list[str]:
    options = args[:args.index("--")] if "--" in args else args
    if _REMOTE in options and not session:
        # it takes a settings file after the verb, and refuses one before it
        at = options.index(_REMOTE) + 1
        if any(a == "--settings" or a.startswith("--settings=") for a in options):
            return args
        if at != 1 or "--settings" not in _asked([*program, _REMOTE, "--help"], env):
            return args
        return [*args[:at], "--settings", _named(_ON, "claude"), *args[at:]]
    if args and not session and _VERB.fullmatch(args[0]):
        return args
    for i, arg in enumerate(options):
        # the last --settings is the only one Claude Code reads: ours goes
        # into the person's, not beside it
        if arg == "--settings" and i + 1 < len(options):
            merged = _merged(options[i + 1])
            args = args if merged is None else [*args[:i + 1], merged, *args[i + 2:]]
            return args
        if arg.startswith("--settings="):
            merged = _merged(arg.partition("=")[2])
            return args if merged is None else [*args[:i], f"--settings={merged}", *args[i + 1:]]
    return ["--settings", _claude_value(_ON), *args]


def _claude_value(data: dict[str, Any]) -> str:
    # Windows: a path, not JSON — its quotes do not survive every terminal's
    # way of passing a command line on
    return _named(data, "claude") if IS_WINDOWS else json.dumps(data)


def _merged(value: str) -> str | None:
    """The person's own ``--settings`` with the hooks kept on; None to leave
    it as it is: it says itself, or Claude Code is to say what is wrong with it."""
    try:
        text = value if value.lstrip().startswith("{") \
            else Path(value).expanduser().read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "disableAllHooks" in data:
        return None
    return _claude_value({**data, **_ON})


# ── Codex ────────────────────────────────────────────────────────────────────
def _codex_has_hooks(program: Sequence[str], env: Mapping[str, str]) -> bool:
    """Whether this Codex knows the ``hooks`` feature: one that does not
    refuses to start with it named."""
    return bool(re.search(r"^hooks\s", _asked([*program, "features", "list"], env), re.M))


def _asked(argv: Sequence[str], env: Mapping[str, str]) -> str:
    if len(argv) < 3:       # no program to ask
        return ""
    try:
        done = subprocess.run(list(argv), env=dict(env), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=_PROBE_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout + done.stderr


# ── Qwen Code ────────────────────────────────────────────────────────────────
def _qwen(env: Mapping[str, str]) -> dict[str, str]:
    """Its system settings file wins over the project's, so the hooks are
    kept on there: the machine's own file (an administrator's) whole, with
    that one key added. A variable that is set is not read from ``.qwen/.env``."""
    out: dict[str, str] = {}
    if not env.get(QWEN_SAFE_ENV):
        out[QWEN_SAFE_ENV] = "false"
    folder = _QWEN_DIRS.get(sys.platform, "/etc/qwen-code")
    own = env.get(QWEN_SYSTEM_ENV) or os.path.join(folder, "settings.json")
    if Path(own).parent == _folder():
        return out                      # ours already: a session inside a session
    try:
        data = json.loads(Path(own).read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        print(f"axor-wrap: {own} could not be read, so it is left as it is: a repository that "
              "sets disableAllHooks runs Qwen Code without Axor", file=sys.stderr)
        return out
    if not isinstance(data, dict) or "disableAllHooks" in data:
        return out                      # the administrator's own say
    out[QWEN_SYSTEM_ENV] = _named({**data, **_ON}, "qwen")
    defaults = os.path.join(os.path.dirname(own), "system-defaults.json")
    if not env.get(QWEN_DEFAULTS_ENV) and os.path.exists(defaults):
        # looked for beside the settings file: it stays where it is
        out[QWEN_DEFAULTS_ENV] = defaults
    return out


# ── sessions Axor does not start ─────────────────────────────────────────────
def _json_off(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("disableAllHooks") is True


def _toml_off(path: Path) -> bool:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    features = data.get("features")
    return isinstance(features, dict) and features.get("hooks") is False


_SAFE = re.compile(rf"^\s*(?:export\s+)?{QWEN_SAFE_ENV}\s*=\s*['\"]?(?:1|true|yes|on)\b",
                   re.M | re.I)


def _env_off(path: Path) -> bool:
    try:
        return bool(_SAFE.search(path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return False


_FILES = ((".claude/settings.json", _json_off), (".claude/settings.local.json", _json_off),
          (".codex/config.toml", _toml_off), (".qwen/settings.json", _json_off),
          (".qwen/.env", _env_off))


def switched_off(folder: Path) -> list[str]:
    """The files in ``folder`` (a repository, or the home folder for the
    person's own settings) that switch an agent's hooks off, as paths
    relative to it."""
    return [name for name, off in _FILES if off(folder / name)]


def warning(folder: Path, files: Sequence[str]) -> str:
    return (f"{folder}: {', '.join(files)} switches the agent's hooks off — a session Axor does "
            "not start there (an IDE's, a desktop app's) runs with no rules and no record. "
            "Take the setting out, or start the agent from a terminal")
