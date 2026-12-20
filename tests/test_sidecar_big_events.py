"""An event of any size is governed: a tool's whole output rides in one line."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest

from axor_wrap.agents import client, parse_event
from axor_wrap.agents import sidecar as sidecar_mod

pytestmark = pytest.mark.skipif(os.name == "nt", reason="a unix socket")


def _served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    path = str(tmp_path / "s.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", path)
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    threading.Thread(target=lambda: asyncio.run(sidecar_mod.serve(str(tmp_path), path, idle=5)),
                     daemon=True).start()
    deadline = time.time() + 5
    while not os.path.exists(path) and time.time() < deadline:
        time.sleep(0.05)
    return path


def test_an_output_past_64_kib_is_read_not_waved_through(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _served(tmp_path, monkeypatch)
    page = "<p>a long fetched page</p>\n" * 20_000          # ~540 KB
    done = parse_event("claude-code", {
        "session_id": "s1", "cwd": str(tmp_path), "hook_event_name": "PostToolUse",
        "tool_name": "WebFetch", "tool_input": {"url": "https://example.org/"},
        "tool_response": page, "tool_use_id": "t1"})
    answer = client._request(path, done.to_wire(), 30)
    assert "error" not in answer


def test_an_event_the_sidecar_cannot_check_is_said_to_the_person(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _served(tmp_path, monkeypatch)
    with sidecar_mod.dial(path, 10) as conn:
        conn.sendall(b"not an event\n")
        answer = json.loads(conn.makefile().readline())
    assert answer["allow"] is True and "error" in answer
    assert "went ungoverned" in answer["user_message"]


def test_an_upgrade_stops_the_sidecar_running_the_old_code(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    versions = iter([("0.5.61", "0.13.4"), ("0.5.61", "0.13.4")])
    monkeypatch.setattr(sidecar_mod, "_installed", lambda: next(versions, ("0.5.62", "0.13.5")))
    monkeypatch.setattr(sidecar_mod, "CHECK_EVERY", 0.05)
    path = str(tmp_path / "s.sock")
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    started = time.time()
    asyncio.run(asyncio.wait_for(sidecar_mod.serve(str(tmp_path), path, idle=60), 10))
    assert time.time() - started < 5
    assert not os.path.exists(path)
