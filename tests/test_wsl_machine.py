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
