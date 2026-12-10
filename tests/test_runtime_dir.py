"""Where a user's sockets go when XDG_RUNTIME_DIR names nothing usable."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

from axor_wrap.agents import sidecar
from axor_wrap.remote import session
from axor_wrap.windows import runtime_dir


def test_a_runtime_dir_that_is_there_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert runtime_dir() == str(tmp_path)


def test_a_runtime_dir_that_is_not_there_falls_back_to_temp(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # WSL before its user manager starts: the variable names /run/user/<uid>, absent
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run" / "user" / "1000"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    assert runtime_dir() == str(tmp_path / "tmp")
    monkeypatch.delenv("AXOR_SIDECAR_SOCKET", raising=False)
    monkeypatch.delenv("AXOR_PTY_DIR", raising=False)
    assert sidecar.socket_path(str(tmp_path)).startswith(str(tmp_path / "tmp"))
    assert str(session.pty_dir()).startswith(str(tmp_path / "tmp"))


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX modes, not root")
def test_a_runtime_dir_we_cannot_write_falls_back_to_temp(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shut = tmp_path / "shut"
    shut.mkdir(mode=0o500)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(shut))
    assert runtime_dir() == tempfile.gettempdir()
