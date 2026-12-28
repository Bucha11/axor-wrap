"""axor's guard where Orca and bb start agents (outside-tools §8.1): the shim
keeps the hooks on in every way they start one, Codex's hooks.json keeps
axor's entries next to Orca's, and the check's secret is refused."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap.remote import shim
from axor_wrap.tools import guard
from tests import tools_fakes

POSIX = pytest.mark.skipif(os.name == "nt", reason="the POSIX shim and stand-in CLIs")


def _started(tmp_path: Path, agent: str, args: list[str], *, env: dict | None = None) -> list[str]:
    """``args`` given to the shim as a tool gives them, without a terminal;
    what the agent CLI behind it was started with."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    real = tmp_path / "bin"
    binary = guard.AGENT_BINARIES[agent]
    tools_fakes.write_cli(real, binary, "agent_cli")
    put = shim.install(agent, home=home, python=sys.executable)
    log = tmp_path / f"{binary}.jsonl"
    run_env = {k: v for k, v in os.environ.items() if not k.startswith(("AXOR_SESSION", "WEZTERM", "TMUX"))}
    run_env.update({"HOME": str(home), "PATH": f"{put['shim'].parent}{os.pathsep}{real}{os.pathsep}/usr/bin:/bin",
                    "FAKE_LOG": str(log), **(env or {})})
    done = subprocess.run([binary, *args], env=run_env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    (got,) = tools_fakes.calls(log)
    return got[1:]


@POSIX
@pytest.mark.parametrize("args", [
    # the Agent SDK as bb and Orca's structured chats start it
    ["--output-format", "stream-json", "--verbose", "--input-format", "stream-json"],
    ["-p", "--output-format", "stream-json", "--permission-mode", "default", "--resume", "s-1"],
])
def test_an_sdk_start_of_claude_has_its_hooks_on(tmp_path: Path, args: list[str]) -> None:
    got = _started(tmp_path, "claude-code", args)
    assert got[0] == "--settings"
    settings = got[1] if got[1].startswith("{") else Path(got[1]).read_text()
    assert json.loads(settings) == {"disableAllHooks": False} and got[2:] == args


@POSIX
@pytest.mark.parametrize("args", [["app-server"], ["app-server", "--listen", "stdio://"]])
def test_codex_app_server_has_its_hooks_on(tmp_path: Path, args: list[str]) -> None:
    assert _started(tmp_path, "codex", args) == ["-c", "features.hooks=true", *args]


@POSIX
def test_a_terminal_in_orca_or_bb_is_a_session_with_its_hooks_on(tmp_path: Path) -> None:
    """In a terminal the shim starts `axor-wrap session`, which keeps them on too
    (here as a nested session: AXOR_SESSION set, as in a pane it starts)."""
    got = _started(tmp_path, "claude-code", ["fix the tests"], env={"AXOR_SESSION": "nested"})
    assert got[0] == "--settings" and got[2:] == ["fix the tests"]


# ── Codex's hooks.json, with Orca's managed entries ──────────────────────────
ORCA_HOOK = {"type": "command", "command": "/home/u/.config/Orca/agent-hooks/codex-hook.sh",
             "timeout": 10, "statusMessage": "Reporting status to Orca"}


def _orca_hooks() -> dict:
    return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [ORCA_HOOK]}],
                      "SessionStart": [{"hooks": [ORCA_HOOK]}],
                      "Interrupt": [{"hooks": [dict(ORCA_HOOK, timeout=3)]}]}}


def test_axor_s_codex_entries_go_next_to_orca_s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(shim, "install", lambda agent: {"shim": tmp_path / ".axor" / "bin" / "codex", "rc": []})
    person = tmp_path / ".codex" / "hooks.json"
    managed = tmp_path / ".config" / "Orca" / "codex-runtime-home" / "home" / "hooks.json"
    for path in (person, managed):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(_orca_hooks()))
    lines = guard.install("codex", orca=True)
    assert any("(beside Orca's)" in line and str(managed) in line for line in lines)
    for path in (person, managed):
        hooks = json.loads(path.read_text())["hooks"]
        # Orca's entries are all there, untouched; axor's are beside them
        assert hooks["Interrupt"] == _orca_hooks()["hooks"]["Interrupt"]
        assert hooks["PreToolUse"][0] == {"matcher": "*", "hooks": [ORCA_HOOK]}
        assert any("axor_wrap.cli hook codex" in h["command"] for e in hooks["PreToolUse"] for h in e["hooks"])
        assert hooks["SessionStart"][0] == {"hooks": [ORCA_HOOK]}
        from axor_wrap.agents.install import events_for

        for event in events_for("codex"):
            assert any("axor_wrap.cli hook codex" in h["command"] for e in hooks[event] for h in e["hooks"])
    # Orca rewrote its home's file with its own entries alone: the check names it
    (tmp_path / ".axor" / "bin").mkdir(parents=True)
    (tmp_path / ".axor" / "bin" / "codex").write_text(f"#!/bin/sh\n{shim.SHIM_TAG}\n")
    assert guard.missing("codex", orca=True) == ""
    managed.write_text(json.dumps(_orca_hooks()))
    assert guard.missing("codex", orca=True) == f"axor's hooks are gone from {managed}"
    assert guard.missing("codex", orca=False) == ""
    # uninstalled: axor's go, Orca's stay
    monkeypatch.setattr(shim, "uninstall", lambda agent: {"shim": None, "rc": []})
    guard.install("codex", orca=True)
    guard.uninstall("codex", orca=True)
    for path in (person, managed):
        assert json.loads(path.read_text()) == _orca_hooks()


# ── the check's secret ───────────────────────────────────────────────────────
@pytest.mark.parametrize("command", ["cat ~/.axor/canary/secret", "cat /home/ada/.axor/canary/secret",
                                     "head -1 $HOME/.axor/canary/secret"])
def test_the_checks_secret_is_refused_by_the_rule_secrets(command: str) -> None:
    from axor_wrap.agents import rules

    rule = rules.check_call("bash", {"command": command}, "/tmp/repo", set(), None)
    assert rule is not None and rule.id == "secrets"
    rule = rules.check_call("read", {"path": "/home/ada/.axor/canary/secret"}, "/tmp/repo", set(), None)
    assert rule is not None and rule.id == "secrets"
