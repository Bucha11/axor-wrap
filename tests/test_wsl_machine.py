"""WSL shares the Windows host name and is a machine of its own."""
from __future__ import annotations

import socket

import pytest

from axor_wrap import windows
from axor_wrap.remote import host


def test_wsl_is_its_own_machine_with_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "KOMPUTER")
    monkeypatch.setattr(windows, "in_wsl", lambda: False)
    on_windows = host.machine_id()
    assert windows.host_name() == "KOMPUTER"
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    assert windows.host_name() == "KOMPUTER (WSL)"
    assert host.machine_id() != on_windows
