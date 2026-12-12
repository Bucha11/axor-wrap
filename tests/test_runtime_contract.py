"""The runtime adapter contract (plan R1): one scripted session per runtime,
the same governed trace through every adapter, and a runtime without a
passing adapter refused when a tree is read."""
from __future__ import annotations

import pytest

from axor_wrap.agents import contract
from axor_wrap.agents.events import AGENTS
from axor_wrap.agents.tree import TreeSpecError, parse_tree


@pytest.mark.parametrize("agent", sorted(contract.ADAPTERS))
def test_every_adapter_passes_the_current_suite(agent) -> None:
    assert contract.run_suite(agent) == []
    assert contract.ADAPTERS[agent].suite == contract.SUITE_VERSION


def test_the_scripted_session_yields_the_same_trace_through_every_adapter() -> None:
    traces = {a: contract.governed_trace(a, contract.SCRIPTS[a]) for a in contract.ADAPTERS}
    assert len({tuple(t) for t in traces.values()}) == 1
    assert set(contract.ADAPTERS) == set(AGENTS)        # every runtime has its adapter


def test_the_suite_catches_an_adapter_that_breaks_the_contract(monkeypatch) -> None:
    import axor_wrap.agents.contract as c

    # a runtime whose write tool the taxonomy does not know: ungoverned writes
    script = [dict(p) for p in c.SCRIPTS["claude-code"]]
    script[3] = {**script[3], "tool_name": "SaveFile"}
    monkeypatch.setitem(c.SCRIPTS, "claude-code", script)
    assert any("governed trace" in f for f in c.run_suite("claude-code"))
    # identity that does not arrive
    monkeypatch.setattr(c, "NODE_ENV", {})
    assert any("identity" in f for f in c.run_suite("qwen-code"))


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
    import axor_wrap.agents.contract as c

    no_result = [{k: v for k, v in p.items() if k != "tool_response"} for p in c.SCRIPTS["codex"]]
    monkeypatch.setitem(c.SCRIPTS, "codex", no_result)
    assert any("result did not arrive" in f for f in c.run_suite("codex"))
    monkeypatch.setitem(c.DELEGATION, "qwen-code", [])
    assert any("subagent" in f for f in c.run_suite("qwen-code"))
    monkeypatch.setitem(c.DELEGATION, "claude-code", c.DELEGATION["codex"])
    assert any("subagent" in f for f in c.run_suite("claude-code"))


def test_codex_is_admitted_with_what_is_unverified_said() -> None:
    codex = contract.ADAPTERS["codex"]
    assert not codex.pre_tool_annotate and codex.unverified
