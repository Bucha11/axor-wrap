"""Write the hook configuration for an agent CLI.

Claude Code: ``.claude/settings.json`` in the project (``--user``:
``~/.claude/settings.json``). Codex: ``.codex/hooks.json`` (``--user``:
``~/.codex/hooks.json``) — Codex runs a project or changed hook only after it is
reviewed and trusted with ``/hooks``. Qwen Code: ``.qwen/settings.json``
(``--user``: ``~/.qwen/settings.json``) — Qwen Code runs a project's hooks only
after its owner approves them at its next start; the user's own run as they
are. A second account's folder (a ``CLAUDE_CONFIG_DIR``, a ``CODEX_HOME``, a
``QWEN_HOME``; axor_wrap.remote.accounts) gets the same hooks in its own
``settings.json`` / ``hooks.json``.

Idempotent: an existing axor hook is replaced, every other hook is kept.
"""
from __future__ import annotations

import json
import shlex
import shutil
import sys
from pathlib import Path

from axor_wrap.windows import IS_WINDOWS, command_word

AGENTS = ("claude-code", "codex", "qwen-code")
# the command each agent CLI is started by
BINARIES = {"claude-code": "claude", "codex": "codex", "qwen-code": "qwen"}
EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SessionEnd")
# events that filter on a tool name take a matcher
_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def events_for(agent: str) -> tuple[str, ...]:
    """The hook events an agent is given. Claude Code reports a failed call —
    a non-zero exit, a tool error — as PostToolUseFailure, not PostToolUse:
    without it a failing test run was never recorded at all. Codex runs its
    PostToolUse after a non-zero exit too, and has no such event. SessionStart
    brings the skills turned on for the team up to date before a session's
    first prompt; elsewhere the first tool call does it. SubagentStart / Stop
    draw a subagent (Claude Code's Agent tool) as a branch of its session.
    Notification tells the owner's phone a session is asking for a permission
    (axor_wrap.remote). Qwen Code has every one of these, by the same names."""
    return EVENTS + ("PostToolUseFailure", "SessionStart", "SubagentStart", "SubagentStop",
                     "Notification") \
        if agent in ("claude-code", "qwen-code") else EVENTS
_MARK = "axor_wrap.cli hook"


def hook_command(agent: str) -> str:
    """Absolute, so the hook works whatever PATH or virtualenv the agent runs
    with: this interpreter, this package. On Windows a line Git Bash, cmd.exe
    and PowerShell all read the same (axor_wrap.windows.command_word), and
    UTF-8 mode: the event comes in UTF-8 whatever the console's code page.
    ``-P``: the session's folder is not put first on the import path — a
    repository with its own ``axor_core`` or ``axor_wrap`` (this package's own
    checkout, the kernel's) ran the hook from its working tree, so the code
    under edit governed its own session."""
    if IS_WINDOWS:
        return f"{command_word(sys.executable)} -X utf8 -P -m axor_wrap.cli hook {agent}"
    return f"{shlex.quote(sys.executable)} -P -m axor_wrap.cli hook {agent}"


def config_path(agent: str, project: Path, user: bool, config_dir: Path | None = None) -> Path:
    """``config_dir``: another account's folder (a CLAUDE_CONFIG_DIR, a
    CODEX_HOME, a QWEN_HOME — axor_wrap.remote.accounts), user-wide like ``--user``."""
    home = Path.home()
    if config_dir is not None and agent in AGENTS:
        return config_dir / ("hooks.json" if agent == "codex" else "settings.json")
    if agent == "claude-code":
        return (home if user else project) / ".claude" / "settings.json"
    if agent == "codex":
        return (home if user else project) / ".codex" / "hooks.json"
    if agent == "qwen-code":
        return (home if user else project) / ".qwen" / "settings.json"
    raise ValueError(f"unknown agent {agent!r}")


def _ours(entry: dict) -> bool:
    return any(_MARK in str(h.get("command", "")) for h in entry.get("hooks", []) or [])


def hooks_stale(agent: str, project: Path, *, user: bool = False,
                config_dir: Path | None = None) -> bool:
    """Whether the config holds an axor hook that is not this one's command:
    written by an older axor-wrap (one without ``-P``), or another interpreter."""
    try:
        data = json.loads(config_path(agent, project, user, config_dir).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    now = hook_command(agent)
    return any(_MARK in str(h.get("command", "")) and h.get("command") != now
               for entries in hooks.values() if isinstance(entries, list)
               for e in entries if isinstance(e, dict)
               for h in e.get("hooks", []) or [] if isinstance(h, dict))


def install(agent: str, project: Path, *, user: bool = False,
            timeout: int = 30, config_dir: Path | None = None) -> Path:
    path = config_path(agent, project, user, config_dir)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    hooks = data.setdefault("hooks", {})
    command = hook_command(agent)
    for event in events_for(agent):
        kept = [e for e in hooks.get(event, []) if not _ours(e)]
        entry: dict = {"hooks": [{"type": "command", "command": command,
                                  "timeout": timeout}]}
        if event in _TOOL_EVENTS:
            entry = {"matcher": "*", **entry}
        hooks[event] = kept + [entry]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def uninstall(agent: str, project: Path, *, user: bool = False) -> Path | None:
    path = config_path(agent, project, user)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    hooks = data.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [e for e in hooks[event] if not _ours(e)]
        if not hooks[event]:
            del hooks[event]
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def has_hooks(agent: str, project: Path, *, user: bool = False,
              config_dir: Path | None = None) -> bool:
    """Whether the config holds an axor hook."""
    try:
        data = json.loads(config_path(agent, project, user, config_dir).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return isinstance(hooks, dict) and any(
        _ours(e) for entries in hooks.values() if isinstance(entries, list)
        for e in entries if isinstance(e, dict))


def agent_on_path(agent: str) -> bool:
    return shutil.which(BINARIES[agent]) is not None


# ── axor_pair: the MCP server agents of a pair write to each other through ────

MCP_NAME = "axor_pair"
WORK_NAME = "axor_work"               # the work API (axor_wrap.work.mcp): hand work to this computer's factory


def _open(name: str) -> str:
    return f"# >>> {name} (axor-wrap)"


def _close(name: str) -> str:
    return f"# <<< {name} (axor-wrap)"


def mcp_command(name: str = MCP_NAME) -> tuple[str, list[str]]:
    if name == WORK_NAME:
        return sys.executable, ["-P", "-m", "axor_wrap.cli", "work", "mcp"]
    return sys.executable, ["-P", "-m", "axor_wrap.agents.pair_mcp"]


def mcp_config_path(agent: str, project: Path, user: bool,
                    config_dir: Path | None = None) -> Path:
    home = Path.home()
    if config_dir is not None and agent in AGENTS:
        # with CLAUDE_CONFIG_DIR set, Claude Code keeps .claude.json in it
        return config_dir / {"claude-code": ".claude.json", "codex": "config.toml"}.get(
            agent, "settings.json")
    if agent == "claude-code":
        # user scope lives in ~/.claude.json; a project's servers in .mcp.json
        return home / ".claude.json" if user else project / ".mcp.json"
    if agent == "codex":
        return (home if user else project) / ".codex" / "config.toml"
    if agent == "qwen-code":
        # Qwen Code: mcpServers in the same settings.json as its hooks
        return (home if user else project) / ".qwen" / "settings.json"
    raise ValueError(f"unknown agent {agent!r}")


def _strip_toml_block(text: str, name: str = MCP_NAME) -> str:
    start = text.find(_open(name))
    end = text.find(_close(name))
    if start == -1 or end == -1 or end < start:
        return text
    return (text[:start].rstrip("\n") + "\n" + text[end + len(_close(name)):].lstrip("\n")
            ).lstrip("\n")


def install_mcp(agent: str, project: Path, *, user: bool = False,
                config_dir: Path | None = None, name: str = MCP_NAME) -> Path:
    """Register axor_pair (or ``name``: axor_work) with the agent CLI.
    Idempotent; every other server is kept. A Codex config that already names
    ``mcp_servers.<name>`` by hand is left alone."""
    path = mcp_config_path(agent, project, user, config_dir)
    command, args = mcp_command(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if agent in ("claude-code", "qwen-code"):
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data.setdefault("mcpServers", {})[name] = {
            "type": "stdio", "command": command, "args": args} if agent == "claude-code" \
            else {"command": command, "args": args}
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path
    text = _strip_toml_block(path.read_text(encoding="utf-8"), name) if path.exists() else ""
    if f"[mcp_servers.{name}]" in text:
        return path
    block = "\n".join([_open(name), f"[mcp_servers.{name}]",
                       f"command = {json.dumps(command)}",
                       f"args = {json.dumps(args)}", _close(name), ""])
    path.write_text((text.rstrip("\n") + "\n\n" if text.strip() else "") + block,
                    encoding="utf-8")
    return path


def uninstall_mcp(agent: str, project: Path, *, user: bool = False, name: str = MCP_NAME) -> Path | None:
    path = mcp_config_path(agent, project, user)
    if not path.exists():
        return None
    if agent in ("claude-code", "qwen-code"):
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") or {}
        if name not in servers:
            return None
        del servers[name]
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path
    text = path.read_text(encoding="utf-8")
    stripped = _strip_toml_block(text, name)
    if stripped == text:
        return None
    path.write_text(stripped, encoding="utf-8")
    return path
