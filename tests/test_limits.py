"""What many agents share: places for checks, memory, and a connection that
breaks off without ending the work."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time

import pytest

from axor_wrap.agents import limits, runners

linux = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


@linux
def test_a_process_that_runs_away_is_stopped_and_others_are_not(monkeypatch):
    monkeypatch.setattr(limits, "LOOK_S", 0.2)
    over = limits.guard(most_mb=150)
    try:
        small = subprocess.Popen(["sleep", "30"])
        big = subprocess.Popen(["sh", "-c", f"{sys.executable} -c 'import time; x = bytearray(300_000_000); time.sleep(30)'; exit 7"])
        assert big.wait(timeout=20) in (7, -9) and small.poll() is None
    finally:
        over.set()
        small.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="no flock")
def test_only_so_many_checks_run_at_once(monkeypatch, tmp_path):
    monkeypatch.setattr(limits.tempfile, "gettempdir", lambda: str(tmp_path))
    now, most, lock = [0], [0], threading.Lock()

    def one():
        with limits.check_slot():
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.2)
            with lock:
                now[0] -= 1

    threads = [threading.Thread(target=one) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert most[0] == limits.CHECKS


def test_agents_as_many_as_memory_and_cores_allow(monkeypatch):
    monkeypatch.setattr(limits.os, "cpu_count", lambda: 12)
    for free, fit in ((2800, 7), (1100, 2), (64000, 12)):
        monkeypatch.setattr(limits, "_meminfo", lambda free=free: {"MemAvailable": free})
        assert limits.agents_fit() == fit
    monkeypatch.setattr(limits, "_meminfo", dict)
    assert limits.agents_fit() == 5


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script stands for the CLI")
@pytest.mark.parametrize("breaks, end", [(1, "all done"), (9, runners.EXITED)])
def test_a_broken_connection_goes_on_with_the_same_session(tmp_path, monkeypatch, breaks, end):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
seen = Path({str(tmp_path / 'seen')!r})
with seen.open("a") as f: f.write(json.dumps(sys.argv[1:]) + "\\n")
broke = len(seen.read_text().splitlines()) <= {breaks}
print(json.dumps({{"session_id": "s-1", "is_error": broke, "usage": {{}},
                  "result": "API Error: Can't reach the API server (EAI_AGAIN)" if broke else "all done"}}))
sys.exit(1 if broke else 0)
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    monkeypatch.setattr(runners, "AGAIN_S", (0.0, 0.0))
    import json
    import os

    agent = runners.CliAgent("claude-code", workspace=str(tmp_path), tree_run="", role="work")
    text, _, why, _ = asyncio.run(agent._run("do it", dict(os.environ)))
    calls = [json.loads(x) for x in (tmp_path / "seen").read_text().splitlines()]
    assert calls[0][1] == "do it" and "--resume" not in calls[0]
    assert all(c[1] == runners.GO_ON and c[c.index("--resume") + 1] == "s-1" for c in calls[1:])
    assert (text.startswith(end) and why is None and len(calls) == 2) if breaks == 1 else (why == "network" and len(calls) == 3)


def test_codex_goes_on_with_its_thread_each_time():
    argv = ["codex", "exec", "--json", "do it"]
    once = runners._go_on("codex", argv, "do it", "t1")
    assert once == ["codex", "exec", "--json", "resume", "t1", runners.GO_ON]
    assert runners._go_on("codex", once, runners.GO_ON, "t1") == once


@pytest.mark.skipif(sys.platform == "win32", reason="no flock")
def test_an_error_of_the_check_is_the_check_s():
    with pytest.raises(FileNotFoundError), limits.check_slot():
        raise FileNotFoundError("no such program")
