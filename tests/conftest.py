"""No test reads or writes the real machine's Control-Plane connection."""
from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import connection

    monkeypatch.setattr(connection, "path", lambda: tmp_path / ".axor" / "connection.json")


@pytest.fixture(autouse=True)
def _no_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paused call is refused at once in tests (test_session_controls waits)."""
    monkeypatch.setattr("axor_wrap.agents.sidecar.HOLD_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test talks to the real systemctl / launchctl: with nothing to answer,
    `axor-wrap connect` finds no service manager and installs none."""
    monkeypatch.setattr("axor_wrap.service._run", lambda argv: (127, "not in tests"))
