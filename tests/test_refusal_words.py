from __future__ import annotations

import dataclasses

from axor_wrap.agents import parse_event
from axor_wrap.agents.rules import NO_WORKAROUND
from axor_wrap.agents.sidecar import Sidecar


def pre(tool, args, protected):
    ev = parse_event("claude-code", {"session_id": "s", "cwd": "/repo", "hook_event_name": "PreToolUse",
                                     "tool_name": tool, "tool_input": args, "tool_use_id": "t"})
    return dataclasses.replace(ev, protected=protected, protected_root="/repo")


def test_run_any_refusal_gives_the_way_and_does_not_forbid_it() -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    out = car.handle(pre("Bash", {"command": "python3 -c 'open(1).write(2)'"}, ("tests/",)))
    r = out["reason"]
    assert out["allow"] is False
    assert "write the code to a file and run it" in r
    assert "reach it another" not in r
    assert "run it yourself" in r


def test_other_protected_refusal_keeps_its_text() -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    out = car.handle(pre("Write", {"file_path": "/repo/tests/a.py", "content": "x"}, ("tests/",)))
    assert out["allow"] is False and NO_WORKAROUND in out["reason"]
