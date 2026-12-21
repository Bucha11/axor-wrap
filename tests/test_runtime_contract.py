"""The runtime adapter contract (plan R1): one scripted session per runtime,
the same governed trace through every adapter, and a runtime without a
passing adapter refused when a tree is read."""
from __future__ import annotations

import json

import pytest

from axor_wrap.agents import contract, taxonomy
from axor_wrap.agents.events import AGENTS, parse_event, render_decision
from axor_wrap.agents.tree import TreeSpecError, parse_tree

# the kinds every adapter must report
REQUIRED_KINDS = ("prompt", "pre_tool", "post_tool", "stop")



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


def run_suite(agent: str, env: dict = NODE_ENV) -> list[str]:
    """What ``agent``'s adapter fails of the contract; [] when it passes."""
    script, adapter = SCRIPTS.get(agent), contract.ADAPTERS.get(agent)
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
        event = parse_event(agent, raw, env)
        # identity from the channel: the node and its token, as the run set them
        if not event.node_id or (event.node_id, event.node_token) != (
                env.get("AXOR_NODE_ID"), env.get("AXOR_NODE_TOKEN")):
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


@pytest.mark.parametrize("agent", sorted(contract.ADAPTERS))
def test_every_adapter_passes_the_current_suite(agent) -> None:
    assert run_suite(agent) == []
    assert contract.ADAPTERS[agent].suite == contract.SUITE_VERSION


def test_the_scripted_session_yields_the_same_trace_through_every_adapter() -> None:
    traces = {a: governed_trace(a, SCRIPTS[a]) for a in contract.ADAPTERS}
    assert len({tuple(t) for t in traces.values()}) == 1
    assert set(contract.ADAPTERS) == set(AGENTS)        # every runtime has its adapter


def test_the_suite_catches_an_adapter_that_breaks_the_contract(monkeypatch) -> None:
    # a runtime whose write tool the taxonomy does not know: ungoverned writes
    script = [dict(p) for p in SCRIPTS["claude-code"]]
    script[3] = {**script[3], "tool_name": "SaveFile"}
    monkeypatch.setitem(SCRIPTS, "claude-code", script)
    assert any("governed trace" in f for f in run_suite("claude-code"))
    # identity that does not arrive
    assert any("identity" in f for f in run_suite("qwen-code", env={}))


def test_a_harness_without_a_passing_suite_is_refused_at_spawn(monkeypatch) -> None:
    with pytest.raises(TreeSpecError, match="agent must be one of"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "pi", "command": ["pi", "{prompt}"]}}})
    stale = contract.Adapter("codex", "0", delegation="tool", pre_tool_annotate=False)
    monkeypatch.setitem(contract.ADAPTERS, "codex", stale)
    with pytest.raises(TreeSpecError, match="conformance suite 0"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "codex"}}})
    with pytest.raises(TreeSpecError, match="conformance suite 0"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code", "fallback": "codex"}}})
    monkeypatch.delitem(contract.ADAPTERS, "qwen-code")
    with pytest.raises(TreeSpecError, match="no runtime adapter"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "qwen-code"}}})
    assert parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code"}}})


def test_a_command_that_runs_another_program_is_refused(monkeypatch) -> None:
    monkeypatch.delenv("AXOR_TRUST_NODE_COMMANDS")
    with pytest.raises(TreeSpecError, match="no hooks"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code",
                                                 "command": ["pi", "{prompt}"]}}})
    with pytest.raises(TreeSpecError, match="no hooks"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code",
                                                 "command": ["sh", "-c", "pi"]}}})
    assert parse_tree({"task": "t", "nodes": {"a": {
        "agent": "claude-code", "command": ["/usr/local/bin/claude", "-p", "{prompt}"]}}})


def test_the_suite_checks_results_and_delegation(monkeypatch) -> None:
    no_result = [{k: v for k, v in p.items() if k != "tool_response"} for p in SCRIPTS["codex"]]
    monkeypatch.setitem(SCRIPTS, "codex", no_result)
    assert any("result did not arrive" in f for f in run_suite("codex"))
    monkeypatch.setitem(DELEGATION, "qwen-code", [])
    assert any("subagent" in f for f in run_suite("qwen-code"))
    monkeypatch.setitem(DELEGATION, "claude-code", DELEGATION["codex"])
    assert any("subagent" in f for f in run_suite("claude-code"))


def test_codex_is_admitted_with_what_is_unverified_said() -> None:
    codex = contract.ADAPTERS["codex"]
    assert not codex.pre_tool_annotate and codex.unverified
