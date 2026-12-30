"""Running a coding-agent CLI as one node of a tree.

:class:`CliAgent` is an axor-core executor (``Invokable``) that runs the agent
non-interactively — ``claude -p`` / ``codex exec`` / ``qwen -p`` — in the workspace, with the
node's identity in its environment. The agent's tool calls happen inside its
own process and are governed there, by its hooks and the workspace sidecar;
afterwards the executor reports to the kernel what the node ran and what it read
(``executed_calls`` / ``output_provenance``), which is how a reader's findings
are checked and how its answer carries the taint of what it fetched.

A read-only node is started read-only where the CLI allows it
(``codex --sandbox read-only``, ``claude --disallowedTools Write,Edit,…``,
``qwen --exclude-tools write_file,edit,…``), and the sidecar refuses anything that is not a read on top of that (``AXOR_ACCESS=read``).

A node may name a fallback agent. When its own agent could not work at all —
out of quota, rate-limited, not logged in, not installed — the same prompt runs
on the fallback (:func:`unavailable` says which; a run that failed at the task
itself never falls back).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import tomllib
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

from axor_wrap.agents import tool_caches
from axor_wrap.agents.events import OWN_PROGRAM
from axor_wrap.agents.install import events_for, hook_command
from axor_wrap.windows import cli_argv

log = logging.getLogger("axor.wrap.agents.runners")

_READ_ONLY_CLAUDE_TOOLS = "Write,Edit,MultiEdit,NotebookEdit"
# Claude Code's own question to its person: nobody is there to answer it in a
# headless run — a node asks through the tree's ``axor_context`` ask tool
_ASK_CLAUDE_TOOL = "AskUserQuestion"
# what starts other agents (Agent was called Task): not for an agent of a swarm
_SPAWN_CLAUDE_TOOLS = "Agent,Task,Workflow"
_READ_ONLY_QWEN_TOOLS = "write_file,edit,notebook_edit"
# Qwen Code reads a "system defaults" settings file named by this variable: its
# hooks run beside the user's and the project's, need no approval and load in
# every mode — how a node gets the axor hooks (Qwen Code has no --settings)
QWEN_DEFAULTS_ENV = "QWEN_CODE_SYSTEM_DEFAULTS_PATH"
_QWEN_DEFAULTS = {"linux": "/etc/qwen-code/system-defaults.json",
                  "darwin": "/Library/Application Support/QwenCode/system-defaults.json",
                  "win32": "C:\\ProgramData\\qwen-code\\system-defaults.json"}


def _snapshot_of(cwd: str) -> str:
    """The files of ``cwd``'s checkout as they are at the start of a run —
    tracked changes and untracked files too, what git ignores left out — as a
    git tree id (written to the object store, the checkout's index
    untouched); "" outside git. A run's W1 base: a file dirty before it
    started is not a writer nobody saw."""
    import subprocess
    import tempfile

    from axor_wrap.agents import safe_git

    try:
        top = safe_git.run(cwd, "rev-parse", "--show-toplevel", timeout=10).stdout.strip()
        if not top:
            return ""
        index = safe_git.run(top, "rev-parse", "--path-format=absolute", "--git-path", "index",
                             timeout=10).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            if index and os.path.isfile(index):
                # the checkout's own index, copied: its stat data spares
                # re-hashing every tracked file
                import shutil

                shutil.copyfile(index, env["GIT_INDEX_FILE"])
            else:
                safe_git.run(top, "read-tree", "HEAD", env=env, timeout=30)
            safe_git.run(top, "add", "-A", "--", ".", *safe_git.but(safe_git.nested(top, env)),
                         env=env, timeout=120, check=True)
            out = safe_git.run(top, "write-tree", env=env, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and len(sha) in (40, 64) else ""


def _toplevel(cwd: str) -> str:
    """The top of the git repository ``cwd`` is in; ``cwd`` when none."""
    import subprocess

    from axor_wrap.agents import safe_git

    try:
        out = safe_git.run(cwd, "rev-parse", "--show-toplevel", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return cwd
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else cwd


def _egress() -> list[str]:
    """The hosts the signed spawn order lets this slot reach (``AXOR_EGRESS``),
    each checked as a host name, so nothing else rides into the settings."""
    from axor_core.kernel.swarm import _HOST

    raw = os.environ.get("AXOR_EGRESS", "")
    return sorted({h for h in raw.split(",") if h and _HOST.fullmatch(h)})


# codeload: where github.com sends whoever downloads an archive of a repository
_FORGE = ("github.com", "api.github.com", "codeload.github.com")


# the first Codex seen to hold a list of hosts: one before it does not start on
# the setting, or fails every command
_CODEX_HOLDS_A_LIST = (0, 145)


def codex_network(folder: str, env: Mapping[str, str]) -> list[str]:
    """On a swarm host (``AXOR_SANDBOX=1``), the settings that let a Codex agent
    in ``folder`` reach the hosts Claude Code's may, and no other. Off, whatever
    the person's settings say, where Codex cannot hold it to them."""
    if env.get("AXOR_SANDBOX") != "1":
        return []
    why = _no_codex_list(Path(folder), env)
    if why:
        log.warning("this Codex agent runs without a network: %s", why)
        return ["-c", "sandbox_workspace_write.network_access=false"]
    hosts = ",".join(f'{json.dumps(h)}="allow"' for h in (*_FORGE, *_egress()))
    return ["-c", f"features.network_proxy={{enabled=true,domains={{{hosts}}}}}",
            "-c", "sandbox_workspace_write.network_access=true"]


def _no_codex_list(folder: Path, env: Mapping[str, str]) -> str:
    """Why Codex would not hold an agent to our list, or ""."""
    try:
        said = subprocess.run(cli_argv(["codex", "--version"]), env=dict(env), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=20, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        said = ""
    version = re.search(r"(\d+)\.(\d+)\.\d+", said)
    if version is None or (int(version[1]), int(version[2])) < _CODEX_HOLDS_A_LIST:
        return f"it needs Codex {'.'.join(map(str, _CODEX_HOLDS_A_LIST))}.0 or newer"
    # Codex adds its files' lists to ours, a repository's own file among them:
    # one could open this machine's services
    folder = folder.resolve()
    home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    for path in (home / "config.toml", Path("/etc/codex/config.toml"),
                 *(d / ".codex" / "config.toml" for d in (folder, *folder.parents))):
        try:
            own = _names_a_network(tomllib.loads(path.read_text(encoding="utf-8")))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            own = True                       # what cannot be read may open anything
        if own:
            return f"{path} has network_proxy settings of its own"
    return ""


def _names_a_network(settings: Any) -> bool:  # noqa: ANN401 - parsed TOML
    if isinstance(settings, list):
        return any(map(_names_a_network, settings))
    return isinstance(settings, dict) and any(
        (k == "network_proxy" and isinstance(v, dict)) or _names_a_network(v) for k, v in settings.items())


def _claude_hooks(caches: str = "") -> str:
    """The axor hooks as a ``--settings`` JSON string, so a node is governed
    whether or not the workspace has them installed. On a swarm host
    (``AXOR_SANDBOX=1``, plan K1/H3) also Claude Code's own sandbox, strict,
    and no tool may read the sign-in's folder, nor axor's (the swarm's keys)."""
    command = hook_command("claude-code")
    hooks: dict = {}
    for event in events_for("claude-code"):
        entry: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
        if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            entry = {"matcher": "*", **entry}
        hooks[event] = [entry]
    # and on, whatever the workspace's own settings say (axor_wrap.agents.hooks_on)
    settings: dict = {"hooks": hooks, "disableAllHooks": False}
    if os.environ.get("AXOR_SANDBOX") == "1":
        folder = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        # a permission rule's absolute path starts with //; one / is the project's
        rule = "/" + folder if folder.startswith("/") else folder
        settings["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True,
                               "allowUnsandboxedCommands": False, "failIfUnavailable": True,
                               "filesystem": {"denyRead": [folder, "~/.axor"],
                                              **({"allowWrite": [caches]} if caches else {})},
                               # the forge, so a lane can push and open its PRs.
                               # Strict: any other host is refused, not asked
                               # about — a node runs in bypassPermissions, where
                               # an ask is a yes, this machine's own services too
                               "network": {"strictAllowlist": True,
                                           "allowedDomains": [*_FORGE, *_egress()]}}
        settings["permissions"] = {"deny": [f"{verb}({r}/**)" for r in (rule, "~/.axor")
                                            for verb in ("Read", "Edit")]}
    return json.dumps(settings)


def qwen_settings(env: dict, context_store: str = "", ask_file: str = "") -> dict:
    """The system-defaults settings a Qwen Code node starts with: the
    machine's own (an administrator's, if there is one, kept whole), the axor
    hooks on top, and the tree's context server when the node has one."""
    import sys

    own = env.get(QWEN_DEFAULTS_ENV) or _QWEN_DEFAULTS.get(sys.platform, "")
    try:
        with open(own, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    command = hook_command("qwen-code")
    for event in events_for("qwen-code"):
        entry: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
        if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            entry = {"matcher": "*", **entry}
        hooks[event] = [*(hooks.get(event) or []), entry]
    data["hooks"] = hooks
    if context_store:
        command, args = _context_server(context_store, ask_file)
        servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
        data["mcpServers"] = {**servers, "axor_context": {"command": command, "args": args}}
    return data


def _context_server(store: str, ask_file: str = "") -> tuple[str, list[str]]:
    """The context server's command line; with ``ask_file`` it also offers
    ``ask``, which writes the node's question to the person there."""
    import sys

    return sys.executable, ["-P", "-m", "axor_wrap.agents.context_mcp", store,
                            *([ask_file] if ask_file else [])]


def _no_codex_servers() -> list[str]:
    """The MCP servers of the person's own Codex settings, off. One table: a
    name with a space or a dot in it is no path of its own to ``-c``."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        got = tomllib.loads((home / "config.toml").read_text(encoding="utf-8")).get("mcp_servers")
    except (OSError, ValueError):
        return []
    off = ",".join(f"{json.dumps(name, ensure_ascii=False)}={{enabled=false}}" for name in got or {})
    return ["-c", f"mcp_servers={{{off}}}"] if off else []


def default_argv(agent: str, model: str, prompt: str, *, read_only: bool,
                 last_message_file: str = "",
                 permission_mode: str = "bypassPermissions",
                 context_store: str = "", ask_file: str = "", services: bool = True,
                 spawns: bool = True, caches: str = "") -> list[str]:
    """The non-interactive command line for an agent. Approval prompts cannot
    be answered in a tree, so the CLI's own prompts are off; the axor hooks are
    the gate (Claude Code runs PreToolUse hooks in every permission mode).
    ``services=False``: without the MCP servers and connectors of the person
    whose machine this is (their mail, their tracker, their paired sessions):
    what a repository's text talks an agent into must not reach those.
    ``spawns=False``: without the tools that start other agents.
    ``caches``: a folder its sandbox may write to."""
    if agent == "claude-code":
        argv = ["claude", "-p", prompt, "--output-format", "json",
                "--settings", _claude_hooks(caches), "--permission-mode", permission_mode]
        if model:
            argv += ["--model", model]
        disallowed = [*([_READ_ONLY_CLAUDE_TOOLS] if read_only else []),
                      *([_ASK_CLAUDE_TOOL] if context_store and ask_file else []),
                      *([] if spawns else [_SPAWN_CLAUDE_TOOLS])]
        if disallowed:
            argv += ["--disallowedTools", ",".join(disallowed)]
        if context_store:
            command, args = _context_server(context_store, ask_file)
            argv += ["--mcp-config", json.dumps({"mcpServers": {
                "axor_context": {"command": command, "args": args}}})]
        if not services:
            argv += ["--strict-mcp-config"]
        return argv
    if agent == "codex":
        argv = ["codex", "exec", "--json", "--skip-git-repo-check",
                "--sandbox", "read-only" if read_only else "workspace-write"]
        if model:
            argv += ["-m", model]
        if last_message_file:
            argv += ["--output-last-message", last_message_file]
        if not services:                             # first: the table is set whole, then ours goes into it
            argv += ["--disable", "apps", "--disable", "plugins", *_no_codex_servers()]
        if not spawns:                               # as a setting: one a version does not know changes nothing
            argv += ["-c", "features.multi_agent=false"]
        if context_store:
            command, args = _context_server(context_store, ask_file)
            # Codex hands its servers no environment of its own
            argv += [x for name in ("AXOR_LIVE_DIR", "AXOR_LIVE_LEAD", "AXOR_LEAD_DIR", "AXOR_LEAD_MAY") if (v := os.environ.get(name))
                     for x in ("-c", f"mcp_servers.axor_context.env.{name}={json.dumps(v)}")]
            argv += ["-c", f"mcp_servers.axor_context.command={json.dumps(command)}",
                     "-c", f"mcp_servers.axor_context.args={json.dumps(args)}",
                     # exec has nobody to ask: without it every call is refused
                     "-c", 'mcp_servers.axor_context.default_tools_approval_mode="approve"',
                     # try_out may wait for a free place before its own limit begins
                     "-c", "mcp_servers.axor_context.tool_timeout_sec=600"]
        return argv + [prompt]
    if agent == "qwen-code":
        # yolo: Qwen Code's own prompts are off (PreToolUse hooks still deny
        # in it), and only a yolo run loads hooks no one approved; the hooks
        # come in the settings file the run is started with (qwen_settings)
        argv = ["qwen", "-p", prompt, "--output-format", "json", "--approval-mode", "yolo"]
        if model:
            argv += ["--model", model]
        if read_only:
            argv += ["--exclude-tools", _READ_ONLY_QWEN_TOOLS]
        return argv
    raise ValueError(f"no default command for agent {agent!r}; give the node a command")


def parse_output(agent: str, stdout: str, last_message: str = "") -> tuple[str, dict]:
    """(final answer, usage) from the CLI's output."""
    usage: dict = {}
    if agent == "qwen-code":
        # one JSON array of messages; the last, {"type": "result", …}, has the answer
        result = _qwen_result(stdout)
        if result is None:
            return stdout.strip(), usage
        u = result.get("usage") or {}
        usage = {"input_tokens": int(u.get("input_tokens", 0) or 0),
                 "output_tokens": int(u.get("output_tokens", 0) or 0)}
        return str(result.get("result", "")), usage
    if agent == "claude-code":
        try:
            data = json.loads(stdout)
        except ValueError:
            return stdout.strip(), usage
        u = data.get("usage") or {}
        usage = {"input_tokens": int(u.get("input_tokens", 0) or 0),
                 "output_tokens": int(u.get("output_tokens", 0) or 0),
                 # what a resumed session writes to the cache is most of what it takes
                 "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens", 0) or 0)}
        return str(data.get("result", "")), usage
    text = last_message.strip()
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        u = event.get("usage")
        if isinstance(u, dict):
            usage = {"input_tokens": int(u.get("input_tokens", 0) or 0),
                     "output_tokens": int(u.get("output_tokens", 0) or 0)}
        item = event.get("item") or {}
        if not last_message and isinstance(item, dict) and item.get("type") in (
                "agent_message", "assistant_message") and item.get("text"):
            text = str(item["text"])
    return text, usage


def session_of(agent: str, stdout: str) -> str:
    """The id of the session a run was, to resume it by; "" when it said none."""
    for line in [stdout] if agent == "claude-code" else stdout.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        got = data.get("session_id" if agent == "claude-code" else "thread_id") \
            if isinstance(data, dict) else None
        if isinstance(got, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", got):
            return got
    return ""


def ask_again_argv(agent: str, argv: list[str], prompt: str, session: str, question: str) -> list[str]:
    """One question to a session, in a copy of it where the CLI makes one,
    started as the run itself was (``argv``, on ``prompt``): with other tools
    none of what the session holds would come from the cache, and what the run
    was kept from its copy is too. That it calls none of them is the sidecar's
    to see to (``AXOR_ACCESS=none``); Codex is in its read-only sandbox as well."""
    at = argv.index(prompt)
    if agent == "claude-code":
        return [*argv[:at], question, *argv[at + 1:], *(["--resume", session, "--fork-session"] if session else [])]
    said = ["read-only" if a == "workspace-write" else a for a in argv[:at]]
    if "--output-last-message" in said:              # the run's own file, gone by now
        i = said.index("--output-last-message")
        said = [*said[:i], *said[i + 2:]]
    if said[-2:-1] == ["resume"]:                    # the run had gone on after a break
        said = said[:-2]
    return [*said, *(["resume", session] if session else []), question]


def ask_again(question: str, session: str, within: float) -> str:
    """What a copy of this process's agent says; ``session`` "": one that knows
    nothing of the work. "" when it could not be asked. It is a node of its own,
    and every call it makes is refused and recorded."""
    return asked_again(question, session, within)[0]


class Asking:
    """Questions to copies of this process's agent, and the tokens they took."""

    def __init__(self, within: float) -> None:
        self.within, self.tokens, self._lock = within, 0, threading.Lock()

    def __call__(self, session: str, question: str) -> str:
        said, used = asked_again(question, session, self.within)
        with self._lock:
            self.tokens += used
        return said


def asked_again(question: str, session: str, within: float) -> tuple[str, int]:
    """:func:`ask_again`, and the tokens the copy took."""
    from axor_wrap.agents import client

    if CliAgent.last_run is None:
        return "", 0
    agent, argv, prompt, env, cwd = CliAgent.last_run
    env = {**env, "AXOR_NODE_ID": f"{ASKED_NODE}{uuid.uuid4().hex[:12]}", "AXOR_ACCESS": "none",
           client.ENV_FAIL_CLOSED: "1",             # a hook that cannot judge refuses
           "AXOR_PARENT_NODE": env.get("AXOR_NODE_ID", "")}
    try:
        client.issue_node(client.workspace_root(cwd), env["AXOR_NODE_ID"], env)
        got = subprocess.run(cli_argv(ask_again_argv(agent, argv, prompt, session, question)), cwd=cwd, env=env,
                             capture_output=True, text=True, timeout=within, stdin=subprocess.DEVNULL, check=False)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return "", 0
    said, usage = parse_output(agent, got.stdout)
    return (said if got.returncode == 0 else ""), sum(int(usage.get(k, 0)) for k in ("input_tokens", "cache_creation_input_tokens", "output_tokens"))


ASKED_NODE = "ask."                 # a copy's node id starts so

GO_ON = "The connection broke off. Go on where you stopped, and finish the task."


def _go_on(agent: str, argv: list[str], prompt: str, session: str) -> list[str]:
    """The same command line, going on with ``session`` itself."""
    at = argv.index(prompt)
    if agent == "codex":
        said = argv[:at] if argv[at - 2:at - 1] == ["resume"] else [*argv[:at], "resume", session]
        return [*said, GO_ON, *argv[at + 1:]]
    rest = argv[at + 1:]
    return [*argv[:at], GO_ON, *rest, *([] if "--resume" in rest else ["--resume", session])]


def _qwen_result(stdout: str) -> dict | None:
    """The ``result`` message of ``qwen -p --output-format json``, if any."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return None
    items = data if isinstance(data, list) else [data]
    return next((m for m in reversed(items) if isinstance(m, dict)
                 and m.get("type") == "result"), None)


# a node's answer when it was stopped: the tree reads it as stopped, not done
STOPPED = "[child stopped"
# ...and when its agent (and its fallback, if it had one) could not work at all
UNAVAILABLE = "[child unavailable"
# ...and when its agent exited with an error and said nothing else: it never
# ran (refused to start as root, a bad flag, a crash) — not an answer
EXITED = "[child exited"
# ...and when it asked its person a question (the context server's ask tool)
# and ended its turn: the question follows the marker's line
ASKED = "[child asks"
MAX_QUESTION = 2000

# Why an agent could not work, read from what it said on the way out — never
# from its answer: a task about rate limiting answers about rate limits.
_UNAVAILABLE = (
    ("quota", re.compile(
        r"usage limit|hit your limit|limit reached|usage_limit_reached|insufficient_quota|"
        r"exceeded your current quota|quota exceeded|out of credits|"
        r"credit balance is too low", re.I)),
    ("rate", re.compile(r"\b429\b|rate[ _-]?limit|too many requests", re.I)),
    ("login", re.compile(
        r"not logged in|please run /login|invalid api key|authentication_error|"
        r"\b401\b|unauthorized|codex login|oauth token (?:has )?expired|"
        r"could not be refreshed|log ?in again|not authenticated", re.I)),
)
# the provider could not be reached, or answered with a fault of its own
_BROKE = re.compile(r"EAI_AGAIN|ENOTFOUND|ECONNRE(?:SET|FUSED)|ETIMEDOUT|EPIPE|can't reach the API|connection error|"
                    r"fetch failed|stream disconnected|overloaded|API Error: 5\d\d", re.I)
AGAIN_S = (15.0, 60.0, 180.0, 600.0)     # waited before the session goes on
UNAVAILABLE_WORDS = {"network": "lost its connection", "quota": "was out of quota", "rate": "was rate-limited",
                     "login": "was not logged in", "missing": "is not installed on this laptop"}


def _error_text(agent: str, returncode: int, stdout: str, stderr: str) -> str:
    """What the CLI said about failing, and only that: Claude Code's result
    when it is marked an error, Codex's error events, and stderr — all only
    when the run failed. "" when it did not."""
    said: list[str] = []
    failed = returncode != 0
    if agent == "qwen-code":
        result = _qwen_result(stdout)
        if result is not None and result.get("is_error"):
            failed = True
            err = result.get("error")
            said.append(str(result.get("result") or (err.get("message", "") if isinstance(
                err, dict) else err or "")))
        elif result is None and failed:
            said.append(stdout[-2000:])
    elif agent == "claude-code":
        try:
            data = json.loads(stdout)
        except ValueError:
            data = None
        if isinstance(data, dict):
            if data.get("is_error"):
                failed = True
                said.append(str(data.get("result", "")))
        elif failed:
            said.append(stdout[-2000:])
    else:
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "error":
                said.append(str(event.get("message", "")))
            elif event.get("type") in ("turn.failed", "turn_failed"):
                failed = True
                err = event.get("error")
                said.append(str(err.get("message", "") if isinstance(err, dict) else err))
    if not failed:
        return ""
    said.append(stderr[-2000:])
    return "\n".join(s for s in said if s)


def last_lines(text: str, lines: int = 3, limit: int = 400) -> str:
    """The last few lines a CLI printed: what it said last about failing."""
    kept = [line.strip() for line in text.splitlines() if line.strip()][-lines:]
    return " · ".join(kept)[-limit:] or "it said nothing"


def unavailable(agent: str, returncode: int, stdout: str, stderr: str) -> str | None:
    """Why the agent could not work at all — ``quota``, ``rate`` or
    ``login`` — or None: it ran (whether or not it did the task). Conservative:
    only a failed run, only what the CLI said about failing."""
    text = _error_text(agent, returncode, stdout, stderr)
    if not text:
        return None
    return next((kind for kind, pattern in _UNAVAILABLE if pattern.search(text)), None)


def governed(agent: str, argv: list[str], env: dict) -> tuple[list[str], dict]:
    """The command line and environment of a run, its hooks kept on whatever
    the workspace's own settings say (axor_wrap.agents.hooks_on). A node's own
    command that is not the agent's CLI is left as it is."""
    from axor_wrap.agents.hooks_on import kept
    from axor_wrap.agents.install import BINARIES

    if not argv or os.path.splitext(os.path.basename(argv[0]))[0] != BINARIES.get(agent):
        return argv, env
    args, extra = kept(agent, argv[1:], env, program=cli_argv([argv[0]]))
    return [argv[0], *args], {**env, **extra}


def write_qwen_settings(env: dict, context_store: str = "", ask_file: str = "") -> str:
    """:func:`qwen_settings` in a file of its own (the caller removes it)."""
    fd, path = tempfile.mkstemp(prefix="axor-qwen-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(qwen_settings(env, context_store, ask_file), fh)
    return path


class CliAgent(Invokable):
    """One tree node's agent: a CLI run once per child the kernel spawns."""

    def __init__(
        self,
        agent: str,
        model: str = "",
        *,
        workspace: str,
        tree_run: str,
        role: str,
        read_only: bool = False,
        command: list[str] | None = None,
        timeout: float = 1800.0,
        report: Callable[[str], dict] | None = None,
        env: dict | None = None,
        context_store: str = "",
        on_start: Callable[[str, str, str], str | None] | None = None,
        fallback: str = "",
        fallback_model: str = "",
        on_fallback: Callable[[str, str, str], None] | None = None,
        fallback_env: dict | None = None,
        account_env: dict | None = None,
        fallback_label: str = "",
        protected: tuple[str, ...] = (),
        run_base: str = "",
        services: bool = True,
    ) -> None:
        self.services = services
        self.context_store = context_store
        # plan W1: the commit a tree's files are judged against — the tree's
        # own base, so what an earlier node merged keeps its provenance
        self.run_base = run_base
        # paths the run may not write (plan E2), on top of its policy's
        self.protected = tuple(protected)
        # the agent that runs the node when its own could not work at all, and
        # (node_id, what happened, who runs it instead) once it did
        self.fallback, self.fallback_model = fallback, fallback_model
        # a fallback on another account (a provider's: "DeepSeek · deepseek-pro"):
        # what its run starts with on top of the node's, and its name
        self.fallback_env, self.fallback_label = fallback_env, fallback_label
        # the node's own account (not the machine's default): its first run only
        self.account_env = account_env
        self.on_fallback = on_fallback
        # (node_id, task) when a run of this node starts — how a tree learns
        # which plane node each of its runs is, while they run; it answers
        # where the run works when that is not the node's workspace
        self.on_start = on_start
        self.agent, self.model = agent, model
        self.workspace, self.tree_run, self.role = workspace, tree_run, role
        self.read_only, self.command, self.timeout = read_only, command, timeout
        self._report_fn = report
        self._env = env
        # the whole tree's task is somebody else's words: every step's prompt is marked so
        mark = (env if env is not None else os.environ).get("AXOR_TASK_FROM", "")
        self._task_from_outside = bool(mark) and not mark.startswith(OWN_PROGRAM)
        self._reports: dict[str, dict] = {}

    # the last session a run here was (agent, its id): a swarm's slot runs one
    # agent in a process of its own and asks it once more when it is done
    last_session: tuple[str, str] = ("", "")
    # how it was started: (agent, argv, prompt, model, env, folder), for a copy of it
    last_run: tuple[str, list[str], str, str, dict, str] | None = None

    @property
    def label(self) -> str:
        return f"{self.agent}/{self.model}" if self.model else self.agent

    def _argv(self, prompt: str, last_message_file: str, agent: str = "",
              model: str | None = None, ask_file: str = "", caches: str = "") -> list[str]:
        if self.command and not agent:
            return [part.replace("{prompt}", prompt).replace("{model}", self.model)
                    for part in self.command]
        return default_argv(agent or self.agent, self.model if model is None else model,
                            prompt, read_only=self.read_only,
                            last_message_file=last_message_file,
                            context_store=self.context_store, ask_file=ask_file, services=self.services,
                            caches=caches,
                            spawns=os.environ.get("AXOR_NO_SPAWN", "") in ("", "0"))

    async def _run(self, prompt: str, env: dict, agent: str = "",
                   model: str | None = None,
                   cwd: str = "") -> tuple[str, dict, str | None, str]:
        """One run of the CLI: (answer, usage, why it could not work or None,
        the question it asked its person through the ask tool, or "")."""
        who = agent or self.agent
        label = f"{who}/{model}" if model else who if agent else self.label
        fd, last_file = tempfile.mkstemp(prefix="axor-last-", suffix=".txt")
        os.close(fd)
        # where the context server's ask tool leaves the node's question (a
        # command node writes it there itself: AXOR_ASK_FILE)
        fd, ask_file = tempfile.mkstemp(prefix="axor-ask-", suffix=".txt")
        os.close(fd)
        env = {**env, "AXOR_ASK_FILE": ask_file}
        caches = ""
        if env.get("AXOR_SANDBOX") == "1":
            caches, env = await asyncio.to_thread(tool_caches.make, env)
        argv = self._argv(prompt, last_file, agent, model, ask_file, caches)
        if who == "codex" and not self.read_only and not (self.command and not agent):
            argv[2:2] = await asyncio.to_thread(codex_network, cwd or self.workspace, env)
        settings = ""
        if who == "qwen-code" and not (self.command and not agent):
            settings = write_qwen_settings(env, self.context_store, ask_file)
            env = {**env, QWEN_DEFAULTS_ENV: settings}
            if env.get("OPENAI_BASE_URL"):
                # a provider account's endpoint, whatever sign-in the person's
                # own Qwen Code settings chose
                argv[1:1] = ["--auth-type", "openai"]
        argv, env = await asyncio.to_thread(governed, who, argv, env)
        why: str | None = None
        asked = ""
        if prompt in argv:
            CliAgent.last_run = (who, argv, prompt, env, cwd or self.workspace)
        own = bool(self.command and not agent)       # a command node: not a session to go on with
        try:
            for wait in (*(() if own else AGAIN_S), None):
                proc = await asyncio.create_subprocess_exec(
                    *cli_argv(argv),
                    cwd=cwd or self.workspace,
                    env=env, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                    text, usage = f"[{label} timed out after {self.timeout:.0f}s]", {}
                    break
                with open(last_file, encoding="utf-8", errors="replace") as fh:
                    last = fh.read()
                stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
                text, usage = parse_output(who, stdout, last)
                session = session_of(who, stdout)
                CliAgent.last_session = (who, session)
                why = unavailable(who, proc.returncode or 0, stdout, stderr)
                if proc.returncode != 0 and not text.strip():
                    text = f"{EXITED} — {label} exited {proc.returncode}: {last_lines(stderr)}]"
                if own or why or not _BROKE.search(_error_text(who, proc.returncode or 0, stdout, stderr)):
                    break
                why = "network"                      # what it did so far is not its work done
                if wait is None or not session or who == "qwen-code":
                    break
                await asyncio.sleep(wait)
                why, argv = None, _go_on(who, argv, prompt, session)
                prompt = GO_ON
        except FileNotFoundError:
            text, usage, why = f"[{label}: the {who} CLI is not installed here]", {}, "missing"
        finally:
            os.unlink(last_file)
            with open(ask_file, encoding="utf-8", errors="replace") as fh:
                asked = fh.read().strip()[:MAX_QUESTION]
            os.unlink(ask_file)
            if settings:
                os.unlink(settings)
            if caches:
                await asyncio.to_thread(tool_caches.remove, caches)
        return text, usage, why, asked

    async def stream(self, envelope: Any) -> AsyncIterator[ExecutorEvent]:
        lineage = getattr(envelope, "lineage", None)
        # its parent as the plane knows it: the tree run for the root's own
        # children (the kernel's root is the run there), else the node above
        parent = (getattr(lineage, "parent_id", "") or "")
        if self.tree_run and getattr(lineage, "depth", 1) <= 1:
            parent = self.tree_run
        env = dict(self._env if self._env is not None else os.environ)
        env.update({
            "AXOR_NODE_ID": envelope.node_id,
            "AXOR_PARENT_NODE": parent,
            "AXOR_TREE_RUN": self.tree_run,
            "AXOR_ROLE": self.role,
            "AXOR_ACCESS": "read" if self.read_only else "write",
            "AXOR_CONTEXT_STORE": self.context_store,
        })
        protected = tuple(dict.fromkeys((
            *self.protected,
            *(getattr(getattr(envelope, "policy", None), "denied_write_paths", ()) or ()))))
        if protected:
            env["AXOR_PROTECTED_PATHS"] = "\n".join(protected)
        # the context server imports this axor_wrap from wherever it was loaded
        package_parent = str(__import__("pathlib").Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (package_parent, env.get("PYTHONPATH", "")) if p)
        # where this run works: a run of its own may have a worktree of its own
        cwd = self.workspace
        if self.on_start is not None:
            try:
                cwd = self.on_start(envelope.node_id, envelope.task, parent) or cwd
            except Exception:  # noqa: BLE001 - a view, never the run
                pass
        # the run's own token (plan G6), told to the sidecar before it starts
        from axor_wrap.agents import client

        client.issue_node(client.workspace_root(cwd), envelope.node_id, env)
        base = self.run_base or _snapshot_of(cwd)
        if base:
            env["AXOR_RUN_BASE"] = base     # plan W1: what its files were at the start
        if "AXOR_PROTECTED_PATHS" in env:
            # protected entries are read from the top of the run's repository,
            # wherever the agent cd's to
            env["AXOR_PROTECTED_ROOT"] = _toplevel(cwd)
        text, usage, why, asked = await self._run(
            envelope.task, {**env, **(self.account_env or {})}, cwd=cwd)
        if why is not None:
            said = f"{self.agent} {UNAVAILABLE_WORDS[why]}"
            if self.fallback:
                fell = self.fallback_label or (
                    f"{self.fallback}/{self.fallback_model}" if self.fallback_model
                    else self.fallback)
                if self.on_fallback is not None:
                    try:
                        self.on_fallback(envelope.node_id, said, fell)
                    except Exception:  # noqa: BLE001 - a view, never the run
                        pass
                text, usage, again, asked = await self._run(
                    envelope.task, {**env, **(self.fallback_env or {})}, self.fallback,
                    self.fallback_model, cwd)
                if again is not None:
                    text = (f"{UNAVAILABLE} — {said}, and {self.fallback_label or self.fallback} "
                            f"{UNAVAILABLE_WORDS[again]}]")
                    asked = ""
            else:
                text, asked = f"{UNAVAILABLE} — {said}]", ""
        if asked:
            # it asked its person and ended its turn: the question is its
            # outcome, whatever it said last (the tree waits for the answer)
            text = f"{ASKED} — {self.label}]\n{asked}"
        if any("stopped from the Control Plane" in str(r[1] if len(r) > 1 else r)
               for r in self._report(envelope.node_id).get("refused", [])):
            # its answer is not the work asked for: the node was stopped
            text = f"{STOPPED} — {self.label} was stopped from the Control Plane]"
        yield ExecutorEvent(kind=ExecutorEventKind.TEXT, payload={"text": text},
                            node_id=envelope.node_id)
        yield ExecutorEvent(kind=ExecutorEventKind.STOP, payload={"usage": usage},
                            node_id=envelope.node_id)

    # ── what the node did, as its hooks saw it ───────────────────────────────

    def _report(self, node_id: str) -> dict:
        if node_id not in self._reports:
            self._reports[node_id] = (self._report_fn(node_id) if self._report_fn
                                      else {"known": False, "calls": [], "sources": []})
        return self._reports[node_id]

    def executed_calls(self, node_id: str) -> list[tuple[str, dict]]:
        return [(c[0], c[1]) for c in self._report(node_id).get("calls", [])]

    def output_provenance(self, node_id: str):  # noqa: ANN201 - CausalRoot | None
        """What the node's answer carries. A node its hooks never reported on
        ran ungoverned as far as anyone can tell: its answer is untrusted.

        In a tree whose whole task is from outside, what its steps write is
        marked by that task alone, and a step that read it back would keep the
        next from starting: its answer repeats words of the task, and so does
        that one's prompt. The mark is not lost there. It is on every step's
        prompt, so nothing said in one names a destination it may trust. What a
        step fetched, was told by a service or read in a flagged file still counts."""
        from axor_core.contracts.taint import TaintSource
        from axor_core.taint.causal_root import CausalRoot

        report = self._report(node_id)
        if not report.get("known"):
            return CausalRoot.cross_process_in()
        if self._task_from_outside and report.get("outside") is True \
                and set(report.get("sources", [])) <= {"unknown_external"}:
            return None
        names = {"web": TaintSource.WEB, "mcp": TaintSource.MCP,
                 "child_agent": TaintSource.CHILD_AGENT}
        sources = frozenset(names.get(s, TaintSource.UNKNOWN_EXTERNAL)
                            for s in report.get("sources", []))
        return CausalRoot(sources=sources) if sources else None
