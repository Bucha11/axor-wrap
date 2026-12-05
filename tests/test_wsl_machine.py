"""WSL shares the Windows host name and is a machine of its own."""
from __future__ import annotations

import socket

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
