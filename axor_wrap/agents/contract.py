"""The runtime adapter contract (plan R1).

Governance reaches a CLI agent only through its hooks. A runtime may run as a
tree node only through an adapter that meets the hook contract
(axor-control-plane docs/runtime-adapter-contract-v0.1.md):

* pre and post tool events, carrying the tool, its arguments and its result;
* a session's prompt and its stop (session start and end where it has them);
* delegation — a native subagent — reported, or the runtime has none;
* a pre-tool answer that denies, and one that annotates;
* the node's identity from the channel (its run's token, plan G6), never from
  what the model says.

The conformance suite is one scripted session per adapter, in the runtime's
own wire format: every adapter must yield the same governed trace from it.
An adapter is admitted for the suite version it last passed
(:data:`ADAPTERS`); a node whose runtime has no adapter at the current
version is refused when its tree is read.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from axor_wrap.agents import taxonomy
from axor_wrap.agents.events import parse_event, render_decision

SUITE_VERSION = "1"

# the kinds every adapter must report
REQUIRED_KINDS = ("prompt", "pre_tool", "post_tool", "stop")


@dataclass(frozen=True)
class Adapter:
    agent: str
    suite: str            # the suite version this adapter passed
    # how it reports a native subagent: "events" (SubagentStart / Stop), or
    # "tool" (a pre_tool call the taxonomy reads as `delegate`)
    delegation: str
    # the pre_tool answers it is known to read: a deny always; an annotation
    # (additionalContext on PreToolUse) where the runtime is known to show it
    pre_tool_annotate: bool
    # what is not yet checked on a live CLI: it runs, and says so
    unverified: tuple[str, ...] = ()


ADAPTERS: dict[str, Adapter] = {
    "claude-code": Adapter("claude-code", SUITE_VERSION, delegation="events",
                           pre_tool_annotate=True),
    "codex": Adapter("codex", SUITE_VERSION, delegation="tool", pre_tool_annotate=False,
                     unverified=("its hooks receive the run's environment (AXOR_NODE_TOKEN)",
                                 "its hooks fire for apply_patch")),
    "qwen-code": Adapter("qwen-code", SUITE_VERSION, delegation="events",
                         pre_tool_annotate=True),
}

# what a node may run under each agent's name; TRUST_COMMANDS (the operator's
# own environment, never a tree file) lets a stand-in that fires the agent's
# hooks itself run — the test agents
_BINARIES = {"claude-code": "claude", "codex": "codex", "qwen-code": "qwen"}
TRUST_COMMANDS = "AXOR_TRUST_NODE_COMMANDS"


def command_refusal(agent: str, command: list[str]) -> str | None:
    """Why a node may not start ``agent`` with ``command``, or None."""
    import os

    if os.environ.get(TRUST_COMMANDS) == "1":
        return None
    first = os.path.basename(str(command[0])) if command else ""
    stem = first.rsplit(".", 1)[0] if first.lower().endswith((".exe", ".cmd", ".bat")) \
        else first
    if stem == _BINARIES.get(agent):
        return None
    return (f"its command runs {first or 'nothing'!r}, not {agent}'s CLI "
            f"({_BINARIES.get(agent, '?')}): another program would run with no hooks")


def refusal(agent: str) -> str | None:
    """Why a node may not run on ``agent``, or None."""
    adapter = ADAPTERS.get(agent)
    if adapter is None:
        return (f"{agent!r} has no runtime adapter: its hooks would not govern it "
                f"(adapters: {', '.join(ADAPTERS)})")
    if adapter.suite != SUITE_VERSION:
        return (f"{agent!r}'s adapter passed conformance suite {adapter.suite}, not the "
                f"current {SUITE_VERSION}")
    return None


# ── the scripted session ─────────────────────────────────────────────────────

SESSION = "0b7f3c1e-5a2d-4c8e-9f10-2b3c4d5e6f70"
NODE_ENV = {"AXOR_NODE_ID": "node_conformance", "AXOR_NODE_TOKEN": "f" * 64}


def _payload(event: str, **more: object) -> dict:
    return {"session_id": SESSION, "cwd": "/repo", "hook_event_name": event, **more}


_PATCH = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-x = 1\n+x = 2\n*** End Patch"

# one session — a prompt, a test run, a write, its result, a stop — in each
# runtime's own words: its tool names and argument shapes
SCRIPTS: dict[str, list[dict]] = {
    "claude-code": [
        _payload("UserPromptSubmit", prompt="fix the bug"),
        _payload("PreToolUse", tool_name="Bash", tool_input={"command": "pytest -q"},
                 tool_use_id="c1"),
        _payload("PostToolUse", tool_name="Bash", tool_input={"command": "pytest -q"},
                 tool_response={"stdout": "1 failed", "exit_code": 1}, tool_use_id="c1"),
        _payload("PreToolUse", tool_name="Write",
                 tool_input={"file_path": "src/a.py", "content": "x = 2\n"}, tool_use_id="c2"),
        _payload("PostToolUse", tool_name="Write", tool_input={"file_path": "src/a.py"},
                 tool_response="ok", tool_use_id="c2"),
        _payload("Stop", last_assistant_message="fixed"),
    ],
    "codex": [
        _payload("UserPromptSubmit", prompt="fix the bug"),
        _payload("PreToolUse", tool_name="Bash", tool_input={"command": "pytest -q"},
                 tool_use_id="c1"),
        _payload("PostToolUse", tool_name="Bash", tool_input={"command": "pytest -q"},
                 tool_response={"output": "1 failed", "exit_code": 1}, tool_use_id="c1"),
        _payload("PreToolUse", tool_name="apply_patch", tool_input={"input": _PATCH},
                 tool_use_id="c2"),
        _payload("PostToolUse", tool_name="apply_patch", tool_input={"input": _PATCH},
                 tool_response="ok", tool_use_id="c2"),
        _payload("Stop", last_assistant_message="fixed"),
    ],
    "qwen-code": [
        _payload("UserPromptSubmit", prompt="fix the bug"),
        _payload("PreToolUse", tool_name="run_shell_command",
                 tool_input={"command": "pytest -q"}, tool_use_id="c1"),
        _payload("PostToolUse", tool_name="run_shell_command",
                 tool_input={"command": "pytest -q"},
                 tool_response={"output": "1 failed", "exit_code": 1}, tool_use_id="c1"),
        _payload("PreToolUse", tool_name="write_file",
                 tool_input={"file_path": "src/a.py", "content": "x = 2\n"}, tool_use_id="c2"),
        _payload("PostToolUse", tool_name="write_file", tool_input={"file_path": "src/a.py"},
                 tool_response="ok", tool_use_id="c2"),
        _payload("Stop", last_assistant_message="fixed"),
    ],
}

# a native subagent, as each runtime reports one (Adapter.delegation)
DELEGATION: dict[str, list[dict]] = {
    "claude-code": [
        _payload("SubagentStart", agent_id="sub1", agent_type="Explore"),
        _payload("SubagentStop", agent_id="sub1", agent_type="Explore"),
    ],
    "codex": [
        _payload("PreToolUse", tool_name="spawn_agent", tool_input={"message": "look"},
                 tool_use_id="c3"),
    ],
    "qwen-code": [
        _payload("SubagentStart", agent_id="sub1", agent_type="general-purpose"),
        _payload("SubagentStop", agent_id="sub1", agent_type="general-purpose"),
    ],
}

# the pre_tool answers each runtime is documented to read: the keys under
# hookSpecificOutput it takes (a change to the answer that drops one fails)
KNOWN_DENY = {"permissionDecision": "deny", "permissionDecisionReason": "refused"}
KNOWN_ANNOTATE = {"additionalContext": "why"}

# what every adapter must make of it: (kind, governed tool, what it acts on)
EXPECTED: list[tuple[str, str, str]] = [
    ("prompt", "", ""),
    ("pre_tool", "bash", "pytest -q"),
    ("post_tool", "bash", "pytest -q"),
    ("pre_tool", "write", "src/a.py"),
    ("post_tool", "write", "src/a.py"),
    ("stop", "", ""),
]


def governed_trace(agent: str, script: list[dict]) -> list[tuple[str, str, str]]:
    """The session as the governor sees it."""
    out = []
    for raw in script:
        event = parse_event(agent, raw, NODE_ENV)
        tool, args = ("", {})
        if event.kind in ("pre_tool", "post_tool"):
            tool, args = taxonomy.canonical(agent, event.tool, event.tool_input)
        out.append((event.kind, tool, str(args.get("command") or args.get("path") or "")))
    return out


def run_suite(agent: str) -> list[str]:
    """What ``agent``'s adapter fails of the contract; [] when it passes."""
    script, adapter = SCRIPTS.get(agent), ADAPTERS.get(agent)
    if script is None or adapter is None:
        return [f"no adapter or scripted session for {agent!r}"]
    failures = []
    trace = governed_trace(agent, script)
    if trace != EXPECTED:
        failures.append(f"governed trace {trace} is not {EXPECTED}")
    kinds = {k for k, _, _ in trace}
    failures += [f"no {k} event" for k in REQUIRED_KINDS if k not in kinds]
    # delegation, as the adapter says the runtime reports it
    sub = governed_trace(agent, DELEGATION.get(agent, []))
    if adapter.delegation == "events" and [k for k, _, _ in sub] != [
            "subagent_start", "subagent_stop"]:
        failures.append(f"a subagent is not reported as events: {sub}")
    if adapter.delegation == "tool" and not any(
            k == "pre_tool" and tool == "delegate" for k, tool, _ in sub):
        failures.append(f"a subagent is not a delegate call: {sub}")
    for raw in [*script, *DELEGATION.get(agent, [])]:
        event = parse_event(agent, raw, NODE_ENV)
        # identity from the channel: the node and its token, as the run set them
        if not event.node_id or (event.node_id, event.node_token) != (
                NODE_ENV.get("AXOR_NODE_ID"), NODE_ENV.get("AXOR_NODE_TOKEN")):
            failures.append(f"{raw['hook_event_name']}: the node's identity did not arrive")
        if event.kind == "post_tool" and event.tool_response is None:
            failures.append(f"{event.tool}: its result did not arrive")
        if event.kind != "pre_tool":
            continue
        said, code = render_decision(event, {"allow": False, "reason": "refused"})
        out = json.loads(said or "{}").get("hookSpecificOutput", {})
        if code != 0 or any(out.get(k) != v for k, v in KNOWN_DENY.items()):
            failures.append(f"{event.tool}: no deny in the form the runtime reads")
        if adapter.pre_tool_annotate:
            said, _ = render_decision(event, {"allow": True, "note": "why"})
            out = json.loads(said or "{}").get("hookSpecificOutput", {})
            if any(out.get(k) != v for k, v in KNOWN_ANNOTATE.items()):
                failures.append(f"{event.tool}: no annotation in the form the runtime reads")
    return failures
