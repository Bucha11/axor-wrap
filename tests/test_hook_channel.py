"""Plan G6 and G10: the hook channel knows which process is speaking, and a
tree node's native subagents are what its spec says they may be.

The forgeries are real: events sent over the sidecar's socket by processes
that are, or are not, the registered node's."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from axor_wrap.agents import channel, parse_event
from axor_wrap.agents.client import _request
from axor_wrap.agents.sidecar import Sidecar, serve
from tests.test_session_controls import _Recording

pytestmark = pytest.mark.skipif(not channel.supported(), reason="needs peer pids")

KEY = b"k" * 32
RUN = "tree-1"


def _wire(node: str, tool: str = "Read", tid: str = "t1") -> dict:
    ev = parse_event("claude-code", {
        "session_id": f"s-{node or 'none'}-{tid}", "cwd": "/repo",
        "hook_event_name": "PreToolUse", "tool_name": tool,
        "tool_input": {"file_path": "a.py"}, "tool_use_id": tid},
        {"AXOR_NODE_ID": node, "AXOR_TREE_RUN": RUN})
    return ev.to_wire()


@pytest.fixture
def served(tmp_path):
    """A real sidecar on a real socket, in a thread of its own."""
    path = str(tmp_path / "side.sock")
    car = Sidecar(str(tmp_path), enforce=True, plane_url="")
    threading.Thread(target=lambda: asyncio.run(serve(str(tmp_path), path, idle=30,
                                                      sidecar=car)), daemon=True).start()
    for _ in range(100):
        if os.path.exists(path):
            break
        time.sleep(0.05)
    assert _request(path, {"op": "tree_key", "tree_run": RUN, "key": KEY.hex()}, 5)["ok"]
    yield path, car


def _register(path: str, node: str, pid: int, swarm: str = "governed") -> bool:
    return bool(_request(path, {"op": "node_pid", "tree_run": RUN, "node_id": node,
                                "pid": pid, "swarm": swarm,
                                "mac": channel.sign_node(KEY, RUN, node, pid, swarm)},
                         5).get("ok"))


def _held_sender(path: str, events: list[dict]) -> subprocess.Popen:
    """A process that waits for a go, then sends ``events`` and prints answers."""
    code = (
        "import sys, json\n"
        "sys.stdin.read(1)\n"
        "from axor_wrap.agents.client import _request\n"
        f"for e in json.loads({json.dumps(json.dumps(events))}):\n"
        f"    print(json.dumps(_request({path!r}, e, 5)))\n"
    )
    return subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)


def _go(proc: subprocess.Popen) -> list[dict]:
    out, _ = proc.communicate("g", timeout=30)
    return [json.loads(line) for line in out.splitlines()]


def test_a_node_cannot_speak_as_another_node(served) -> None:
    path, car = served
    a = _held_sender(path, [_wire("node-b", tid="x1"), _wire("node-a", tid="x2"),
                            _wire("", tid="x3")])
    b = _held_sender(path, [_wire("node-b", tid="y1")])
    assert _register(path, "node-a", a.pid) and _register(path, "node-b", b.pid)
    forged, own, unnamed = _go(a)
    assert forged["allow"] is False and "node-a" in forged["reason"]
    assert own["allow"] is True and unnamed["allow"] is True
    assert _go(b)[0]["allow"] is True
    report = car.node_report("node-b")
    assert report["verified"] and report["forged"] == 1
    # the unnamed event was node-a's all the same
    assert "node-a" in car.by_node and len(car.by_node) == 2


def test_naming_a_registered_node_from_outside_it_is_refused(served) -> None:
    path, car = served
    b = _held_sender(path, [])
    assert _register(path, "node-b", b.pid)
    answer = _request(path, _wire("node-b"), 5)          # this test's own process
    assert answer["allow"] is False and "not one of" in answer["reason"]
    assert car.forged["node-b"] == 1 and "node-b" not in car.by_node
    _go(b)


def test_registration_takes_the_runs_key_and_a_node_is_one_process(served) -> None:
    path, _ = served
    pid = os.getpid()
    assert not _request(path, {"op": "node_pid", "tree_run": RUN, "node_id": "n",
                               "pid": pid, "swarm": "governed", "mac": "00"}, 5)["ok"]
    assert _register(path, "n", pid)
    assert not _register(path, "n", os.getppid())       # not moved to another process
    assert not _register(path, "m", pid, swarm="anything")


def test_a_node_cannot_lift_its_own_pause(served) -> None:
    path, car = served
    b = _held_sender(path, [])
    assert _register(path, "node-b", b.pid)
    _request(path, {"op": "hold", "node_ids": ["node-b"], "state": "paused"}, 5)
    unsigned = _request(path, {"op": "hold", "node_ids": ["node-b"], "state": "running"}, 5)
    assert unsigned["held"] == {"node-b": "paused"}
    signed = _request(path, {"op": "hold", "node_ids": ["node-b"], "state": "running",
                             "tree_run": RUN,
                             "mac": channel.sign_hold(KEY, RUN, ["node-b"], "running")}, 5)
    assert signed["held"] == {"node-b": "running"}
    _go(b)


def test_the_runner_registers_its_cli_before_it_runs(tmp_path, monkeypatch) -> None:
    from axor_wrap.agents.runners import CliAgent

    seen: list = []
    monkeypatch.setattr("axor_wrap.agents.client.register_node",
                        lambda root, run, node, pid, swarm, key: seen.append(
                            (node, pid, swarm, open(f"/proc/{pid}/cmdline", "rb").read()
                             if sys.platform.startswith("linux") else b"")) or True)
    agent = CliAgent("claude-code", workspace=str(tmp_path), tree_run=RUN, role="impl",
                     command=[sys.executable, "-c",
                              "import json, os; print(json.dumps({'result': str(os.getpid())}))"],
                     swarm="none", report=lambda n: {"known": True, "verified": True})
    agent.channel_key = KEY

    class _Env:
        node_id, task, lineage = "impl-1", "t", None

    async def run() -> list:
        return [e async for e in agent.stream(_Env())]

    events = asyncio.run(run())
    node, pid, swarm, cmdline = seen[0]
    assert (node, swarm) == ("impl-1", "none") and agent.registered == {"impl-1": True}
    if cmdline:
        assert b"sys.stdin.buffer.read(1)" in cmdline     # still held when registered
    # exec kept the pid: the CLI that ran is the process registered
    assert events[0].payload["text"].strip() == str(pid)


# ── plan G10: a node's native subagents ──────────────────────────────────────

def _registered_car(swarm: str):
    links: dict = {}

    def factory(node: str):
        links[node] = _Recording(node)
        return links[node]

    car = Sidecar("/repo", enforce=True, link_factory=factory)
    car.tree_key(RUN, KEY.hex())
    pid = os.getpid()
    assert car.register_node(RUN, "impl-1", pid, swarm,
                             channel.sign_node(KEY, RUN, "impl-1", pid, swarm))["ok"]
    return car, links


def _ev(kind: str, n: int, sub: str = "", **extra):
    data = {"session_id": "s1", "cwd": "/repo", "hook_event_name": kind,
            "tool_name": "Read", "tool_input": {"file_path": f"f{n}.py"}, "tool_use_id": f"t{n}"}
    if sub:
        data.update(agent_id=sub, agent_type="Explore")
    data.update(extra)
    ev = parse_event("claude-code", data, {"AXOR_SPAWN": "governed"})
    return ev


def _handle(car, ev):
    admitted = car.admit(ev, os.getpid())
    return admitted if isinstance(admitted, dict) else car.handle(admitted)


def test_swarm_none_refuses_a_subagent_whatever_the_env_says() -> None:
    car, _ = _registered_car("none")
    out = _handle(car, _ev("PreToolUse", 0, tool_name="Agent",
                           tool_input={"subagent_type": "Explore", "prompt": "look"}))
    assert out["allow"] is False and "swarm: none" in out["reason"]


def test_swarm_opaque_folds_the_subagent_into_its_node_and_taints_its_answer() -> None:
    car, links = _registered_car("opaque")
    _handle(car, _ev("PreToolUse", 0, tool_name="Agent",
                     tool_input={"subagent_type": "Explore", "prompt": "look"}))
    assert _handle(car, _ev("PreToolUse", 1, sub="agent-abc12345"))["allow"] is True
    _handle(car, _ev("PostToolUse", 1, sub="agent-abc12345", tool_response={"content": "x"}))
    _handle(car, _ev("SubagentStop", 2, sub="agent-abc12345", last_assistant_message="done"))
    _handle(car, _ev("PostToolUse", 0, tool_name="Agent",
                     tool_input={"subagent_type": "Explore", "prompt": "look"},
                     tool_response={"content": "the auth module is src/auth.py"}))
    assert list(links) == ["impl-1"]                     # no node of its own
    assert not any(x.get("kind") == "node_spawned" for x in links["impl-1"].shipped)
    report = car.node_report("impl-1")
    assert ["read", {"path": "f1.py"}] in [c[:2] for c in report["calls"]]  # the sub's call
    assert "child_agent" in report["sources"]


def test_swarm_governed_keeps_a_subagent_a_node_of_its_own() -> None:
    car, links = _registered_car("governed")
    _handle(car, _ev("PreToolUse", 0, tool_name="Agent",
                     tool_input={"subagent_type": "Explore", "prompt": "look"}))
    _handle(car, _ev("PreToolUse", 1, sub="agent-abc12345"))
    assert any(n.startswith("impl-1.Explore") for n in links)
