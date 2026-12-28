"""The hook protocol of each agent CLI, read in and answered back.

Claude Code, Codex and Qwen Code speak nearly the same protocol (Qwen Code
copied Claude Code's hooks, event names and answers included): one JSON object on stdin
(``session_id``, ``cwd``, ``hook_event_name``, ``tool_name``, ``tool_input``,
``tool_response`` …), and a PreToolUse hook denies with
``{"hookSpecificOutput": {"hookEventName": "PreToolUse",
"permissionDecision": "deny", "permissionDecisionReason": …}}`` on stdout. What
differs is the tool vocabulary (``taxonomy.py``) and where the config lives
(``install.py``).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

AGENTS = ("claude-code", "codex", "qwen-code")
# the agents that take Claude Code's richer answers: a Stop hook's block (go on
# with this), a systemMessage shown to the person, continue: false
CLAUDE_LIKE = ("claude-code", "qwen-code")

# hook_event_name → the sidecar's event kind
_KINDS = {
    "PreToolUse": "pre_tool",
    "PostToolUse": "post_tool",
    # Claude Code: a call that failed — a non-zero exit, a tool error —
    # arrives here instead of PostToolUse, with `error` ("Exit code 1\n…")
    "PostToolUseFailure": "post_tool",
    "UserPromptSubmit": "prompt",
    "Stop": "stop",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "SessionStart": "session_start",
    "SessionEnd": "session_end",
    # Claude Code: a dialog asking the person (permission, a question), or the
    # idle reminder — seen only by the remote-sessions registry, never the sidecar
    "Notification": "notification",
}


# the tools that start agents a person works with (outside-tools §8.1): a
# session one of them started says which, by the tool's own mark in its
# environment, or AXOR_LAUNCHER (set by axor's plugin for the tool)
# (T3 Code: T3CODE_THREAD_ID, set on every agent of a thread but Codex's
# app-server, which serves many threads; connect sets AXOR_LAUNCHER=t3code on
# its Claude and Codex providers for that)
# (Vibe Kanban: VK_WORKSPACE_ID, which it puts into every agent process it starts)
# Symphony puts nothing of its own in its agents' environment: connect puts
# AXOR_LAUNCHER=symphony in its codex.command
# (Gas Town: GT_ROLE, which it sets on each agent it starts and its shell
# integration does not; Claude Squad sets nothing: _claude_squad below)
LAUNCHERS = ("orca", "bb", "t3code", "paseo", "vibekanban", "symphony", "gastown", "claudesquad", "gnomish", "legion")
_LAUNCHER_ENV = (("ORCA_WORKTREE_ID", "orca"), ("ORCA_TERMINAL_HANDLE", "orca"),
                 ("BB_THREAD_ID", "bb"), ("T3CODE_THREAD_ID", "t3code"),
                 ("PASEO_AGENT_ID", "paseo"),      # Paseo: on every agent it starts, Codex's app-server too
                 ("VK_WORKSPACE_ID", "vibekanban"),
                 ("GT_ROLE", "gastown"),
                 ("GNOMISH_TASK_ID", "gnomish"))


def launcher_of(env: dict) -> str:
    """Which tool started this agent: one of :data:`LAUNCHERS`, or ""."""
    said = str(env.get("AXOR_LAUNCHER") or "").strip().lower()
    if said in LAUNCHERS:
        return said
    return next((name for var, name in _LAUNCHER_ENV if env.get(var)), "") or _claude_squad(env)


def _claude_squad(env: dict) -> str:
    """Claude Squad sets nothing of its own: its agents run in tmux (``TMUX``)
    in a worktree under ``~/.claude-squad/worktrees``, which tmux puts in ``PWD``."""
    home, cwd = str(env.get("HOME") or env.get("USERPROFILE") or ""), str(env.get("PWD") or "")
    if not (env.get("TMUX") and home and cwd):
        return ""
    root = os.path.normpath(os.path.join(home, ".claude-squad", "worktrees"))
    return "claudesquad" if os.path.normpath(cwd).startswith(root + os.sep) else ""


# AXOR_TASK_FROM of a program one owner signed and runs on their own machine:
# its task is not outside text, nor the user's words (it carries what their
# agents answered) — it names no trusted destination. Any other mark is a peer's.
OWN_PROGRAM = "own:"


@dataclass
class HookEvent:
    agent: str
    kind: str                       # pre_tool | post_tool | prompt | stop | …
    session_id: str
    cwd: str = ""
    tool: str = ""
    tool_input: dict = field(default_factory=dict)
    tool_response: Any = None
    tool_use_id: str = ""
    prompt: str = ""
    last_message: str = ""
    transcript_path: str = ""
    model: str = ""
    # set by an orchestrator that spawned this agent as a tree node
    node_id: str = ""
    parent_node: str = ""
    tree_run: str = ""
    # the commit the run started from (plan W1): a file read that changed
    # since, with no write recorded here, came from a writer nobody saw
    run_base: str = ""
    role: str = ""
    access: str = ""            # "read" = a read-only node of a tree
    # paths this node may not write (AXOR_PROTECTED_PATHS, plan E2): the eval
    # its work is judged by, and the repository's own machinery
    protected: tuple[str, ...] = ()
    protected_root: str = ""    # the repository top they are read from
    # the run's own token (AXOR_NODE_TOKEN, plan G6): what makes an event
    # claiming a node that node's. Checked by the sidecar, never recorded.
    node_token: str = field(default="", repr=False)
    hook: str = ""              # the agent's own event name (PostToolUseFailure, …)
    # Claude Code: the event fired inside a subagent (its Agent tool) — which
    # one, and its type ("Explore", "general-purpose", a custom agent's name)
    subagent_id: str = ""
    subagent_type: str = ""
    # the plane's job this agent runs for (AXOR_JOB, set by `axor-wrap worker`):
    # on a team runner its asks go to the runner's on-call, not a developer
    job: str = ""
    # the backend Claude Code really talks to, when it is another provider's
    # (axor_wrap.remote.providers): "DeepSeek · deepseek-flash[1m]"
    backend: str = ""
    # the provider its ANTHROPIC_BASE_URL is (Qwen Code: its OPENAI_BASE_URL;
    # a preset's id, "anthropic", "custom") and that provider's region (cn / global / local, "" unknown):
    # the team's policy may refuse it, and its prices are the plane's catalog's
    provider: str = ""
    region: str = ""
    # a team runner's job (AXOR_RUNNER, set by the worker): a repository's
    # own .axor/rules.json allows nothing there (axor_wrap.agents.rules)
    runner: bool = False
    # the job's own key to the plane (AXOR_INGEST_KEY, when the worker issued
    # it — named in AXOR_ISSUED): the sidecar reports the job's sessions with
    # it, not with the machine's. Never printed (repr) and never shipped.
    job_key: str = field(default="", repr=False)
    # the run's task came from outside (AXOR_TASK_FROM, a peer swarm's): it
    # can only make the prompt less trusted, never more
    task_from: str = ""
    # an agent of a swarm (AXOR_NO_SPAWN): it starts no agents of its own
    no_spawn: bool = False
    # where it says how long the one who gave the task stands behind it
    # (AXOR_LEASE): past that nothing goes out of here for it
    lease: str = ""
    # the tool that started this agent (launcher_of): Sessions says "via Orca"
    launcher: str = ""
    # the agent CLI's process id (callers.agent_cli_pid), set by the hook at a
    # session's start and each prompt: what the work API finds the agent by
    pid: int = 0

    def to_wire(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_wire(cls, data: dict) -> HookEvent:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def parse_event(agent: str, raw: str | dict, env: dict | None = None) -> HookEvent:
    """One hook invocation's stdin as a :class:`HookEvent`. ``env`` is the
    hook's environment: an orchestrator running this agent as a tree node says
    so there (AXOR_NODE_ID, AXOR_PARENT_NODE, AXOR_TREE_RUN, AXOR_ROLE,
    AXOR_ACCESS)."""
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r} (one of {', '.join(AGENTS)})")
    data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    env = env or {}
    tool_input = data.get("tool_input")
    return HookEvent(
        agent=agent,
        kind=_KINDS.get(str(data.get("hook_event_name", "")), "other"),
        session_id=str(data.get("session_id") or "unknown"),
        cwd=str(data.get("cwd") or ""),
        tool=str(data.get("tool_name") or ""),
        tool_input=tool_input if isinstance(tool_input, dict) else
        ({"input": tool_input} if tool_input is not None else {}),
        tool_response=data.get("tool_response") if "tool_response" in data else (
            {"error": str(data.get("error") or "failed"), "is_error": True,
             "interrupted": bool(data.get("is_interrupt"))}
            if data.get("hook_event_name") == "PostToolUseFailure" else None),
        tool_use_id=str(data.get("tool_use_id") or ""),
        prompt=str(data.get("prompt") or ""),
        last_message=str(data.get("last_assistant_message") or ""),
        transcript_path=str(data.get("transcript_path") or ""),
        model=str(data.get("model") or ""),
        node_id=env.get("AXOR_NODE_ID", ""),
        parent_node=env.get("AXOR_PARENT_NODE", ""),
        tree_run=env.get("AXOR_TREE_RUN", ""),
        run_base=env.get("AXOR_RUN_BASE", ""),
        role=env.get("AXOR_ROLE", ""),
        access=env.get("AXOR_ACCESS", ""),
        protected=tuple(p for p in env.get("AXOR_PROTECTED_PATHS", "").split("\n") if p),
        protected_root=env.get("AXOR_PROTECTED_ROOT", ""),
        node_token=env.get("AXOR_NODE_TOKEN", ""),
        hook=str(data.get("hook_event_name") or ""),
        subagent_id=str(data.get("agent_id") or ""),
        subagent_type=str(data.get("agent_type") or "") if data.get("agent_id") else "",
        job=env.get("AXOR_JOB", ""),
        backend=backend(env, str(data.get("model") or "")) if agent == "claude-code" else
        openai_backend(env, str(data.get("model") or "")) if agent == "qwen-code" else "",
        **dict(zip(("provider", "region"), _provider(env, agent) or ("", ""), strict=True)),
        runner=env.get("AXOR_RUNNER", "") not in ("", "0"),
        job_key=_job_key(env),
        task_from=env.get("AXOR_TASK_FROM", "")[:128],
        no_spawn=env.get("AXOR_NO_SPAWN", "") not in ("", "0"),
        lease=env.get("AXOR_LEASE", ""),
        launcher=launcher_of(env),
    )


def backend(env: dict, model: str = "") -> str:
    """"<provider> · <model>" for a Claude Code pointed at another provider
    by ``ANTHROPIC_BASE_URL`` (a preset's name, else the URL's host); "" for
    Anthropic's own."""
    from urllib.parse import urlsplit

    from axor_wrap.remote.providers import name_of

    base = str(env.get("ANTHROPIC_BASE_URL") or "").strip()
    if not base:
        return ""
    name = name_of(base) or (urlsplit(base).hostname or "")
    if not name or name == "api.anthropic.com":
        return ""
    model = model or str(env.get("ANTHROPIC_MODEL") or "")
    return f"{name} · {model}"[:100] if model else name[:100]


def openai_backend(env: dict, model: str = "") -> str:
    """"<provider> · <model>" for a Qwen Code pointed at a provider's
    OpenAI-compatible endpoint by ``OPENAI_BASE_URL`` (a preset's name, else
    the URL's host); "" when it names none (Qwen's own sign-in)."""
    from urllib.parse import urlsplit

    from axor_wrap.remote.providers import name_of

    base = str(env.get("OPENAI_BASE_URL") or "").strip()
    if not base:
        return ""
    name = name_of(base) or (urlsplit(base).hostname or "")
    model = model or str(env.get("OPENAI_MODEL") or "")
    return f"{name} · {model}"[:100] if model else name[:100]


def _provider(env: dict, agent: str) -> tuple[str, str] | None:
    from axor_wrap.remote.providers import of_env

    return of_env(env, agent)


def _job_key(env: dict) -> str:
    """The key the worker issued to this job, if it did: AXOR_INGEST_KEY in
    a job's environment that names it among what was issued (AXOR_ISSUED).
    The machine's own key, where an older plane issued none, is not one."""
    issued = {n.strip() for n in env.get("AXOR_ISSUED", "").split(",") if n.strip()}
    if not env.get("AXOR_JOB") or "AXOR_INGEST_KEY" not in issued:
        return ""
    return env.get("AXOR_INGEST_KEY", "")


def render_decision(event: HookEvent, decision: dict) -> tuple[str, int]:
    """(stdout, exit code) answering the agent. Only a PreToolUse can be
    denied; every other event is answered with silence and exit 0 — the hook
    observes, it never breaks the agent."""
    if event.kind == "stop" and decision.get("continue_with") and event.agent in CLAUDE_LIKE:
        # something reached the session while it worked (a peer agent's
        # answer): Claude Code (Qwen Code alike) goes on with it instead of stopping
        out_stop: dict = {"decision": "block", "reason": decision["continue_with"]}
        if decision.get("user_message"):
            out_stop["systemMessage"] = decision["user_message"]
        return json.dumps(out_stop), 0
    if event.kind != "pre_tool" or decision.get("allow", True):
        note = decision.get("note")
        tell = decision.get("user_message")
        if tell and event.agent in CLAUDE_LIKE:
            # said to the PERSON, not the model: Claude Code shows a hook's
            # systemMessage in its own UI (a warning line), and nothing else
            # here changes — the agent goes on, governed locally
            out: dict = {"systemMessage": tell}
            if note and event.kind in ("post_tool", "prompt", "session_start"):
                name = event.hook or {"post_tool": "PostToolUse", "prompt": "UserPromptSubmit",
                                      "session_start": "SessionStart"}[event.kind]
                out["hookSpecificOutput"] = {"hookEventName": name, "additionalContext": note}
            return json.dumps(out), 0
        if event.kind == "pre_tool" and note:
            # a call let through in observe mode still tells the agent why the
            # kernel would have refused it
            return json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "additionalContext": note}}), 0
        if event.kind in ("post_tool", "prompt", "session_start") and note:
            # a note from a pair session, given beside the tool result or the
            # prompt (both Claude Code and Codex take additionalContext there)
            name = event.hook or {"post_tool": "PostToolUse", "prompt": "UserPromptSubmit",
                                  "session_start": "SessionStart"}[event.kind]
            return json.dumps({"hookSpecificOutput": {
                "hookEventName": name, "additionalContext": note}}), 0
        return "", 0
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": decision.get("reason") or "denied by axor",
    }}
    if decision.get("halt") and event.agent in CLAUDE_LIKE:
        # stopped from the Control Plane: Claude Code (Qwen Code alike) ends the turn here
        out["continue"] = False
        out["stopReason"] = decision.get("reason") or "stopped by axor"
    return json.dumps(out), 0
