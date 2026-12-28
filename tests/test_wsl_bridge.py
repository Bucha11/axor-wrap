"""WSL's WezTerm panes driven by the Windows daemon (axor_wrap.remote.wsl_bridge):
requests and answers as signed files in the Windows profile, so a WSL session
is typed into, read and opened while WSL interop is broken."""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from axor_wrap import daemon, windows
from axor_wrap.remote import registry, spawn, terminal, wsl_bridge
from axor_wrap.remote.host import Host

PANES = '[{"pane_id": 2, "title": "fix login"}]'
INTEROP_ERROR = "wezterm.exe cli list: <3>WSL ERROR: UtilAcceptVsock:281: accept4 failed 110"


class Wez:
    """The Windows side's wezterm.exe: what it was asked, a fixed answer."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], env: dict | None) -> str:
        self.calls.append(list(argv))
        if argv[2] == "list":
            return PANES
        if argv[2] == "get-text":
            return "screen of " + argv[-1]
        if argv[2] == "spawn":
            return "7\n"
        return ""


@pytest.fixture
def bridge(tmp_path: Path):  # noqa: ANN201
    """A Windows daemon serving the bridge folder of Windows user "ann" (as
    WSL sees it), and a WSL client that finds it there."""
    users = tmp_path / "windows-users"
    folder = users / "ann" / ".axor" / wsl_bridge.FOLDER
    wez = Wez()
    server = wsl_bridge.Server(folder, run=wez, binary="wezterm.exe",
                               distros=lambda: ["Ubuntu", "Debian"])
    server.prepare()
    stop = threading.Event()
    thread = threading.Thread(target=server.serve, args=(stop,), daemon=True)
    thread.start()
    client = wsl_bridge.Client(find=lambda: wsl_bridge.find_folder(users))
    yield server, client, wez
    stop.set()
    thread.join(2)


def test_list_read_and_type_go_through_the_windows_daemon(bridge) -> None:  # noqa: ANN001
    server, client, wez = bridge
    assert client.up()
    assert client.list() == PANES
    assert client.get_text("2") == "screen of 2"
    client.send_text("2", "line one\nline two")
    client.send_text("2", "\r", paste=False)
    assert wez.calls == [
        ["wezterm.exe", "cli", "list", "--format", "json"],
        ["wezterm.exe", "cli", "get-text", "--pane-id", "2"],
        ["wezterm.exe", "cli", "send-text", "--pane-id", "2", "--", "line one\nline two"],
        ["wezterm.exe", "cli", "send-text", "--pane-id", "2", "--no-paste", "--", "\r"]]
    # one answer per request, and nothing left behind
    assert sorted(p.name for p in server.folder.iterdir()) == [wsl_bridge.SECRET]


def test_a_round_trip_is_fast(bridge) -> None:  # noqa: ANN001
    _, client, _ = bridge
    client.up()
    start = time.monotonic()
    for _ in range(5):
        client.get_text("2")
    assert (time.monotonic() - start) / 5 < 0.3


def test_spawn_opens_wsl_exe_in_the_users_own_distro_and_nothing_else(bridge) -> None:  # noqa: ANN001
    _, client, wez = bridge
    pane = client.spawn("Ubuntu", "/home/ann/api", ["/usr/bin/python3", "-m", "axor_wrap.cli",
                                                    "provider-exec", "claude-code", "--"],
                        {"PATH": "/usr/bin", "AXOR_PROVIDER_SEALED": "c2VhbGVk"}, window=True)
    assert pane == "7"
    assert wez.calls[-1] == [
        "wezterm.exe", "cli", "spawn", "--new-window", "--",
        "wsl.exe", "-d", "Ubuntu", "--cd", "/home/ann/api", "--exec", "/usr/bin/env",
        "PATH=/usr/bin", "AXOR_PROVIDER_SEALED=c2VhbGVk",
        "/usr/bin/python3", "-m", "axor_wrap.cli", "provider-exec", "claude-code", "--"]
    # the user's default distro when the WSL side cannot name its own
    client.spawn("", "/home/ann", ["claude"], {})
    assert wez.calls[-1][4:8] == ["wsl.exe", "--cd", "/home/ann", "--exec"]
    n = len(wez.calls)
    for distro, cwd, argv, env in [
            ("Kali", "/home/ann", ["claude"], {}),                 # not this user's distro
            ("Ubuntu", "C:\\Users\\ann", ["claude"], {}),          # not a WSL path
            ("Ubuntu", "/home/ann", [], {}),                       # nothing to run
            ("Ubuntu", "/home/ann", ["claude"], {"A B": "x"}),     # not a variable's name
            ("Ubuntu", "/home/ann", ["claude"], {"A": "x\0y"})]:
        with pytest.raises(terminal.TerminalError):
            client.spawn(distro, cwd, argv, env)
    assert len(wez.calls) == n                                     # none ran


def test_the_bridge_runs_nothing_but_its_operations(bridge) -> None:  # noqa: ANN001
    _, client, wez = bridge
    for op, args in [("run", {"argv": ["cmd.exe"]}), ("get-text", {"pane": "2; calc"}),
                     ("send-text", {"pane": "2"})]:
        with pytest.raises(terminal.TerminalError):
            client.call(op, **args)
    assert wez.calls == []


def _request(server: wsl_bridge.Server, rid: str, secret: bytes, op: str = "list") -> Path:
    path = server.folder / f"{rid}.req"
    path.write_text(json.dumps(wsl_bridge.sign(secret, {"v": 1, "id": rid, "op": op,
                                                         "args": {}})))
    return path


def test_unsigned_stale_and_replayed_requests_get_no_answer(tmp_path: Path) -> None:
    wez = Wez()
    clock = [1000.0]
    server = wsl_bridge.Server(tmp_path / "b", run=wez, binary="wezterm.exe",
                               distros=lambda: [], clock=lambda: clock[0])
    server.prepare()
    clock[0] = time.time()
    _request(server, "a" * 32, b"not the secret")
    stale = _request(server, "b" * 32, server.secret)
    os.utime(stale, (clock[0] - 60, clock[0] - 60))
    server.once()
    assert wez.calls == [] and sorted(p.name for p in server.folder.iterdir()) == ["secret"]
    _request(server, "c" * 32, server.secret)
    server.once()
    res = server.folder / f"{'c' * 32}.res"
    answer = json.loads(res.read_text())
    assert answer["ok"] and answer["out"] == PANES and wsl_bridge.signed(server.secret, answer)
    res.unlink()
    _request(server, "c" * 32, server.secret)                     # the same request again
    server.once()
    assert not res.exists() and len(wez.calls) == 1


def test_the_secret_is_made_once_for_this_user_alone_and_leftovers_go(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows pinned: the secret file gets an ACL of this user alone (icacls)."""
    ran: list[list[str]] = []
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows.subprocess, "run", lambda argv, **kw: ran.append(argv))
    monkeypatch.setenv("USERDOMAIN", "KOMPUTER")
    monkeypatch.setattr(windows.getpass, "getuser", lambda: "ann")
    folder = tmp_path / ".axor" / wsl_bridge.FOLDER
    folder.mkdir(parents=True)
    (folder / f"{'d' * 32}.req").write_text("{}")
    (folder / f"{'d' * 32}.res").write_text("{}")
    server = wsl_bridge.Server(folder, run=Wez(), binary="wezterm.exe", distros=lambda: [])
    server.prepare()
    secret = (folder / "secret").read_text()
    assert len(secret) == 64 and server.secret == secret.encode()
    assert sorted(p.name for p in folder.iterdir()) == ["secret"]
    assert ran == [["icacls", str(folder / "secret"), "/inheritance:r", "/grant:r",
                    "KOMPUTER\\ann:F"]]
    again = wsl_bridge.Server(folder, run=Wez(), binary="wezterm.exe", distros=lambda: [])
    again.prepare()
    assert again.secret == server.secret        # the WSL side keeps what it read


def test_the_windows_daemon_serves_the_bridge(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    from axor_wrap import connection
    from axor_wrap.remote import local

    started = []
    monkeypatch.setattr(daemon, "IS_WINDOWS", True)
    monkeypatch.setattr(wsl_bridge, "start", lambda stop: started.append(stop))
    monkeypatch.setattr("axor_wrap.worker.http_client", lambda url, key: lambda *a: {})
    monkeypatch.setattr(daemon, "_work", lambda worker, stop: None)
    monkeypatch.setattr(local, "start", lambda *a: None)
    monkeypatch.setattr(Host, "run", lambda self, stop: None)
    monkeypatch.setattr(Host, "__init__", lambda self, *a, **k: None)
    connection.save("https://plane.test", "k")
    assert daemon.main() == 0
    assert len(started) == 1


def test_no_answer_falls_back_and_cleans_up(tmp_path: Path) -> None:
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "secret").write_text("ab" * 32)
    now = [0.0]

    def sleep(s: float) -> None:
        now[0] += s

    client = wsl_bridge.Client(folder, clock=lambda: now[0], sleep=sleep)
    assert not client.up()                       # nobody serves the folder
    assert list(folder.iterdir()) == [folder / "secret"]
    with pytest.raises(wsl_bridge.Unanswered):
        client.call("list")
    assert not wsl_bridge.Client(find=lambda: None).up()



def test_an_answer_windows_still_holds_is_read_again(bridge, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    """Windows refuses to open a file while it is being renamed in (a sharing
    violation): the answer is not there yet, not a dead bridge."""
    _, client, _ = bridge
    real = Path.read_bytes
    refused: list[str] = []

    def read_bytes(self: Path) -> bytes:
        if self.suffix == ".res" and not refused:
            refused.append(self.name)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    deadline = time.monotonic() + 5
    while not refused and time.monotonic() < deadline:
        assert json.loads(client.call("list")) == json.loads(PANES)
    assert refused

# ── the WSL WezTerm backend ─────────────────────────────────────────────────

def _wsl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    exe = tmp_path / "wezterm.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(windows, "IS_WINDOWS", False)         # WSL is Linux, also on Windows CI
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    monkeypatch.setattr(windows, "wsl_wezterm", lambda: str(exe))
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "wezterm" else real_which(n))
    return []


def _wez(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exe_answer: object) -> tuple:
    direct = _wsl(monkeypatch, tmp_path)

    def run(argv: list[str], env: dict | None) -> str:
        direct.append(list(argv))
        if isinstance(exe_answer, Exception):
            raise exe_answer
        return str(exe_answer)

    wez = next(b for b in terminal.backends(run) if b.name == "wezterm")
    return wez, direct


def test_wsl_types_and_opens_tabs_through_the_windows_daemon(
        bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: ANN001
    _, _, wez_exe = bridge
    wez, direct = _wez(monkeypatch, tmp_path, terminal.TerminalError(INTEROP_ERROR))
    assert wez.windows_gui and wez.bridge is not None
    pane = wez.detect({"WEZTERM_PANE": "2", terminal.AGENT_ANCHOR: "42:7:claude"})
    assert pane is not None and wez.alive(pane) and wez.title(pane) == "fix login"
    wez.send_text(pane, "hi")
    wez.send_keys(pane, ["enter"])
    assert wez.screen(pane) == "screen of 2"
    assert direct == []                                     # no wezterm.exe from WSL at all
    assert wez_exe.calls[-2][-3:] == ["--no-paste", "--", "\r"]
    # a new tab: WSL can open one now, in its distro, with the daemon's PATH
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setenv("PATH", "/home/ann/.nvm/bin:/usr/bin")
    assert "wezterm" in spawn.available([wez])
    spawner = spawn.Spawner([wez], conf={}, opener_map={})
    assert spawner.choose(None, []) == "wezterm"
    opened = spawner.spawn("wezterm", "claude-code", "/home/ann/api", ["claude", "fix it"],
                           {"CLAUDE_CONFIG_DIR": "/home/ann/.claude-work"}, [])
    assert opened == terminal.Pane("wezterm", "7")
    assert wez_exe.calls[-1][4:] == [
        "wsl.exe", "-d", "Ubuntu", "--cd", "/home/ann/api", "--exec", "/usr/bin/env",
        "PATH=/home/ann/.nvm/bin:/usr/bin", "CLAUDE_CONFIG_DIR=/home/ann/.claude-work",
        "claude", "fix it"]
    assert terminal.anchors_of(opened) == {"WEZTERM_PANE": "7"}


def test_a_provider_key_rides_sealed_to_the_launcher_in_wsl(
        bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: ANN001
    import sys

    from axor_wrap.remote.providers import ENV_SEALED

    _, _, wez_exe = bridge
    wez, _ = _wez(monkeypatch, tmp_path, "")
    spawner = spawn.Spawner([wez], conf={}, opener_map={})
    spawner.spawn("wezterm", "claude-code", "/home/ann/api", ["claude"],
                  {ENV_SEALED: "c2VhbGVk"}, [])
    argv = wez_exe.calls[-1]
    assert argv[argv.index("/usr/bin/env") + 3:] == [
        sys.executable, "-P", "-m", "axor_wrap.cli", "provider-exec", "claude-code", "--"]
    assert f"{ENV_SEALED}=c2VhbGVk" in argv and "sk-" not in " ".join(argv)


def test_a_pane_gone_on_windows_is_not_retried_through_wezterm_exe(
        bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: ANN001
    server, _, _ = bridge

    def gone(argv: list[str], env: dict | None) -> str:
        raise terminal.TerminalError("wezterm cli get-text: pane 9 not found")

    server._run = gone
    wez, direct = _wez(monkeypatch, tmp_path, "")
    with pytest.raises(terminal.TerminalError, match="not found"):
        wez.screen(terminal.Pane("wezterm", "9"))
    assert direct == [] and wez.unreachable == ""


def test_without_the_windows_daemon_wezterm_exe_is_used_as_before(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wez, direct = _wez(monkeypatch, tmp_path, PANES)
    pane = terminal.Pane("wezterm", "2")
    assert wez.alive(pane) and direct[-1][1:] == ["cli", "list", "--format", "json"]
    assert "wezterm" not in spawn.available([wez])           # no tab opens from WSL then
    with pytest.raises(terminal.TerminalError, match="does not answer"):
        wez.spawn("/home/ann", ["claude"], {})


def test_with_interop_broken_and_no_windows_daemon_a_session_says_why(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    wez, direct = _wez(monkeypatch, tmp_path, terminal.TerminalError(INTEROP_ERROR))
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    rec = {"id": "claude-code:s1", "agent": "claude-code", "session_id": "s1", "cwd": "/w",
           "status": "working", "terminal": {"WEZTERM_PANE": "2"}, "updated": time.time()}

    class Plane:
        def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
            return {}

    host = Host(Plane(), machine="h-wsl", backends=[wez], plaintext=True,
                load_profiles=lambda: None, load_sessions=lambda: [rec],
                load_accounts=lambda: [])
    (session,) = host.snapshot()
    assert session["controllable"] is False and session["unreachable"] == terminal.INTEROP
    tried = len(direct)
    host._alive.clear()
    host.snapshot()
    assert len(direct) == tried                 # every .exe hangs alike: not run again soon
    # an ended session is not said unreachable: it is resumed, not reached
    rec["status"] = "ended"
    assert "unreachable" not in host.snapshot()[0]


def test_wsl_records_its_distro_for_the_service(monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Path) -> None:
    from axor_wrap.agents.events import parse_event

    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    monkeypatch.setattr(registry, "in_wsl", lambda: True)
    monkeypatch.setattr(registry, "agent_process", lambda: "")
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    assert windows.wsl_distro() == ""
    # set by hand for the service, and with no session to say otherwise: taken
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    assert windows.wsl_distro() == "Ubuntu"
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": "/w"}),
                    {"WEZTERM_PANE": "2", "WSL_DISTRO_NAME": "Ubuntu-24.04"})
    # what WSL set in a session's terminal wins over the service's own, set by hand
    assert windows.wsl_distro() == "Ubuntu-24.04"


def test_a_session_whose_agent_died_unseen_ends_so_it_can_be_resumed(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """After `wsl --shutdown` the agent is gone with no SessionEnd hook: the
    session ends (and is resumed) instead of staying "working" and read only."""
    wez, _ = _wez(monkeypatch, tmp_path, "[]")
    ended = []
    monkeypatch.setattr(registry, "end", lambda agent, sid, now=None: ended.append(sid))
    rec = {"id": "claude-code:s1", "agent": "claude-code", "session_id": "s1", "cwd": "/w",
           "status": "working", "updated": time.time(),
           "terminal": {"WEZTERM_PANE": "2", terminal.AGENT_ANCHOR: "42:7:claude"}}
    host = Host(lambda *a: {}, machine="h-wsl", backends=[wez], plaintext=True,
                load_profiles=lambda: None, load_sessions=lambda: [rec],
                load_accounts=lambda: [])
    monkeypatch.setattr(windows, "_proc_started", lambda pid: 7 if pid == 42 else None)
    assert host.snapshot()[0]["status"] == "working" and ended == []     # it still runs
    monkeypatch.setattr(windows, "_proc_started", lambda pid: None)
    assert host.snapshot()[0]["status"] == "ended" and ended == ["s1"]


def test_text_the_windows_daemon_took_is_typed_once_however_late_it_answers(
        bridge, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # noqa: ANN001
    """Found on a phone: a message went into the session twice in one. The
    Windows daemon, busy, answered the paste after the bridge's 5 s; the WSL
    side took that as no daemon and typed the text again with wezterm.exe."""
    server, _, wez_exe = bridge
    monkeypatch.setattr(wsl_bridge, "OP_TIMEOUT_S", 0.2)
    real = server._run

    def slow(argv: list[str], env: dict | None) -> str:
        if argv[2] == "send-text":
            time.sleep(0.6)                      # past the bridge's wait, well within the taken one
        return real(argv, env)

    server._run = slow
    wez, direct = _wez(monkeypatch, tmp_path, "")
    pane = terminal.Pane("wezterm", "2")
    wez.send_text(pane, "go on")
    assert [c for c in wez_exe.calls if c[2] == "send-text"] == [
        ["wezterm.exe", "cli", "send-text", "--pane-id", "2", "--", "go on"]]
    assert direct == []                          # typed once: never again by wezterm.exe

    # taken, and still no answer: said, not typed a second time
    monkeypatch.setattr(wsl_bridge, "TAKEN_TIMEOUT_S", 0.3)
    with pytest.raises(terminal.TerminalError, match="took the text"):
        wez.send_text(pane, "and again")
    assert direct == []
