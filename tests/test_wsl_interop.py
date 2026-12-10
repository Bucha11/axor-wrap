"""A WSL service started at boot finds a working WSL_INTEROP of its own."""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest

from axor_wrap import windows

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="unix sockets")


def _sock(path: Path) -> socket.socket:
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    return s


def test_off_wsl_nothing_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "in_wsl", lambda: False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    assert windows.ensure_wsl_interop() == ""
    assert "WSL_INTEROP" not in os.environ


def test_a_service_without_one_takes_inits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "w"
    run.mkdir()
    keep = [_sock(run / "1_interop"), _sock(run / "287_interop")]
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    assert windows.ensure_wsl_interop(str(run)) == str(run / "1_interop")
    assert os.environ["WSL_INTEROP"] == str(run / "1_interop")
    # one set that is gone (its terminal closed): replaced; a live one is kept
    monkeypatch.setenv("WSL_INTEROP", str(run / "999_interop"))
    assert windows.ensure_wsl_interop(str(run)) == str(run / "1_interop")
    monkeypatch.setenv("WSL_INTEROP", str(run / "287_interop"))
    assert windows.ensure_wsl_interop(str(run)) == str(run / "287_interop")
    for s in keep:
        s.close()


def test_without_inits_the_newest_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "w"
    run.mkdir()
    old, new = _sock(run / "5_interop"), _sock(run / "9_interop")
    os.utime(run / "5_interop", (1, 1))
    (run / "7_interop").write_text("not a socket")
    monkeypatch.setattr(windows, "in_wsl", lambda: True)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    assert windows.ensure_wsl_interop(str(run)) == str(run / "9_interop")
    old.close()
    new.close()
