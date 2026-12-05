"""WSL shares the Windows host name and is a machine of its own."""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

from axor_wrap import windows
from axor_wrap.remote import host, local

_LOCAL_PORTS = local.local_ports          # before the suite swaps it for (0,)


def test_wsl_is_its_own_machine_with_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "KOMPUTER")
    monkeypatch.setattr(windows, "in_wsl", lambda: False)
    on_windows = host.machine_id()
    assert windows.host_name() == "KOMPUTER"
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    assert windows.host_name() == "KOMPUTER (WSL)"
    assert host.machine_id() != on_windows


def test_wsl_leaves_the_first_pairing_port_to_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "in_wsl", lambda: False)
    assert _LOCAL_PORTS() == (47821, 47822, 47823)
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    assert _LOCAL_PORTS() == (47822, 47823)


def test_a_wsl_runs_id_says_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents.events import parse_event
    from axor_wrap.agents.sidecar import Sidecar

    monkeypatch.setattr(socket, "gethostname", lambda: "KOMPUTER")
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    event = parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "12f16a05-x"})
    assert Sidecar._node_id(object.__new__(Sidecar), event) == "claude-code-KOMPUTER-WSL-12f16a05"


def test_wsl_types_into_the_windows_wezterm(monkeypatch: pytest.MonkeyPatch,
                                             tmp_path: Path) -> None:
    """A session in a WSL tab of the Windows WezTerm: WSL has no `wezterm`,
    but the GUI's wezterm.exe reaches the pane; the agent is asked about by
    its process (no tty to ask `ps`); no new pane is opened on Windows."""
    import shutil

    from axor_wrap.remote import spawn, terminal

    exe = tmp_path / "wezterm.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(windows, "IS_WINDOWS", False)         # WSL is Linux, also on Windows CI
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    monkeypatch.setattr(windows, "wsl_wezterm", lambda: str(exe))
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda n, *a, **k: None if n == "wezterm" else real_which(n))
    calls: list[list[str]] = []

    def run(argv: list[str], env: dict | None) -> str:
        calls.append(argv)
        return '[{"pane_id": 2, "title": "t"}]'

    wez = next(b for b in terminal.backends(run) if b.name == "wezterm")
    assert wez.windows_gui and wez._bin == str(exe)
    pane = wez.detect({"WEZTERM_PANE": "2", "WEZTERM_UNIX_SOCKET": "/run/x",
                       terminal.AGENT_ANCHOR: "42:7:claude"})
    assert pane is not None and pane.env == ()          # a WSL socket path means nothing there
    wez.send_text(pane, "hi")
    assert calls[-1][:2] == [str(exe), "cli"] and calls[-1][-1] == "hi"
    monkeypatch.setattr(windows, "_proc_started", lambda pid: 7 if pid == 42 else None)
    assert wez.foreground(pane) == "claude"
    monkeypatch.setattr(windows, "_proc_started", lambda pid: 8)    # pid reused
    assert wez.foreground(pane) == ""
    assert "wezterm" not in spawn.available([wez])
