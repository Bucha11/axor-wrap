"""wezterm.exe run from WSL outside every pane (the daemon as a systemd
service) is given the Windows GUI's socket by its full Windows path: left to
itself it follows a bare ``gui-sock-<pid>`` into its own working folder and
fails, which made every session read only whenever the Windows daemon was
slow to answer."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from axor_wrap.remote import terminal


def _sock(users: Path, profile: str, pid: int, mtime: float) -> None:
    folder = users / profile / ".local" / "share" / "wezterm"
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"gui-sock-{pid}"
    p.write_text("")
    os.utime(p, (mtime, mtime))


def test_the_newest_socket_by_its_windows_path_through_wslenv(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    users = tmp_path / "mnt" / "c" / "Users"
    now = time.time()
    _sock(users, "ada", 7480, now - 60)
    _sock(users, "ada", 9120, now)          # the GUI restarted: its new socket
    monkeypatch.setenv("WSLENV", "TERM")
    env = terminal.windows_socket_env(users)
    assert env is not None
    assert env["WEZTERM_UNIX_SOCKET"].endswith(r"\Users\ada\.local\share\wezterm\gui-sock-9120")
    assert env["WEZTERM_UNIX_SOCKET"][1:3] == ":\\"
    assert env["WSLENV"] == "TERM:WEZTERM_UNIX_SOCKET"


def test_none_when_no_wezterm_ran(tmp_path: Path) -> None:
    assert terminal.windows_socket_env(tmp_path / "nobody") is None


def test_the_exe_is_run_with_it_when_the_windows_daemon_does_not_answer(
        monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict | None] = []

    def run(argv: list[str], env: dict | None = None) -> str:
        seen.append(env)
        return '[{"pane_id": 4}]'

    monkeypatch.setattr(terminal, "windows_socket_env",
                        lambda users=None: {"WEZTERM_UNIX_SOCKET": r"C:\x\gui-sock-1", "WSLENV": "WEZTERM_UNIX_SOCKET"})
    wez = terminal.WezTerm(run, binary="wezterm.exe", windows_gui=True, bridge=None)
    pane = wez.detect({"WEZTERM_PANE": "4"})
    assert pane is not None and wez.alive(pane)
    assert seen == [{"WEZTERM_UNIX_SOCKET": r"C:\x\gui-sock-1", "WSLENV": "WEZTERM_UNIX_SOCKET"}]
