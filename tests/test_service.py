"""The background service `axor-wrap connect` installs: a systemd user unit on
Linux, a LaunchAgent on macOS, none elsewhere — against recorded systemctl /
launchctl, in a temporary HOME. No real service is touched."""
from __future__ import annotations

import getpass
import http.server
import json
import os
import plistlib
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

import pytest

from axor_wrap import connection, service
from axor_wrap.cli import main


class Ctl:
    """systemctl / launchctl as recorded: every call, the answers given."""

    def __init__(self, fail: tuple[str, ...] = (), answers: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.there = True           # for connect's tests: is there a manager at all
        self.fail = fail
        self.answers = answers or {}

    def __call__(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(list(argv))
        words = " ".join(argv)
        if any(f in words for f in self.fail):
            return 1, "Failed to connect to bus: No medium found"
        return 0, next((a for k, a in self.answers.items() if k in words), "")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    monkeypatch.delenv("AXOR_INGEST_KEY", raising=False)
    return tmp_path


# ── Linux: a systemd user unit ───────────────────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="systemd / launchd paths are POSIX paths")
def test_on_linux_a_user_unit_runs_the_daemon_and_logs_under_axor(home: Path) -> None:
    ctl = Ctl()
    found = service.manager(home=home, system="Linux", run=ctl)
    assert isinstance(found, service.Systemd)
    assert service.install_main(found, say=lambda _s: None) == 0
    unit = (home / ".config/systemd/user/axor-wrap.service").read_text()
    assert f"ExecStart={sys.executable} -P -m axor_wrap.cli daemon" in unit
    assert f"StandardOutput=append:{home}/.axor/daemon.log" in unit
    assert "Restart=always" in unit and "WantedBy=default.target" in unit
    assert 'Environment="PATH=' in unit
    assert ctl.calls[1:4] == [["systemctl", "--user", "daemon-reload"],
                              ["systemctl", "--user", "enable", "axor-wrap.service"],
                              ["systemctl", "--user", "restart", "axor-wrap.service"]]


def test_lingering_is_turned_on_so_the_daemon_starts_after_a_reboot(home: Path) -> None:
    """Without it the user manager starts only at a login: after a reboot or a
    WSL restart neither the daemon nor /run/user/<uid> is there."""
    user = getpass.getuser()
    ctl = Ctl(answers={"show-user": "Linger=no"})
    said: list[str] = []
    assert service.install_main(service.manager(home=home, system="Linux", run=ctl),
                                say=said.append) == 0
    assert ctl.calls[-2:] == [["loginctl", "show-user", user, "-p", "Linger"],
                              ["loginctl", "enable-linger", user]]
    assert "lingering turned on" in said[-1]


def test_lingering_already_on_is_left_alone(home: Path) -> None:
    ctl = Ctl(answers={"show-user": "Linger=yes"})
    said: list[str] = []
    service.install_main(service.manager(home=home, system="Linux", run=ctl), say=said.append)
    assert not [c for c in ctl.calls if "enable-linger" in c]
    assert len(said) == 1


def test_lingering_this_user_may_not_turn_on_is_said_with_the_command(home: Path) -> None:
    user = getpass.getuser()
    ctl = Ctl(fail=("enable-linger",), answers={"show-user": "Linger=no"})
    said: list[str] = []
    assert service.install_main(service.manager(home=home, system="Linux", run=ctl),
                                say=said.append) == 0          # the service itself is on
    assert said[-1].endswith(f"sudo loginctl enable-linger {user}")
    assert "reboot" in said[-1] and "WSL restart" in said[-1]


def test_installing_again_updates_the_one_unit(home: Path) -> None:
    ctl = Ctl()
    for _ in range(2):
        service.install_main(service.manager(home=home, system="Linux", run=ctl),
                             say=lambda _s: None)
    assert [p.name for p in (home / ".config/systemd/user").iterdir()] == ["axor-wrap.service"]
    assert ctl.calls.count(["systemctl", "--user", "restart", "axor-wrap.service"]) == 2


def test_without_a_user_manager_it_says_to_run_the_daemon_by_hand(home: Path) -> None:
    """WSL without systemd, a container: systemctl is there, its user bus is not."""
    ctl = Ctl(fail=("show-environment",))
    said: list[str] = []
    found = service.manager(home=home, system="Linux", run=ctl)
    assert found is None
    assert service.install_main(found, say=said.append) == 1
    assert "axor-wrap daemon" in said[0]
    assert not (home / ".config").exists()
    assert ctl.calls == [["systemctl", "--user", "show-environment"]]


def test_a_unit_systemd_will_not_start_is_said_with_the_way_round_it(home: Path) -> None:
    said: list[str] = []
    found = service.manager(home=home, system="Linux", run=Ctl(fail=("restart",)))
    assert service.install_main(found, say=said.append) == 1
    assert "not started" in said[0] and "axor-wrap daemon" in said[0]


def test_status_stop_and_uninstall_on_linux(home: Path) -> None:
    ctl = Ctl(answers={"is-active": "active"})
    found = service.manager(home=home, system="Linux", run=ctl)
    said: list[str] = []
    assert service.main("status", found, say=said.append) == 1      # not installed yet
    service.install_main(found, say=said.append)
    assert service.main("status", found, say=said.append) == 0
    assert said[-1].startswith("running (active)")
    assert service.main("stop", found, say=said.append) == 0
    assert ["systemctl", "--user", "stop", "axor-wrap.service"] in ctl.calls
    assert service.main("uninstall", found, say=said.append) == 0
    assert ["systemctl", "--user", "disable", "--now", "axor-wrap.service"] in ctl.calls
    assert not found.path.exists()
    assert service.main("uninstall", found, say=said.append) == 0 and said[-1] == "not installed"


# ── macOS: a LaunchAgent ─────────────────────────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="systemd / launchd paths are POSIX paths")
def test_on_macos_a_launch_agent_runs_the_daemon(home: Path) -> None:
    ctl = Ctl()
    found = service.manager(home=home, system="Darwin", run=ctl, uid=501)
    assert isinstance(found, service.Launchd)
    for _ in range(2):                                     # again: replaced, not doubled
        assert service.install_main(found, say=lambda _s: None) == 0
    plist = home / "Library/LaunchAgents/net.useaxor.axor-wrap.plist"
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"] == [sys.executable, "-P", "-m", "axor_wrap.cli", "daemon"]
    assert data["RunAtLoad"] and data["KeepAlive"]
    assert data["StandardOutPath"] == data["StandardErrorPath"] == f"{home}/.axor/daemon.log"
    assert "PATH" in data["EnvironmentVariables"]
    assert ctl.calls[1:3] == [["launchctl", "bootout", "gui/501/net.useaxor.axor-wrap"],
                              ["launchctl", "bootstrap", "gui/501", str(plist)]]
    assert len(list(plist.parent.iterdir())) == 1


def test_status_stop_and_uninstall_on_macos(home: Path) -> None:
    ctl = Ctl(answers={"print gui/501/": "{\n\tstate = running\n}"})
    found = service.manager(home=home, system="Darwin", run=ctl, uid=501)
    service.install_main(found, say=lambda _s: None)
    said: list[str] = []
    assert service.main("status", found, say=said.append) == 0
    assert said[-1].startswith("running (running)")
    ctl.calls.clear()
    service.main("stop", found, say=said.append)
    assert ctl.calls == [["launchctl", "bootout", "gui/501/net.useaxor.axor-wrap"]]
    service.main("uninstall", found, say=said.append)
    assert not found.path.exists()


# ── Windows: a Task Scheduler task at logon ──────────────────────────────────

def _windows(home: Path, ctl: Ctl, alive: set[int] | None = None) -> service.TaskScheduler:
    found = service.manager(home=home, system="Windows", run=ctl)
    assert isinstance(found, service.TaskScheduler)
    found.user = "LAB\\ada"
    found._alive = lambda pid: pid in (alive or set())
    return found


def test_on_windows_a_logon_task_runs_the_supervisor_without_a_window(home: Path) -> None:
    ctl = Ctl()
    found = _windows(home, ctl)
    for _ in range(2):                                     # again: replaced, not doubled
        assert service.install_main(found, say=lambda _s: None) == 0
    xml = (home / ".axor" / "axor-wrap-task.xml").read_text(encoding="utf-16")
    ElementTree.fromstring(xml.encode("utf-16"))                   # what schtasks /XML reads
    assert "<LogonTrigger><Enabled>true</Enabled><UserId>LAB\\ada</UserId></LogonTrigger>" in xml
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml            # /RL LIMITED
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml  # not stopped after 3 days
    assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in xml
    assert "<Arguments>-P -m axor_wrap.service</Arguments>" in xml
    xml_path = str(home / ".axor" / "axor-wrap-task.xml")
    assert ctl.calls[:5] == [["schtasks", "/Query", "/TN", "axor-wrap"],
                             ["schtasks", "/Create", "/TN", "axor-wrap", "/XML", xml_path, "/F"],
                             ["schtasks", "/End", "/TN", "axor-wrap"],
                             ["schtasks", "/Run", "/TN", "axor-wrap"],
                             ["schtasks", "/Create", "/TN", "axor-wrap", "/XML", xml_path, "/F"]]
    assert [p.name for p in (home / ".axor").iterdir()] == ["axor-wrap-task.xml"]


def test_the_windows_task_runs_pythonw_beside_this_interpreter(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    for name in ("python.exe", "pythonw.exe"):
        (scripts / name).write_text("")
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    assert service.command(windows=True) == [str(scripts / "pythonw.exe"), "-P", "-m", "axor_wrap.service"]
    assert service.command(windows=False) == [str(scripts / "python.exe"), "-P", "-m", "axor_wrap.cli",
                                              "daemon"]


def test_a_task_windows_will_not_create_is_said_with_the_way_round_it(home: Path) -> None:
    said: list[str] = []
    found = _windows(home, Ctl(fail=("/Create",)))
    assert service.install_main(found, say=said.append) == 1
    assert "not started" in said[0] and "axor-wrap daemon" in said[0]


def test_status_stop_and_uninstall_on_windows(home: Path) -> None:
    ctl = Ctl()
    found = _windows(home, ctl, alive={4242})
    said: list[str] = []
    assert service.main("status", found, say=said.append) == 1      # not installed yet
    service.install_main(found, say=said.append)
    service.pid_path(home).write_text("4242")                      # what the supervisor writes
    assert service.main("status", found, say=said.append) == 0
    assert said[-1].startswith("running (pid 4242)")
    ctl.calls.clear()
    assert service.main("stop", found, say=said.append) == 0
    assert ctl.calls == [["schtasks", "/End", "/TN", "axor-wrap"],
                         ["taskkill", "/PID", "4242", "/T", "/F"]]
    assert not service.pid_path(home).exists()
    assert service.main("status", found, say=said.append) == 1
    assert service.main("uninstall", found, say=said.append) == 0
    assert ["schtasks", "/Delete", "/TN", "axor-wrap", "/F"] in ctl.calls
    assert not found.path.exists()
    assert service.main("uninstall", found, say=said.append) == 0 and said[-1] == "not installed"


def test_without_schtasks_there_is_no_service_on_windows(home: Path) -> None:
    assert service.manager(home=home, system="Windows", run=lambda argv: (127, "")) is None


def test_the_supervisor_runs_the_daemon_hidden_and_again_after_it_ends(home: Path) -> None:
    started: list[tuple[list[str], dict]] = []

    class Child:
        pid = 31337

        def wait(self) -> int:
            return 1

    def popen(argv: list[str], **kw: object) -> Child:
        started.append((argv, kw))
        return Child()

    rests: list[float] = []
    assert service.supervise(home=home, popen=popen, rest=rests.append, rounds=2, run=Ctl()) == 0
    assert len(started) == 2 and rests == [service.RESTART_S] * 2
    argv, kw = started[0]
    assert argv[-6:] == ["-X", "utf8", "-P", "-m", "axor_wrap.cli", "daemon"]
    assert kw["creationflags"] == 0x08000000                       # CREATE_NO_WINDOW
    assert kw["env"][service.SUPERVISOR_ENV] == str(os.getpid())   # the daemon follows it
    assert service.pid_path(home).read_text() == "31337"
    assert service.log_path(home).exists()


@pytest.mark.parametrize("alive,killed", [(True, True), (False, False)])
def test_the_supervisor_ends_a_daemon_a_previous_one_left_behind(home: Path, alive: bool,
                                                                 killed: bool) -> None:
    """Stop-ScheduledTask ended only the supervisor: its daemon ran on, and every
    restart added one more. A new supervisor ends the one the pid file names."""
    service.pid_path(home).parent.mkdir(parents=True, exist_ok=True)
    service.pid_path(home).write_text("4242", encoding="utf-8")
    ctl = Ctl()

    class Child:
        pid = 31337

        def wait(self) -> int:
            return 0

    order: list[str] = []
    service.supervise(home=home, popen=lambda *a, **k: order.append("start") or Child(),
                      rest=lambda _s: None, rounds=1,
                      run=lambda argv: (order.append(" ".join(argv)), ctl(argv))[1],
                      alive=lambda pid: alive and pid == 4242)
    want = (["taskkill /PID 4242 /T /F"] if killed else []) + ["start"]
    assert order == want


def test_the_daemon_ends_when_its_supervisor_does() -> None:
    import threading

    left = threading.Event()
    waited: list[int] = []
    env = {service.SUPERVISOR_ENV: "777"}
    assert service.follow_supervisor(environ=env, wait=lambda pid: waited.append(pid) or True,
                                     leave=left.set)
    assert left.wait(5) and waited == [777]
    # not started by a supervisor (by hand, in a terminal): nothing to follow
    assert not service.follow_supervisor(environ={}, wait=lambda pid: True, leave=left.set)
    # a supervisor it cannot watch: it stays
    stay = threading.Event()
    service.follow_supervisor(environ=env, wait=lambda pid: False, leave=stay.set)
    assert not stay.wait(0.3)


def test_other_systems_have_no_service() -> None:
    assert service.manager(system="FreeBSD", run=Ctl()) is None


# ── axor-wrap connect: one command sets the machine up ──────────────────────

@pytest.fixture
def plane() -> Iterator[str]:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def machine(home: Path, monkeypatch: pytest.MonkeyPatch) -> Ctl:
    """A laptop with `claude` on PATH (not codex), in a repository, with systemd."""
    bin_dir = home / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n")
    (bin_dir / "claude").chmod(0o755)
    if os.name == "nt":                         # found by its extension there; git kept
        (bin_dir / "claude.cmd").write_text("@echo off\n")
        monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir),
                                                    os.path.dirname(shutil.which("git") or "")]))
    else:
        monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    repo = home / "api"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    ctl = Ctl()
    monkeypatch.setattr(service, "manager",
                        lambda: service.Systemd(home, ctl) if ctl.there else None)
    return ctl


def test_connect_installs_the_hooks_and_the_service(plane: str, home: Path, machine: Ctl,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    for _ in range(2):                                   # again: updated, not doubled
        assert main(["connect", plane, "--key", "good"]) == 0
    out = capsys.readouterr().out
    hooks = json.loads((home / ".claude" / "settings.json").read_text())["hooks"]
    assert all(len(entries) == 1 for entries in hooks.values())
    assert "axor_wrap.cli hook claude-code" in json.dumps(hooks)
    assert "axor_pair" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert not (home / ".codex").exists()                 # codex is not on PATH here
    assert (home / ".config/systemd/user/axor-wrap.service").exists()
    assert "runs in the background" in out
    assert connection.repo() == str((home / "api").resolve())


def test_connect_gates_claude_codes_mcp_servers(plane: str, home: Path, machine: Ctl,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"files": {"command": "npx"}}}))
    assert main(["connect", plane, "--key", "good", "--no-service"]) == 0
    servers = json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert servers["files"]["args"][-5:] == ["mcp-gate", "--name", "files", "--", "npx"]
    assert servers["axor_pair"]["args"] == ["-P", "-m", "axor_wrap.agents.pair_mcp"]
    assert "files (user): gated" in capsys.readouterr().out


def test_connect_no_service_leaves_the_service_out(plane: str, home: Path, machine: Ctl) -> None:
    assert main(["connect", plane, "--key", "good", "--no-service"]) == 0
    assert (home / ".claude" / "settings.json").exists()
    assert machine.calls == []
    assert not (home / ".config").exists()


def test_connect_where_there_is_no_service_manager_says_the_one_command(
        plane: str, home: Path, machine: Ctl, capsys: pytest.CaptureFixture[str]) -> None:
    machine.there = False
    assert main(["connect", plane, "--key", "good"]) == 0
    assert "axor-wrap daemon" in capsys.readouterr().out


def test_connect_leaves_a_repositorys_own_axor_hooks_and_says_so(
        plane: str, home: Path, machine: Ctl, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    """A project's hooks are the team's (often committed): never rewritten
    from one laptop. Both scopes calling axor is safe: one judgement."""
    import io

    from axor_wrap.agents import client
    from axor_wrap.agents.install import has_hooks, install
    from axor_wrap.daemon import repos_path

    here, other = (home / "api").resolve(), home / "web"
    other.mkdir()
    for repo in (here, other):
        install("claude-code", repo)
    before = {r: (r / ".claude" / "settings.json").read_bytes() for r in (here, other)}
    repos_path().parent.mkdir(parents=True)
    repos_path().write_text(json.dumps({"repos": [str(other)]}))   # a repository seen before
    assert main(["connect", plane, "--key", "good", "--no-service"]) == 0
    assert {r: (r / ".claude" / "settings.json").read_bytes() for r in before} == before
    out = capsys.readouterr().out
    for repo in (here, other):
        assert f"{repo}: project hooks for axor found — they stay; each event is still " \
               "judged once" in out
    assert has_hooks("claude-code", home, user=True) and has_hooks("claude-code", here)
    # Claude Code calls both; the call is judged once
    judged = []
    monkeypatch.setattr(client, "decide", lambda e: judged.append(e.tool_use_id) or {"allow": True})
    call = json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(here),
                       "tool_name": "Bash", "tool_input": {"command": "ls"},
                       "tool_use_id": "t1"})
    for _ in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(call))
        assert client.hook_main("claude-code") == 0
    assert judged == ["t1"]
