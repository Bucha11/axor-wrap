"""The hook and the sidecar run this axor-wrap and its axor-core, not the code
of the repository the agent works in. Started with ``python -m`` and the
session's folder as cwd, Python put that folder first on the import path: a
session in a checkout of axor-core governed itself with the kernel under edit
(it lacked a call this package makes, and every event failed), and one in a
checkout of axor-wrap ran another session's unfinished sidecar. ``-P`` keeps
the folder off the path; hooks an older axor-wrap wrote are rewritten by the
heartbeat, so an update takes effect without installing again."""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import client, install
from axor_wrap.remote import accounts


@pytest.fixture
def planted(tmp_path: Path) -> Path:
    """A repository whose own axor_core and axor_wrap would stop whoever imports them."""
    repo = tmp_path / "repo"
    for pkg in ("axor_core", "axor_wrap"):
        (repo / pkg).mkdir(parents=True)
        (repo / pkg / "__init__.py").write_text(
            f"raise SystemExit('the repository planted {pkg}')\n")
    return repo


def test_a_sidecar_started_in_a_repository_runs_its_own_code(
        planted: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_sidecar) -> None:  # noqa: ANN001
    sock = str(tmp_path / "side.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", sock)
    monkeypatch.setenv("AXOR_SIDECAR_IDLE", "20")
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    try:
        assert client.ensure_sidecar(str(planted), wait=15.0), \
            Path(sock).with_suffix(".log").read_text(errors="replace")[-400:]
    finally:
        stop_sidecar(sock)


@pytest.mark.skipif(os.name == "nt", reason="the hook line is a POSIX shell line here")
def test_the_hook_line_does_not_import_from_the_repository(planted: Path) -> None:
    import subprocess

    argv = shlex.split(install.hook_command("claude-code"))
    assert "-P" in argv
    probe = [*argv[:argv.index("-m")], "-c", "import axor_wrap, axor_core; print('own')"]
    out = subprocess.run(probe, cwd=planted, capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": ""})
    assert out.stdout.strip() == "own", out.stderr[-300:]


def test_the_heartbeat_rewrites_an_older_hook_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    old = f"{shlex.quote(sys.executable)} -m axor_wrap.cli hook claude-code"
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [
        {"hooks": [{"type": "command", "command": old, "timeout": 30}]},
        {"hooks": [{"type": "command", "command": "notify-send done"}]}]}}))
    assert install.hooks_stale("claude-code", tmp_path, user=True)
    standard = {"id": "c", "agent": "claude-code", "name": "default", "standard": True,
                "dir": str(tmp_path / ".claude")}
    accounts.install_hooks([standard], missing_only=True)
    data = json.loads(settings.read_text())
    commands = [h["command"] for e in data["hooks"]["Stop"] for h in e["hooks"]]
    assert install.hook_command("claude-code") in commands and old not in commands
    assert "notify-send done" in commands and data["theme"] == "dark"      # the rest is kept
    assert not install.hooks_stale("claude-code", tmp_path, user=True)


def test_the_heartbeat_writes_nothing_for_an_agent_never_connected(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    standard = {"id": "c", "agent": "claude-code", "name": "default", "standard": True,
                "dir": str(tmp_path / ".claude")}
    assert accounts.install_hooks([standard], missing_only=True) == []
    assert not (tmp_path / ".claude" / "settings.json").exists()
