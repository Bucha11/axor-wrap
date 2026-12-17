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

The conformance suite (tests/test_runtime_contract.py) is one scripted
session per adapter, in the runtime's own wire format: every adapter must
yield the same governed trace from it. An adapter is admitted for the suite version it last passed
(:data:`ADAPTERS`); a node whose runtime has no adapter at the current
version is refused when its tree is read.
"""
from __future__ import annotations

from dataclasses import dataclass

SUITE_VERSION = "1"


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
