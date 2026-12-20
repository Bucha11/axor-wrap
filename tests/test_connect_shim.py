"""Connecting installs the shim for the agents found: without it the phone
cannot type into an agent started in an IDE's terminal."""

from __future__ import annotations

from pathlib import Path

import pytest

from axor_wrap import cli
from axor_wrap.remote import shim

# conftest stubs it for every other test: the real one, taken before that
install_shims = cli._install_shims


def test_connect_installs_the_shim_for_each_agent_found(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    def fake_install(agent: str, **_: object) -> dict:
        calls.append(agent)
        if agent == "codex":
            raise FileExistsError("a foreign codex is there")
        if agent == "qwen-code":
            raise PermissionError("the rc file is read-only")
        return {"shim": Path("bin") / "claude", "rc": [Path(".bashrc")]}

    monkeypatch.setattr(shim, "install", fake_install)
    install_shims(["codex", "qwen-code", "claude-code"])
    out = capsys.readouterr().out
    assert calls == ["codex", "qwen-code", "claude-code"]
    assert "codex: shim not written: a foreign codex is there" in out
    assert "qwen-code: shim not written: the rc file is read-only" in out
    assert "claude-code: shim in" in out and "PATH in .bashrc" in out
    assert "open a new terminal" in out


def test_no_agent_no_shim(capsys: pytest.CaptureFixture[str]) -> None:
    install_shims([])
    assert capsys.readouterr().out == ""
