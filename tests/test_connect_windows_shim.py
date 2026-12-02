"""On Windows, connecting installs the shim for the agents found: nothing
else lets the phone type into an agent started outside WezTerm."""

from __future__ import annotations

from pathlib import Path

import pytest

from axor_wrap import cli, windows
from axor_wrap.remote import shim

# conftest stubs it for every other test: the real one, taken before that
install_windows_shims = cli._install_windows_shims


def _record(monkeypatch: pytest.MonkeyPatch, *, on_windows: bool) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(windows, "IS_WINDOWS", on_windows)

    def fake_install(agent: str, **_: object) -> dict:
        calls.append(agent)
        if agent == "codex":
            raise FileExistsError("a foreign codex.exe is there")
        return {"shim": Path("bin") / "claude.exe"}

    monkeypatch.setattr(shim, "install", fake_install)
    return calls


def test_connect_on_windows_installs_the_shim_for_each_agent_found(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _record(monkeypatch, on_windows=True)
    install_windows_shims(["claude-code", "codex"])
    out = capsys.readouterr().out
    assert calls == ["claude-code", "codex"]
    assert "claude-code: shim in" in out
    assert "codex: shim not written: a foreign codex.exe is there" in out
    assert "open a new terminal" in out


def test_connect_elsewhere_leaves_the_shim_to_be_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record(monkeypatch, on_windows=False)
    install_windows_shims(["claude-code", "codex"])
    assert calls == []
