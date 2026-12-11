"""An agent ends with the host that started it (axor_wrap.swarm.leash)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

HOST = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    from axor_wrap.swarm.launcher import ProcessLauncher
    # the agent starts a child of its own, then both write their pids and sleep
    agent = ("import os, subprocess, sys, time; "
             "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); "
             "open('pids', 'w').write(f'{os.getpid()} {c.pid}'); time.sleep(600)")
    lau = ProcessLauncher([sys.executable, "-c", agent], Path(sys.argv[1]))
    lau.start("answers/0#1", {"lane": "answers"}, "v1")
    if len(sys.argv) > 2:
        # paused (an operator's pause, the budget's hold) before its host dies
        while not (Path(sys.argv[1]) / "answers_0-1" / "pids").exists():
            time.sleep(0.05)
        time.sleep(0.2)
        lau.pause("answers/0#1")
    print("started", flush=True)
    time.sleep(600)
""")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie no one reaped yet is gone for our purposes
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state != "Z"


def _wait(cond, timeout: float = 15.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("paused", [False, True])
def test_a_killed_host_takes_its_agents_and_their_children_with_it(
        tmp_path: Path, paused: bool) -> None:
    host = subprocess.Popen([sys.executable, "-c", HOST, str(tmp_path),
                             *(["paused"] if paused else [])],
                            stdout=subprocess.PIPE, text=True)
    try:
        assert host.stdout is not None and host.stdout.readline().strip() == "started"
        pids = tmp_path / "answers_0-1" / "pids"
        assert _wait(pids.exists) and _wait(lambda: len(pids.read_text().split()) == 2)
        agent, child = map(int, pids.read_text().split())
        assert _alive(agent) and _alive(child)
        host.send_signal(signal.SIGKILL)         # no cleanup of its own
        host.wait(5)
        assert _wait(lambda: not _alive(agent) and not _alive(child)), \
            "an agent outlived its host"
    finally:
        host.kill()


def test_stop_still_ends_a_leashed_agent_that_ignores_sigterm(tmp_path: Path) -> None:
    from axor_wrap.swarm.launcher import ProcessLauncher

    stubborn = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open('up', 'w').write('1'); time.sleep(600)")
    lau = ProcessLauncher([sys.executable, "-c", stubborn], tmp_path)
    lau.start("answers/0#1", {"lane": "answers"}, "v1")
    assert _wait((lau.workdir("answers/0#1") / "up").exists)
    lau.stop("answers/0#1")
    assert not lau.alive("answers/0#1")
