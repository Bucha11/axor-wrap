"""A swarm's host that was killed leaves its agents running. The next one ends
them, on Linux and where there is no /proc (macOS), and nobody else's."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from axor_wrap.agents import proc_groups, swarm_run
from tests import test_swarm_run
from tests.test_swarm_run import _spawn

pytestmark = pytest.mark.skipif(os.name == "nt", reason="unix process groups")
world = test_swarm_run.world


@pytest.fixture(params=["proc", "ps"])
def system(request, monkeypatch, tmp_path):
    """Linux as it is, and as macOS is: no /proc, only ``ps``."""
    if request.param == "ps":
        monkeypatch.setattr(proc_groups, "PROC", tmp_path / "none")
    elif not proc_groups._linux():
        pytest.skip("no /proc here")
    return request.param


@pytest.fixture
def left():
    """Groups to end after the test, whatever it did."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        swarm_run._killpg(pid, signal.SIGKILL)


def _alive(pgid: int) -> bool:
    """Whether any process of the group still runs (a zombie does not)."""
    out = subprocess.run(["ps", "-ax", "-o", "pgid=,stat="], capture_output=True, text=True, check=True).stdout
    return any(w[0] == str(pgid) and not w[1].startswith("Z") for w in map(str.split, out.splitlines()) if len(w) > 1)


def _gone(pgid: int) -> bool:
    until = time.monotonic() + 10
    while _alive(pgid) and time.monotonic() < until:
        time.sleep(0.05)
    return not _alive(pgid)


def _group(command: str, left, swarm: str = "bot") -> swarm_run._Group:
    got = swarm_run.shell_agent(command, Path.cwd())({"AXOR_SWARM": swarm, "AXOR_SLOT": "answers/default/0"})
    left.append(got.pid)
    return got


def _next(path: Path) -> swarm_run.SwarmHost:
    return swarm_run.SwarmHost(None, "bot", "h1", "laptops", 1, None, None, cursor_path=path)


def test_the_agents_of_a_killed_host_are_ended_by_the_next(world, tmp_path, system, left):
    _owner, signer, host, plane, _started, _clock = world
    host.start = swarm_run.shell_agent("sleep 60 & sleep 60", tmp_path)
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()                                       # and it is killed: nothing of it runs any more
    pid = host.agents["answers/default/0"].proc.pid
    left.append(pid)
    held = json.loads(host.cursor_path.read_text())
    assert held["groups"] == [pid] and held["started"][str(pid)] and _alive(pid)
    _next(host.cursor_path)
    assert _gone(pid)


def test_an_agent_that_did_not_listen_when_told_to_end_is_not_forgotten(world, tmp_path, system, left):
    _owner, signer, host, plane, _started, _clock = world
    host.start = swarm_run.shell_agent("trap '' TERM; echo > ready; while :; do sleep 0.1; done", tmp_path)
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    pid = host.agents["answers/default/0"].proc.pid
    left.append(pid)
    while not (tmp_path / "ready").exists():
        time.sleep(0.02)
    plane["orders"] = [{"pub": 2, "kind": "fence", "fence": {"slot": "answers/default/0", "attempt": 1}}]
    host.step()                                       # told, and the host is killed before it kills
    assert not host.agents and _alive(pid)
    _next(host.cursor_path)
    assert _gone(pid)


def test_a_process_that_took_the_number_since_is_let_be(tmp_path, system, left):
    other = _group("sleep 60", left)                  # even another agent: its host is not this one's
    path = tmp_path / "left.json"
    path.write_text(json.dumps({"after": 7, "groups": [other.pid, 1, 0], "started": {str(other.pid): "another time"}}))
    assert _next(path).cursor == 7
    time.sleep(0.2)
    assert _alive(other.pid)


def test_what_an_agent_started_is_ended_though_the_agent_itself_is_gone(tmp_path, left):
    if not proc_groups._linux():
        pytest.skip("sleep is the system's own: its environment is not said")
    for swarm, ends in (("bot", True), ("other", False)):
        agent = _group("sleep 60 & exec sleep 60", left, swarm)
        at = agent.started
        time.sleep(0.2)
        os.kill(agent.pid, signal.SIGKILL)
        agent.proc.wait()
        path = tmp_path / "left.json"
        for when in ({str(agent.pid): at}, {}):       # and by a file of an older version
            path.write_text(json.dumps({"after": 7, "groups": [agent.pid], "started": when}))
            assert _alive(agent.pid)
            if when and ends:
                assert proc_groups.ours(agent.pid, at, "bot")
                continue
            _next(path)
            assert _gone(agent.pid) if ends else _alive(agent.pid)


def test_without_proc_the_environment_ps_says_tells_once_the_leader_is_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(proc_groups, "PROC", tmp_path / "none")
    asked = []

    def ps(*args):
        asked.append(args)
        return "" if "lstart=" in args else (
            "    1 /sbin/launchd\n"
            " 4242 node server.js PATH=/bin AXOR_SWARM=bot AXOR_SLOT=answers/default/0 HOME=/Users/ada\n"
            " 4243 node server.js AXOR_SWARM=other AXOR_SLOT=answers/default/0\n"
            " 4244 grep AXOR_SWARM=bot\n\n")

    monkeypatch.setattr(proc_groups, "_ps", ps)
    assert [g for g in (1, 4242, 4243, 4244, 4245) if proc_groups.ours(g, "Sat Dec 26 02:10:50 2026", "bot")] == [4242]
    assert ("-E", "-ww", "-ax", "-o", "pgid=,command=") in asked


def test_the_time_is_the_same_words_in_any_zone_and_language(monkeypatch, system):
    pid = os.getpid()
    at = proc_groups.started(pid)
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    monkeypatch.setenv("LC_ALL", "ru_RU.UTF-8")
    assert at and proc_groups.started(pid) == at and proc_groups.started(2**22 + 7) == ""
