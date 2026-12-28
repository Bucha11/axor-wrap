"""Which agent session a process belongs to (outside-tools §3.1): the hook
records the agent CLI's process with the sidecar, and a caller with that
agent among its parents is found to be its session — also after it cleared
its environment; a socket's peer is read off the socket, not asked."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from axor_wrap.agents import callers
from axor_wrap.agents.events import HookEvent
from axor_wrap.agents.sidecar import Sidecar

unix = pytest.mark.skipif(os.name == "nt", reason="unix processes and sockets")

# a fake agent CLI: a process whose name is no shell's nor Python's, that runs
# its "hook" through a shell, as the CLIs do, and a long-lived tool command
_AGENT = """
import os, subprocess, sys
hook = subprocess.run(["sh", "-c", sys.argv[1] + " -c 'from axor_wrap.agents.callers import "
                       "agent_cli_pid; print(agent_cli_pid())'"], capture_output=True, text=True)
tool = subprocess.Popen(["sh", "-c", "env -i " + sys.argv[1] + " -c 'import time; time.sleep(60)'"],
                        stdout=subprocess.DEVNULL)
print(os.getpid(), hook.stdout.strip(), tool.pid, flush=True)
sys.stdin.read()
tool.kill()
"""


@pytest.fixture
def agent(tmp_path: Path) -> Iterator[tuple[int, int, int]]:
    """(the agent's pid, what its hook found, the pid of a command it runs)."""
    cli = tmp_path / "bin" / "claude"
    cli.parent.mkdir()
    cli.symlink_to(sys.executable)
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    proc = subprocess.Popen([str(cli), "-c", _AGENT, sys.executable], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env=env)
    assert proc.stdout is not None
    line = proc.stdout.readline().split()
    me, found, tool = (int(x) for x in line)
    # the tool's own Python, started with an empty environment (env -i)
    deadline = time.time() + 5
    leaf = _youngest_child(tool)
    while time.time() < deadline and not (callers.process(leaf) or (0, "", ""))[2].startswith("python"):
        time.sleep(0.05)
        leaf = _youngest_child(tool)
    try:
        yield me, found, leaf
    finally:
        import signal

        with contextlib.suppress(OSError):
            os.kill(leaf, signal.SIGKILL)
        proc.communicate("", timeout=10)


def _youngest_child(pid: int) -> int:
    """The process at the end of ``pid``'s line of children (Linux /proc)."""
    for _ in range(20):
        kids = [int(p) for p in os.listdir("/proc") if p.isdigit()
                and (info := callers.process(int(p))) is not None and info[0] == pid]
        if not kids:
            return pid
        pid = max(kids)
    return pid


def _register(car: Sidecar, pid: int, session: str = "s-1", **kw: object) -> dict:
    return car.handle(HookEvent("claude-code", "session_start", session, cwd=car.root, pid=pid,
                                **kw))


@unix
@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="the fixture reads /proc")
def test_a_command_an_agent_runs_is_found_to_be_its_session(
        tmp_path: Path, agent: tuple[int, int, int]) -> None:
    me, found, leaf = agent
    assert found == me                      # the hook skipped its shell and Python
    assert callers.agent_session_of(leaf) is None       # nothing registered yet
    car = Sidecar(str(tmp_path), plane_url="", enforce=True)
    _register(car, me, launcher="orca")
    got = callers.agent_session_of(leaf)
    assert got is not None
    assert got["session"] == "claude-code:s-1" and got["pid"] == me
    assert got["root"] == str(tmp_path) and got["launcher"] == "orca"
    # its sidecar not reachable: what cannot be asked is not clean
    assert got["outside"] is True and got["asked"] is False
    # the agent itself, too; its own parent is nobody's
    assert callers.agent_session_of(me)["session"] == "claude-code:s-1"
    assert callers.agent_session_of(os.getpid()) is None


@unix
def test_parents_walk_up_to_the_first_process(tmp_path: Path) -> None:
    chain = callers.parents(os.getpid())
    assert chain[0][0] == os.getpid() and chain[1][0] == os.getppid()
    assert len({p for p, _s, _n in chain}) == len(chain)
    assert callers.process(os.getpid())[0] == os.getppid()
    assert callers.process(0) is None and callers.parents(-1) == []


@unix
def test_a_record_names_its_process_and_its_start(tmp_path: Path) -> None:
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert callers.record(sleeper.pid, "codex", "c-1", str(tmp_path))
        rec = json.loads((callers.records_dir() / f"{sleeper.pid}.json").read_text())
        assert rec["start"] == callers.process(sleeper.pid)[1]
        assert callers.records_dir().is_relative_to(Path(os.environ["AXOR_STATE_DIR"]))
        # another session cannot take the process over
        assert not callers.record(sleeper.pid, "codex", "c-2", str(tmp_path))
        assert callers.agent_session_of(sleeper.pid)["session"] == "codex:c-1"
        # a pid the system gave to a later process names nobody
        rec["start"] = "1"
        (callers.records_dir() / f"{sleeper.pid}.json").write_text(json.dumps(rec))
        assert callers.agent_session_of(sleeper.pid) is None
    finally:
        sleeper.kill()
        sleeper.wait()
    assert not callers.record(sleeper.pid, "codex", "c-1", str(tmp_path))    # it ended


@unix
def test_the_session_s_end_forgets_its_process(tmp_path: Path) -> None:
    car = Sidecar(str(tmp_path), plane_url="", enforce=True)
    _register(car, os.getpid())
    assert callers.agent_session_of(os.getpid())["session"] == "claude-code:s-1"
    car.handle(HookEvent("claude-code", "session_end", "s-1", cwd=str(tmp_path)))
    assert callers.agent_session_of(os.getpid()) is None


def test_register_takes_a_pid(tmp_path: Path) -> None:
    car = Sidecar(str(tmp_path), plane_url="", enforce=True)
    assert car.register_pid("claude-code", "s-1", "x")["ok"] is False
    assert car.register_pid("claude-code", "", os.getpid())["ok"] is False
    assert car.register_pid("claude-code", "s-1", os.getpid())["ok"] is True


def _served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from axor_wrap.agents import sidecar as sidecar_mod

    path = str(tmp_path / "s.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", path)
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    threading.Thread(target=lambda: asyncio.run(sidecar_mod.serve(str(tmp_path), path, idle=5)),
                     daemon=True).start()
    deadline = time.time() + 5
    while not os.path.exists(path) and time.time() < deadline:
        time.sleep(0.05)
    return path


@unix
def test_whether_the_session_read_outside_text_is_asked_of_its_sidecar(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import client
    from tests.test_agents import PAGE

    path = _served(tmp_path, monkeypatch)
    said = client._request(path, {"op": "register", "agent": "claude-code", "session_id": "s-1",
                                  "pid": os.getpid(), "cwd": str(tmp_path)}, 10)
    assert said == {"ok": True}
    # registered, but no event yet: the sidecar does not know the session
    assert callers.agent_session_of(os.getpid())["outside"] is True
    start = HookEvent("claude-code", "session_start", "s-1", cwd=str(tmp_path))
    client._request(path, start.to_wire(), 10)
    got = callers.agent_session_of(os.getpid())
    assert got["asked"] is True and got["outside"] is False
    fetch = {"url": "https://docs.example/x", "prompt": "p"}
    for kind, extra in (("pre_tool", {}), ("post_tool", {"tool_response": PAGE})):
        event = HookEvent("claude-code", kind, "s-1", cwd=str(tmp_path), tool="WebFetch",
                          tool_input=fetch, tool_use_id="t1", **extra)
        client._request(path, event.to_wire(), 10)
    got = callers.agent_session_of(os.getpid())
    assert got["asked"] is True and got["outside"] is True


@unix
def test_the_peer_of_a_unix_socket_is_read_off_the_socket(tmp_path: Path) -> None:
    if sys.platform not in ("linux", "darwin"):
        pytest.skip("SO_PEERCRED / LOCAL_PEERPID")
    path = str(tmp_path / "p.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    child = subprocess.Popen([sys.executable, "-c",
                              "import socket, sys, time; s = socket.socket(socket.AF_UNIX); "
                              "s.connect(sys.argv[1]); time.sleep(5)", path])
    try:
        conn, _ = server.accept()
        assert callers.peer_pid(conn) == child.pid
        assert callers.peer_pid(conn.fileno()) == child.pid
        conn.close()
    finally:
        child.kill()
        child.wait()
        server.close()
    a, b = socket.socketpair()
    assert callers.peer_pid(a) == os.getpid()
    a.close()
    assert callers.peer_pid(a) is None
    b.close()


@pytest.mark.skipif(os.name != "nt", reason="a Windows named pipe")
def test_the_client_of_a_named_pipe_is_read_off_the_pipe() -> None:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    name = f"\\\\.\\pipe\\axor-test-{os.getpid()}"
    pipe = k32.CreateNamedPipeW(name, 3, 0, 1, 4096, 4096, 0, None)
    child = subprocess.Popen([sys.executable, "-c",
                              f"import time; f = open(r'{name}', 'r+b'); time.sleep(5)"])
    try:
        k32.ConnectNamedPipe(wintypes.HANDLE(pipe), None)
        assert callers.peer_pid(int(pipe)) == child.pid
    finally:
        child.kill()
        k32.CloseHandle(wintypes.HANDLE(pipe))


def test_the_hook_says_the_agent_s_process_at_the_start_and_each_prompt(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from axor_wrap.agents import callers as callers_mod
    from axor_wrap.agents import client

    seen: list[HookEvent] = []
    monkeypatch.setattr(client, "decide", lambda event, **k: seen.append(event) or {"allow": True})
    monkeypatch.setattr(callers_mod, "agent_cli_pid", lambda start=None: 4242)
    for n, name in enumerate(("SessionStart", "UserPromptSubmit", "PreToolUse")):
        raw = json.dumps({"session_id": "s-1", "cwd": "/w", "hook_event_name": name,
                          "tool_name": "Read", "tool_input": {}, "tool_use_id": f"t{n}"})
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        client.hook_main("claude-code")
    assert [e.pid for e in seen] == [4242, 4242, 0]
