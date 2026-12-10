"""Running a coding-agent CLI as one node of a tree.

:class:`CliAgent` is an axor-core executor (``Invokable``) that runs the agent
non-interactively — ``claude -p`` / ``codex exec`` — in the workspace, with the
node's identity in its environment. The agent's tool calls happen inside its
own process and are governed there, by its hooks and the workspace sidecar;
afterwards the executor reports to the kernel what the node ran and what it read
(``executed_calls`` / ``output_provenance``), which is how a reader's findings
are checked and how its answer carries the taint of what it fetched.

A read-only node is started read-only where the CLI allows it
(``codex --sandbox read-only``, ``claude --disallowedTools Write,Edit,…``), and the
sidecar refuses anything that is not a read on top of that (``AXOR_ACCESS=read``).
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from typing import Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

from axor_wrap.agents.install import events_for, hook_command

_READ_ONLY_CLAUDE_TOOLS = "Write,Edit,MultiEdit,NotebookEdit"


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


def _context_server(store: str) -> tuple[str, list[str]]:
    import sys

    return sys.executable, ["-m", "axor_wrap.agents.context_mcp", store]


def default_argv(agent: str, model: str, prompt: str, *, read_only: bool,
                 last_message_file: str = "",
                 permission_mode: str = "bypassPermissions",
                 context_store: str = "") -> list[str]:
    """The non-interactive command line for an agent. Approval prompts cannot
    be answered in a tree, so the CLI's own prompts are off; the axor hooks are
    the gate (Claude Code runs PreToolUse hooks in every permission mode)."""
    if agent == "claude-code":
        argv = ["claude", "-p", prompt, "--output-format", "json",
                "--settings", _claude_hooks(), "--permission-mode", permission_mode]
        if model:
            argv += ["--model", model]
        if read_only:
            argv += ["--disallowedTools", _READ_ONLY_CLAUDE_TOOLS]
        if context_store:
            command, args = _context_server(context_store)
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
            command, args = _context_server(context_store)
            argv += ["-c", f"mcp_servers.axor_context.command={json.dumps(command)}",
                     "-c", f"mcp_servers.axor_context.args={json.dumps(args)}"]
        return argv + [prompt]
    raise ValueError(f"no default command for agent {agent!r}; give the node a command")


def parse_output(agent: str, stdout: str, last_message: str = "") -> tuple[str, dict]:
    """(final answer, usage) from the CLI's output."""
    usage: dict = {}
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


# a node's answer when it was stopped: the tree reads it as stopped, not done
STOPPED = "[child stopped"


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
        on_start: Callable[[str, str], None] | None = None,
        protected: tuple[str, ...] = (),
        swarm: str = "governed",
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
        # (node_id, task) when a run of this node starts — how a tree learns
        # which plane node each of its runs is, while they run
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

    def _argv(self, prompt: str, last_message_file: str) -> list[str]:
        if self.command:
            return [part.replace("{prompt}", prompt).replace("{model}", self.model)
                    for part in self.command]
        return default_argv(self.agent, self.model, prompt, read_only=self.read_only,
                            last_message_file=last_message_file,
                            context_store=self.context_store)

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
        if self.on_start is not None:
            try:
                self.on_start(envelope.node_id, envelope.task)
            except Exception:  # noqa: BLE001 - a view, never the run
                pass
        fd, last_file = tempfile.mkstemp(prefix="axor-last-", suffix=".txt")
        os.close(fd)
        try:
            proc = await self._start(self._argv(envelope.task, last_file), env,
                                     envelope.node_id)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                text, usage = f"[{self.label} timed out after {self.timeout:.0f}s]", {}
            else:
                with open(last_file, encoding="utf-8", errors="replace") as fh:
                    last = fh.read()
                text, usage = parse_output(self.agent, out.decode(errors="replace"), last)
                if proc.returncode != 0 and not text:
                    tail = err.decode(errors="replace").strip()[-400:]
                    text = f"[{self.label} exited {proc.returncode}: {tail}]"
            if proc.returncode is not None:
                self._exits[envelope.node_id] = {"returncode": proc.returncode,
                                                 "observed_by": "axor-wrap runner"}
                if self.on_exit is not None:
                    try:
                        self.on_exit(envelope.node_id, self._exits[envelope.node_id])
                    except Exception:  # noqa: BLE001 - reporting never fails a run
                        pass
        except FileNotFoundError:
            text, usage = f"[{self.label}: the {self.agent} CLI is not installed here]", {}
        finally:
            os.unlink(last_file)
        if any("stopped from the Control Plane" in str(r[1] if len(r) > 1 else r)
               for r in self._report(envelope.node_id).get("refused", [])):
            # its answer is not the work asked for: the node was stopped
            text = f"{STOPPED} — {self.label} was stopped from the Control Plane]"
        yield ExecutorEvent(kind=ExecutorEventKind.TEXT, payload={"text": text},
                            node_id=envelope.node_id)
        yield ExecutorEvent(kind=ExecutorEventKind.STOP, payload={"usage": usage},
                            node_id=envelope.node_id)

    async def _start(self, argv: list[str], env: dict, node_id: str):  # noqa: ANN202
        """The CLI's process. With a channel key (plan G6) it starts held in a
        shim, its pid is registered with the sidecar, and only then does it
        become the CLI (exec: same pid). A registration that fails leaves the
        node unverified — its report is then not trusted (output_provenance)."""
        from axor_wrap.agents import channel

        if self.channel_key is None or not channel.supported():
            return await asyncio.create_subprocess_exec(
                *argv, cwd=self.workspace, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        import shutil
        import sys

        from axor_wrap.agents import client

        if shutil.which(argv[0], path=env.get("PATH")) is None:
            raise FileNotFoundError(argv[0])
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", channel.SHIM, *argv, cwd=self.workspace, env=env,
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
