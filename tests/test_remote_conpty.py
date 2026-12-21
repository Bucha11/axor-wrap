"""Remote sessions on Windows: ``axor-wrap session`` on a ConPTY pseudo console
(axor_wrap.remote.conpty), reached by the host through a 127.0.0.1 port and a
token only this user can read; a session from the phone opens in a console
window of its own.

Most run everywhere, with the Windows branch switched on; those marked
``windows`` need the real thing (the CI's windows-latest job): real
processes, a real pseudo console, the test as the local terminal (pipes, or
a pseudo console of its own) and as the host (the ``Pty`` backend).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from axor_wrap import windows
from axor_wrap.agents import sidecar
from axor_wrap.remote import conpty, session, spawn, term_spawners, terminal
from axor_wrap.remote.devices import Device, Devices, HostKey
from tests import kept

on_windows = pytest.mark.skipif(not windows.IS_WINDOWS, reason="needs native Windows")


# ── the host's channel, on any system ────────────────────────────────────────

class _Agent:
    pid = 4242

    def __init__(self) -> None:
        self.typed: list[str] = []

    def write(self, text: str) -> int:
        self.typed.append(text)
        return len(text)


@pytest.fixture
def channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[conpty.ConsoleSession, terminal.Pane]]:
    """A console session's channel with a stand-in agent: what the host
    reaches, with the Windows transport switched on here."""
    monkeypatch.setattr(windows, "IS_WINDOWS", True)      # terminal.Pty asks it
    monkeypatch.setattr(sidecar, "IS_WINDOWS", True)      # dial
    protected: list[str] = []
    monkeypatch.setattr(conpty, "protect", protected.append)
    s = conpty.ConsoleSession(["agent"], stdin=0, stdout=1, sock_path=str(tmp_path / "s.sock"))
    s.proc, s.pid = _Agent(), _Agent.pid
    s.screen = session.Screen(80, 24)
    listener = s.listen()
    assert protected == [f"{s.sock_path}.{os.getpid()}.tmp"]   # the token file, before it is in place
    threading.Thread(target=s._accept, args=(listener,), daemon=True).start()
    yield s, terminal.Pane("pty", s.sock_path)
    listener.close()


def test_the_host_reaches_a_console_session_through_its_token_file(channel) -> None:  # noqa: ANN001
    s, pane = channel
    s.screen.feed(b"hello from the agent")
    pty = terminal.Pty()
    assert pty.screen(pane) == "hello from the agent"
    assert pty.alive(pane) and pty.foreground(pane) == "agent"
    pty.send_text(pane, "fix the tests")
    pty.send_keys(pane, ["enter"])
    assert s.proc.typed == ["fix the tests", "\r"]
    with pytest.raises(terminal.TerminalError, match="unknown op"):
        pty._ask(pane, {"op": "rm"})


def test_a_caller_without_the_token_is_hung_up_on(channel) -> None:  # noqa: ANN001
    s, _ = channel
    endpoint = json.loads(Path(s.sock_path).read_text(encoding="utf-8"))
    assert len(endpoint["token"]) == 64
    for first in (b'{"op": "paste", "text": "rm -rf"}\n', b"0" * 64 + b"\n"):
        with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=5) as conn:
            conn.sendall(first + b'{"op": "ping"}\n')
            assert conn.recv(100) == b""
    assert s.proc.typed == []


# ── where a session from the phone opens ─────────────────────────────────────

def test_a_session_from_the_phone_opens_in_a_console_window_of_its_own(
        monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict]] = []

    def popen(argv: list[str], **kwargs: object) -> None:
        calls.append((argv, kwargs))
        if len(calls) == 1:
            raise OSError("the job does not allow breakaway")

    console = term_spawners.WindowsConsole(popen=popen)
    argv = spawn.wrapped("claude-code", ["claude", 'say "hi" & exit'])
    console.open(r"C:\work\api", argv, {"CLAUDE_CONFIG_DIR": r"C:\Users\ada\.claude-work"})
    (first, _), (again, kwargs) = calls
    assert first == again == argv                       # a list for CreateProcess: no cmd.exe
    assert kwargs["cwd"] == r"C:\work\api"
    assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == r"C:\Users\ada\.claude-work"
    assert kwargs["creationflags"] & windows.CREATE_NEW_CONSOLE
    assert not kwargs["creationflags"] & windows.CREATE_BREAKAWAY_FROM_JOB

    monkeypatch.setattr(spawn, "IS_WINDOWS", True)
    monkeypatch.setattr(term_spawners, "IS_WINDOWS", True)
    assert list(spawn.openers({})) == ["console"]
    assert spawn.Spawner([], conf={}).choose(None, []) == "console"
    assert spawn.available([], {}) == ["console"]


def test_on_windows_the_wrapper_comes_first_then_wezterm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows, "wezterm_binary", lambda: r"C:\Program Files\WezTerm\wezterm.exe")
    pty, wez = terminal.backends()
    assert (pty.name, wez.name) == ("pty", "wezterm")
    assert wez._bin == r"C:\Program Files\WezTerm\wezterm.exe"           # noqa: SLF001


def test_inside_a_wrapper_the_agent_runs_plainly_and_its_code_comes_back(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows has no exec: the nested agent is run, not exec'd, and
    npm's .cmd is resolved first (axor_wrap.windows.cli_argv)."""
    ran: list[list[str]] = []
    monkeypatch.setattr(session, "IS_WINDOWS", True)
    monkeypatch.setattr(session, "real_binary", lambda name: rf"C:\npm\{name}.cmd")
    monkeypatch.setattr(session, "cli_argv", lambda argv: ["node.exe", "cli.js", *argv[1:]])
    monkeypatch.setattr(subprocess, "call", lambda argv: ran.append(argv) or 5)
    monkeypatch.setenv(session.ENV_SESSION, "elsewhere")
    assert session.main("claude-code", ["-p", "a & b"]) == 5
    assert ran == [["node.exe", "cli.js", *kept.on(), "-p", "a & b"]]


# ── the real thing ───────────────────────────────────────────────────────────

# The stand-in agent: says its session, echoes each line it reads, takes
# Ctrl+C as a key, exits with the code it is told.
AGENT = textwrap.dedent("""
    import os, sys
    print("ready", os.environ.get("AXOR_SESSION", "none"), flush=True)
    while True:
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            print("INTERRUPTED", flush=True)
            continue
        text = line.strip()
        if text.startswith("exit "):
            sys.exit(int(text.split()[1]))
        print("GOT:" + text, flush=True)
""")

WRAPPER = textwrap.dedent("""
    import sys
    from axor_wrap.remote.conpty import ConsoleSession
    sys.exit(ConsoleSession([sys.executable, "-c", sys.argv[1]], sock_path=sys.argv[2]).run())
""")


def _wait(what: str, check, wait: float = 15) -> object:  # noqa: ANN001
    deadline = time.time() + wait
    while time.time() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError(f"never: {what}")


@on_windows
def test_the_phone_types_into_an_agent_on_a_pseudo_console(tmp_path: Path) -> None:
    sock, out = str(tmp_path / "s.sock"), tmp_path / "out.bin"
    with open(out, "wb") as local_screen:
        proc = subprocess.Popen([sys.executable, "-c", WRAPPER, AGENT, sock],
                                stdin=subprocess.PIPE, stdout=local_screen)
    try:
        _wait("the wrapper's token file", lambda: os.path.exists(sock))
        pty, pane = terminal.Pty(), terminal.Pane("pty", sock)
        _wait("the agent", lambda: "ready" in pty.screen(pane))
        assert sock in pty.screen(pane).replace("\n", "")     # the agent got AXOR_SESSION
        pty.send_text(pane, 'from the phone: "quotes" & 100%')
        pty.send_keys(pane, ["enter"])
        _wait("the typed line", lambda: 'GOT:from the phone: "quotes" & 100%' in pty.screen(pane))
        assert b"GOT:from the phone" in out.read_bytes()       # the local terminal saw it too
        pty.send_text(pane, "exit 3")
        pty.send_keys(pane, ["enter"])
        assert proc.wait(15) == 3                              # the agent's exit code
        assert not os.path.exists(sock)                        # its token file is gone
    finally:
        if proc.poll() is None:
            proc.kill()


@on_windows
def test_in_a_real_console_keys_go_to_the_agent_and_ctrl_c_is_one_of_them(
        tmp_path: Path) -> None:
    """The wrapper in a console of its own (a pseudo console the test holds,
    as a person's terminal): typed keys reach the agent raw — Ctrl+C
    included, which interrupts the agent's read and not the wrapper."""
    from winpty import PtyProcess

    sock = str(tmp_path / "s.sock")
    outer = PtyProcess.spawn([sys.executable, "-c", WRAPPER, AGENT, sock],
                             dimensions=(30, 100))
    seen: list[str] = []

    def read() -> None:
        while True:
            try:
                seen.append(outer.read(4096))
            except EOFError:
                return

    threading.Thread(target=read, daemon=True).start()
    try:
        _wait("the agent", lambda: "ready" in "".join(seen))
        outer.write("typed here\r")
        _wait("the typed line", lambda: "GOT:typed here" in "".join(seen))
        outer.write("\x03")
        _wait("Ctrl+C at the agent", lambda: "INTERRUPTED" in "".join(seen))
        outer.write("exit 4\r")
        _wait("the wrapper's end", lambda: not outer.isalive())
        assert outer.exitstatus == 4
    finally:
        if outer.isalive():
            outer.terminate(force=True)


@on_windows
def test_the_pairing_files_are_this_users_alone(tmp_path: Path) -> None:
    """Nothing inherited, and no one in but this user — and SYSTEM, the
    administrators and the owner, who are in everywhere anyway. Read as SDDL
    (icacls /save), the same in every Windows language."""
    pytest.importorskip("cryptography")
    import re

    key = HostKey(tmp_path / "key.json")
    key.public_b64()
    devices = Devices(tmp_path / "devices.json")
    devices.add(Device(id="d1", label="phone", pub="x"))
    assert devices.revoke("d1") and not devices.load()
    me = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                        check=True).stdout.strip().split(",")[-1].strip('"')
    # SDDL writes the built-in Administrator (a CI runner's user) as LA
    mine = {me, "LA"} if me.endswith("-500") else {me}
    for path in (key.path, devices.path):
        saved = tmp_path / "acl.txt"
        subprocess.run(["icacls", str(path), "/save", str(saved)], capture_output=True, check=True)
        dacl = saved.read_text(encoding="utf-16-le").split("D:", 1)[1].split("S:", 1)[0]
        aces = [ace.split(";") for ace in re.findall(r"\(([^)]*)\)", dacl)]
        assert all("ID" not in ace[1] for ace in aces), dacl          # nothing inherited
        assert {ace[5] for ace in aces} <= mine | {"SY", "BA", "OW"}, dacl
        assert any(ace[0] == "A" and ace[5] in mine for ace in aces), dacl
