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
import os
import re
import tempfile
from collections.abc import AsyncIterator, Callable
from typing import Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

from axor_wrap.agents.install import events_for, hook_command
from axor_wrap.windows import cli_argv

_READ_ONLY_CLAUDE_TOOLS = "Write,Edit,MultiEdit,NotebookEdit"
# Claude Code's own question to its person: nobody is there to answer it in a
# headless run — a node asks through the tree's ``axor_context`` ask tool
_ASK_CLAUDE_TOOL = "AskUserQuestion"
_READ_ONLY_QWEN_TOOLS = "write_file,edit,notebook_edit"
# Qwen Code reads a "system defaults" settings file named by this variable: its
# hooks run beside the user's and the project's, need no approval and load in
# every mode — how a node gets the axor hooks (Qwen Code has no --settings)
QWEN_DEFAULTS_ENV = "QWEN_CODE_SYSTEM_DEFAULTS_PATH"
_QWEN_DEFAULTS = {"linux": "/etc/qwen-code/system-defaults.json",
                  "darwin": "/Library/Application Support/QwenCode/system-defaults.json",
                  "win32": "C:\\ProgramData\\qwen-code\\system-defaults.json"}


def _claude_hooks() -> str:
    """The axor hooks as a ``--settings`` JSON string, so a node is governed
    whether or not the workspace has them installed."""
    command = hook_command("claude-code")
    hooks: dict = {}
    for event in events_for("claude-code"):
        entry: dict = {"hooks": [{"type": "command", "command": command, "timeout": 30}]}
        if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            entry = {"matcher": "*", **entry}
        hooks[event] = [entry]
    return json.dumps({"hooks": hooks})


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

    return sys.executable, ["-m", "axor_wrap.agents.context_mcp", store,
                            *([ask_file] if ask_file else [])]


def default_argv(agent: str, model: str, prompt: str, *, read_only: bool,
                 last_message_file: str = "",
                 permission_mode: str = "bypassPermissions",
                 context_store: str = "", ask_file: str = "") -> list[str]:
    """The non-interactive command line for an agent. Approval prompts cannot
    be answered in a tree, so the CLI's own prompts are off; the axor hooks are
    the gate (Claude Code runs PreToolUse hooks in every permission mode)."""
    if agent == "claude-code":
        argv = ["claude", "-p", prompt, "--output-format", "json",
                "--settings", _claude_hooks(), "--permission-mode", permission_mode]
        if model:
            argv += ["--model", model]
        disallowed = [*([_READ_ONLY_CLAUDE_TOOLS] if read_only else []),
                      *([_ASK_CLAUDE_TOOL] if context_store and ask_file else [])]
        if disallowed:
            argv += ["--disallowedTools", ",".join(disallowed)]
        if context_store:
            command, args = _context_server(context_store, ask_file)
            argv += ["--mcp-config", json.dumps({"mcpServers": {
                "axor_context": {"command": command, "args": args}}})]
        return argv
    if agent == "codex":
        argv = ["codex", "exec", "--json", "--skip-git-repo-check",
                "--sandbox", "read-only" if read_only else "workspace-write"]
        if model:
            argv += ["-m", model]
        if last_message_file:
            argv += ["--output-last-message", last_message_file]
        if context_store:
            command, args = _context_server(context_store, ask_file)
            argv += ["-c", f"mcp_servers.axor_context.command={json.dumps(command)}",
                     "-c", f"mcp_servers.axor_context.args={json.dumps(args)}"]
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
                 "output_tokens": int(u.get("output_tokens", 0) or 0)}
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
UNAVAILABLE_WORDS = {"quota": "was out of quota", "rate": "was rate-limited",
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
        on_start: Callable[[str, str], str | None] | None = None,
        protected: tuple[str, ...] = (),
        swarm: str = "governed",
        fallback: str = "",
        fallback_model: str = "",
        on_fallback: Callable[[str, str, str], None] | None = None,
        fallback_env: dict | None = None,
        fallback_label: str = "",
    ) -> None:
        # plan G10: what the agent may do with its own subagents; plan G6: the
        # run's key, set by run_tree once the sidecar has it — with it, the
        # CLI's pid is registered before the CLI runs
        self.swarm = swarm
        self.channel_key: bytes | None = None
        # the files this node's acceptance check reads: it may not change them
        self.protected = tuple(protected)
        self.run_started: float | None = None   # set by run_tree (plan W1)
        self.context_store = context_store
        # the agent that runs the node when its own could not work at all, and
        # (node_id, what happened, who runs it instead) once it did
        self.fallback, self.fallback_model = fallback, fallback_model
        # a fallback on another account (a provider's: "DeepSeek · deepseek-pro"):
        # what its run starts with on top of the node's, and its name
        self.fallback_env, self.fallback_label = fallback_env, fallback_label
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
        self._reports: dict[str, dict] = {}
        self.registered: dict[str, bool] = {}
        # plan L5: the exits this runner saw — it started and waited on the
        # process, so it is the supervisor that may say the node is destroyed
        self._exits: dict[str, dict] = {}
        self.on_exit: Any = None   # (node_id, exit) -> None, set by run_tree

    @property
    def label(self) -> str:
        return f"{self.agent}/{self.model}" if self.model else self.agent

    def _argv(self, prompt: str, last_message_file: str, agent: str = "",
              model: str | None = None, ask_file: str = "") -> list[str]:
        if self.command and not agent:
            return [part.replace("{prompt}", prompt).replace("{model}", self.model)
                    for part in self.command]
        return default_argv(agent or self.agent, self.model if model is None else model,
                            prompt, read_only=self.read_only,
                            last_message_file=last_message_file,
                            context_store=self.context_store, ask_file=ask_file)

    async def _run(self, prompt: str, env: dict, agent: str = "",
                   model: str | None = None,
                   cwd: str = "", *, node_id: str = "") -> tuple[str, dict, str | None, str]:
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
        argv = self._argv(prompt, last_file, agent, model, ask_file)
        settings = ""
        if who == "qwen-code" and not (self.command and not agent):
            settings = write_qwen_settings(env, self.context_store, ask_file)
            env = {**env, QWEN_DEFAULTS_ENV: settings}
            if env.get("OPENAI_BASE_URL"):
                # a provider account's endpoint, whatever sign-in the person's
                # own Qwen Code settings chose
                argv[1:1] = ["--auth-type", "openai"]
        why: str | None = None
        asked = ""
        try:
            proc = await self._start(cli_argv(argv), env, node_id, cwd or self.workspace)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                text, usage = f"[{label} timed out after {self.timeout:.0f}s]", {}
            else:
                with open(last_file, encoding="utf-8", errors="replace") as fh:
                    last = fh.read()
                stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
                text, usage = parse_output(who, stdout, last)
                why = unavailable(who, proc.returncode or 0, stdout, stderr)
                if proc.returncode != 0 and not text.strip():
                    text = f"{EXITED} — {label} exited {proc.returncode}: {last_lines(stderr)}]"
            if proc.returncode is not None and node_id:
                self._exits[node_id] = {"returncode": proc.returncode,
                                        "observed_by": "axor-wrap runner"}
                if self.on_exit is not None:
                    try:
                        self.on_exit(node_id, self._exits[node_id])
                    except Exception:  # noqa: BLE001 - reporting never fails a run
                        pass
        except FileNotFoundError:
            text, usage, why = f"[{label}: the {who} CLI is not installed here]", {}, "missing"
        finally:
            os.unlink(last_file)
            with open(ask_file, encoding="utf-8", errors="replace") as fh:
                asked = fh.read().strip()[:MAX_QUESTION]
            os.unlink(ask_file)
            if settings:
                os.unlink(settings)
        return text, usage, why, asked

    async def stream(self, envelope: Any) -> AsyncIterator[ExecutorEvent]:
        lineage = getattr(envelope, "lineage", None)
        env = dict(self._env if self._env is not None else os.environ)
        env.update({
            "AXOR_NODE_ID": envelope.node_id,
            "AXOR_PARENT_NODE": (getattr(lineage, "parent_id", "") or ""),
            "AXOR_TREE_RUN": self.tree_run,
            "AXOR_ROLE": self.role,
            "AXOR_ACCESS": "read" if self.read_only else "write",
            "AXOR_PROTECTED": __import__("json").dumps(list(self.protected))
            if self.protected else "",
            "AXOR_CONTEXT_STORE": self.context_store,
            "AXOR_RUN_STARTED": f"{self.run_started:.6f}" if self.run_started else "",
            "AXOR_SPAWN": self.swarm,
        })
        if self.tree_run:
            # the node's commits carry its id, run and context root (plan W3)
            try:
                from axor_wrap.agents.githooks import git_env
                from axor_wrap.agents.sidecar import socket_path

                env.update(git_env(self.workspace,
                                   os.path.dirname(socket_path(self.workspace)), env))
            except Exception:  # noqa: BLE001 - no trailers is not a reason not to run
                pass
        # the context server imports this axor_wrap from wherever it was loaded
        package_parent = str(__import__("pathlib").Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (package_parent, env.get("PYTHONPATH", "")) if p)
        # where this run works: a run of its own may have a worktree of its own
        cwd = self.workspace
        if self.on_start is not None:
            try:
                cwd = self.on_start(envelope.node_id, envelope.task) or cwd
            except Exception:  # noqa: BLE001 - a view, never the run
                pass
        text, usage, why, asked = await self._run(envelope.task, env, cwd=cwd,
                                                  node_id=envelope.node_id)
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
                    self.fallback_model, cwd, node_id=envelope.node_id)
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

    async def _start(self, argv: list[str], env: dict, node_id: str,  # noqa: ANN202
                     cwd: str = ""):
        """The CLI's process. With a channel key (plan G6) it starts held in a
        shim, its pid is registered with the sidecar, and only then does it
        become the CLI (exec: same pid). A registration that fails leaves the
        node unverified — its report is then not trusted (output_provenance)."""
        from axor_wrap.agents import channel

        if self.channel_key is None or not channel.supported():
            return await asyncio.create_subprocess_exec(
                *argv, cwd=cwd or self.workspace, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        import shutil
        import sys

        from axor_wrap.agents import client

        if shutil.which(argv[0], path=env.get("PATH")) is None:
            raise FileNotFoundError(argv[0])
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", channel.SHIM, *argv, cwd=cwd or self.workspace, env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.registered[node_id] = await asyncio.to_thread(
            client.register_node, self.workspace, self.tree_run, node_id, proc.pid,
            self.swarm, self.channel_key)
        assert proc.stdin is not None
        proc.stdin.write(b"g")
        await proc.stdin.drain()
        proc.stdin.close()
        return proc

    def exit_observed(self, node_id: str) -> dict | None:
        """Plan L5: the node's process exit as this runner saw it, or None."""
        return self._exits.get(node_id)

    # ── what the node did, as its hooks saw it ───────────────────────────────

    def _report(self, node_id: str) -> dict:
        if node_id not in self._reports:
            self._reports[node_id] = (self._report_fn(node_id) if self._report_fn
                                      else {"known": False, "calls": [], "sources": []})
        return self._reports[node_id]

    async def artifact_digest(self, node_id: str) -> str | None:
        """The workspace as this child left it, as a commit (``git:<sha>``) —
        what the parent's acceptance check runs on. None outside a git repo."""
        from axor_wrap.agents.accept import GIT_PREFIX, AcceptError, snapshot

        try:
            return GIT_PREFIX + await snapshot(self.workspace)
        except (AcceptError, OSError):
            return None

    def executed_calls(self, node_id: str) -> list[tuple[str, dict]]:
        return [(c[0], c[1]) for c in self._report(node_id).get("calls", [])]

    def output_provenance(self, node_id: str):  # noqa: ANN201 - CausalRoot | None
        """What the node's answer carries. A node its hooks never reported on
        ran ungoverned as far as anyone can tell: its answer is untrusted."""
        from axor_core.contracts.taint import TaintSource
        from axor_core.taint.causal_root import CausalRoot

        report = self._report(node_id)
        if not report.get("known"):
            return CausalRoot.cross_process_in()
        if self.channel_key is not None and not report.get("verified"):
            # plan G6: the node was to speak from a registered process and
            # did not — what it reported may be any process's word
            return CausalRoot.cross_process_in()
        names = {"web": TaintSource.WEB, "mcp": TaintSource.MCP,
                 "child_agent": TaintSource.CHILD_AGENT}
        sources = frozenset(names.get(s, TaintSource.UNKNOWN_EXTERNAL)
                            for s in report.get("sources", []))
        return CausalRoot(sources=sources) if sources else None
