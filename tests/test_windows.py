"""Native Windows (axor_wrap.windows): the hooks' sidecar over 127.0.0.1 with a
token, hook command lines every Windows shell reads, the agent CLIs npm
installs, and what the heartbeat says. Remote sessions on Windows:
tests/test_remote_conpty.py.

Most run everywhere, with the Windows branch switched on; those marked
``windows`` need the real thing (the CI's windows-latest job)."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from axor_wrap import windows
from axor_wrap.agents import client, install, rules, sidecar

on_windows = pytest.mark.skipif(not windows.IS_WINDOWS, reason="needs native Windows")
SLOW = 180      # seconds: the first start of a program on a CI runner took 43 once, and over 60 twice


# ── the sidecar on 127.0.0.1, behind a token ─────────────────────────────────

@pytest.fixture
def tcp_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The Windows transport, here on any system: an answering server whose
    endpoint file is ``path``."""
    monkeypatch.setattr(sidecar, "IS_WINDOWS", True)
    path = str(tmp_path / "ws.sock")
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        message = json.loads(await reader.readline())
        writer.write((json.dumps({"echo": message}) + "\n").encode())
        await writer.drain()
        writer.close()

    async def run() -> None:
        server = await sidecar._listen(on_client, path)
        ready.set()
        async with server:
            await asyncio.Event().wait()

    thread = threading.Thread(target=loop.run_until_complete, args=(run(),), daemon=True)
    thread.start()
    assert ready.wait(5)
    yield path
    loop.call_soon_threadsafe(loop.stop)


def test_a_hook_reaches_the_sidecar_through_its_endpoint_file(tcp_sidecar: str) -> None:
    endpoint = json.loads(Path(tcp_sidecar).read_text(encoding="utf-8"))
    assert endpoint["port"] > 0 and len(endpoint["token"]) == 64
    assert client._request(tcp_sidecar, {"op": "node_report", "node_id": "n"}, 5.0) == {
        "echo": {"op": "node_report", "node_id": "n"}}
    assert client._ping(tcp_sidecar) and sidecar._alive(tcp_sidecar)


def test_a_caller_without_the_token_is_hung_up_on(tcp_sidecar: str) -> None:
    port = json.loads(Path(tcp_sidecar).read_text(encoding="utf-8"))["port"]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(b"not-the-token\n" + json.dumps({"op": "node_report"}).encode() + b"\n")
        assert conn.recv(1024) == b""                  # closed, nothing answered


def test_no_endpoint_file_is_no_sidecar_and_the_hook_still_answers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sidecar, "IS_WINDOWS", True)
    missing = str(tmp_path / "none.sock")
    assert not client._ping(missing) and not sidecar._alive(missing)
    (tmp_path / "bad.sock").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        sidecar.dial(str(tmp_path / "bad.sock"), 1.0)
    # fail-open as before: nothing reachable, judged in this process
    assert client.node_report(str(tmp_path), "n") == {"known": False, "calls": [], "sources": []}


def test_the_endpoint_file_is_made_this_users_alone(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setenv("USERDOMAIN", "LAB")
    monkeypatch.setattr(windows.getpass, "getuser", lambda: "ada")
    windows.protect(tmp_path / "x.json")
    assert ran == [["icacls", str(tmp_path / "x.json"), "/inheritance:r", "/grant:r", "LAB\\ada:F"]]


def test_an_icacls_that_hangs_is_left_after_its_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What it started may hold its output open: with a pipe there, ``run`` waits on after the timeout."""
    seen: dict = {}
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows.subprocess, "run", lambda _argv, **kw: seen.update(kw))
    windows.protect(tmp_path / "x.json")
    assert seen["timeout"] and not seen.get("capture_output")
    assert seen["stdout"] == seen["stderr"] == subprocess.DEVNULL


@on_windows
def test_a_real_sidecar_answers_a_hook_on_windows(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole way: a hook starts the sidecar (no window, its own process
    group), which takes the event over 127.0.0.1."""
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", str(tmp_path / "ws.sock"))
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    monkeypatch.setenv("AXOR_SIDECAR_IDLE", "20")
    try:
        assert client.ensure_sidecar(str(tmp_path), wait=20.0)
        assert client.node_report(str(tmp_path), "nobody")["known"] is False
    finally:
        pid = json.loads((tmp_path / "ws.sock").read_text(encoding="utf-8")).get("pid")
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)


# ── the hook's command line ──────────────────────────────────────────────────

@pytest.mark.parametrize(("exe", "word"), [
    (r"C:\Users\ada\AppData\Roaming\uv\tools\axor-wrap\Scripts\python.exe",
     "C:/Users/ada/AppData/Roaming/uv/tools/axor-wrap/Scripts/python.exe"),
    (r"C:\Users\Ada Lovelace\uv\tools\axor-wrap\Scripts\python.exe",
     '"C:/Users/Ada Lovelace/uv/tools/axor-wrap/Scripts/python.exe"'),
])
def test_a_windows_hook_command_reads_the_same_in_every_shell(
        exe: str, word: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "IS_WINDOWS", True)
    monkeypatch.setattr(sys, "executable", exe)
    monkeypatch.setattr(windows, "_short_path", lambda p: p)     # a volume without 8.3 names
    assert install.hook_command("claude-code") == f"{word} -X utf8 -P -m axor_wrap.cli hook claude-code"


def test_a_path_with_a_space_takes_its_short_name_when_there_is_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "_short_path", lambda p: r"C:\Users\ADALOV~1\python.exe")
    assert windows.command_word(r"C:\Users\Ada Lovelace\python.exe") == "C:/Users/ADALOV~1/python.exe"


def test_unix_hook_commands_are_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "IS_WINDOWS", False)
    monkeypatch.setattr(sys, "executable", "/opt/my env/bin/python")
    assert install.hook_command("codex") == "'/opt/my env/bin/python' -P -m axor_wrap.cli hook codex"


@on_windows
@pytest.mark.parametrize("shell", [["cmd", "/d", "/c"], ["powershell", "-NoProfile", "-Command"]])
def test_the_installed_hook_command_runs_in_windows_shells(shell: list[str], tmp_path: Path) -> None:
    command = install.hook_command("claude-code")
    if shell[0] == "powershell" and command.startswith('"'):
        pytest.skip("PowerShell needs & before a quoted program (a path with a space, no 8.3 name)")
    env = {**os.environ, "USERPROFILE": str(tmp_path), "HOME": str(tmp_path),
           "AXOR_REMOTE": "0"}
    out = subprocess.run([*shell, command], input="not json", capture_output=True, text=True,
                         timeout=SLOW, env=env, check=False)
    assert out.returncode == 0, out.stderr
    assert "axor: unreadable hook event" in out.stderr


def test_the_written_settings_hold_the_windows_command(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "IS_WINDOWS", True)
    monkeypatch.setattr(sys, "executable", r"C:\tools\Scripts\python.exe")
    path = install.install("claude-code", tmp_path)
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert hooks["PreToolUse"][0]["hooks"][0]["command"] == (
        "C:/tools/Scripts/python.exe -X utf8 -P -m axor_wrap.cli hook claude-code")
    assert install.has_hooks("claude-code", tmp_path)           # still found as ours


# ── the agent CLIs, as npm installs them ─────────────────────────────────────

NPM_SHIM = (
    '@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n'
    'CALL :find_dp0\r\n\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n'
    ') ELSE (\r\n  SET "_prog=node"\r\n  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n'
    'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
    '"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n')


def _npm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, node: bool) -> Path:
    shim = tmp_path / "claude.cmd"
    shim.write_text(NPM_SHIM, encoding="utf-8")
    script = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    if node:
        (tmp_path / "node.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows.shutil, "which",
                        lambda name: str(shim) if name == "claude" else "/bin/node")
    return script


def test_an_npm_agent_runs_as_its_node_script_not_through_cmd(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _npm(tmp_path, monkeypatch, node=True)
    prompt = 'say "hi" & del * | 100%'
    assert windows.cli_argv(["claude", "-p", prompt]) == [
        str(tmp_path / "node.exe"), str(script), "-p", prompt]


def test_an_npm_agent_without_node_beside_it_takes_node_from_path(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _npm(tmp_path, monkeypatch, node=False)
    assert windows.cli_argv(["claude", "-p", "x"]) == ["/bin/node", str(script), "-p", "x"]


def test_an_agent_exe_is_run_by_its_full_path_and_elsewhere_nothing_changes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "claude.exe"
    monkeypatch.setattr(windows.shutil, "which", lambda name: str(exe))
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    assert windows.cli_argv(["claude", "-p", "x"]) == ["claude", "-p", "x"]
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    assert windows.cli_argv(["claude", "-p", "x"]) == [str(exe), "-p", "x"]
    monkeypatch.setattr(windows.shutil, "which", lambda name: None)
    assert windows.cli_argv(["codex", "exec"]) == ["codex", "exec"]     # not here: as given


# ── what the machine tells the plane ─────────────────────────────────────────

def test_the_heartbeat_says_the_system_and_sessions_on_every_system(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    assert windows.machine_traits()["capabilities"] == ["remote_sessions", "tree_worktrees", "step_accounts", "github_writers", "neighbours"]
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr("platform.system", lambda: "Windows")
    assert windows.machine_traits() == {"platform": "windows", "capabilities": ["remote_sessions", "tree_worktrees", "step_accounts", "github_writers", "neighbours"]}


# ── the rules read Windows paths ─────────────────────────────────────────────

@on_windows
def test_the_rules_read_windows_paths(tmp_path: Path) -> None:
    root = str(tmp_path / "Repo")
    home = os.path.expanduser("~")
    assert rules.check_call("write", {"path": os.path.join(root, "src", "a.py")}, root) is None
    assert rules.check_call("write", {"path": os.path.join(root.lower(), "b.py")}, root) is None
    assert rules.check_call(
        "write", {"path": os.path.join(root, ".claude", "settings.json")}, root).id == "agent_config"
    assert rules.check_call("read", {"path": os.path.join(root, ".env")}, root).id == "secrets"
    assert rules.check_call("write", {"path": r"D:\elsewhere\x.txt"}, root).id == "writes_outside"
    assert rules.check_call("bash", {"command": "echo x > D:/elsewhere/x.txt"}, root).id \
        == "writes_outside"
    assert rules.check_call("write", {"path": os.path.join(home, ".bashrc")}, root).id \
        == "persistence"
    git_bash = "/" + home[0].lower() + home[2:].replace("\\", "/")
    assert rules.check_call("bash", {"command": f"echo x >> {git_bash}/.bashrc"}, root).id \
        == "persistence"
