"""Plan K1, as the code stands: a swarm's agent runs unattended under an
enforcing sidecar, and its ordinary shell work (tests, git) is allowed. bash
is CONSEQUENTIAL, within the unattended ceiling; it is refused only when the
command carries a value from an untrusted source (web, search, MCP)."""
from __future__ import annotations

from axor_wrap.agents import parse_event
from axor_wrap.agents.sidecar import Sidecar


def _call(tool: str, args: dict, n: int) -> object:
    return parse_event("claude-code", {
        "session_id": "s1", "cwd": "/repo", "hook_event_name": "PreToolUse",
        "tool_name": tool, "tool_input": args, "tool_use_id": f"t{n}"})


def test_k1_an_unattended_agent_runs_its_tests_and_git_under_enforcement() -> None:
    car = Sidecar("/repo", enforce=True)
    for n, command in enumerate(("pytest -q", "uv run pytest tests/", "git add -A",
                                 "git commit -m 'fix the flaky test'", "rm -rf build")):
        assert car.handle(_call("Bash", {"command": command}, n))["allow"] is True, command
    assert car.handle(_call("Read", {"file_path": "/repo/README.md"}, 9))["allow"] is True
    assert car.handle(_call("Bash", {"command": "pytest -q"}, 10))["allow"] is True
