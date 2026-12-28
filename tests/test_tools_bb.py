"""`axor-wrap tools connect|check|disconnect bb` against a stand-in bb CLI
(outside-tools §6.2, §10)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.tools import adapter, report, state
from axor_wrap.tools import bb as bb_tool
from tests import tools_machine

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")

THEIRS = [{"id": "gemini", "displayName": "Gemini", "command": "gemini", "args": ["--acp"]}]


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    got = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    monkeypatch.setenv("FAKE_CUSTOM", json.dumps(THEIRS))
    return got


def _agents(machine: tools_machine.Machine) -> list[dict]:
    return json.loads(json.loads(machine.state.read_text())["customAgents"])


def test_connect_adds_the_acp_agent_beside_theirs_the_plugin_and_the_guard(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("bb")
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    agents = _agents(machine)
    assert agents[0] == THEIRS[0]
    assert agents[1] == {"id": "axor", "displayName": "axor", "command": sys.executable,
                         "args": ["-P", "-m", "axor_wrap.cli", "work", "acp"]}
    folder = state.folder() / "bb" / "plugin"
    assert ["plugin", "install", str(folder), "--yes", "--json"] in machine.calls()
    assert json.loads((folder / "axor-command.json").read_text())["command"][0] == sys.executable
    # both agent CLIs are guarded: hooks, the shim; Codex told to trust the new hooks
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    assert (machine.home / ".axor" / "bin" / "codex").exists()
    assert "run /hooks in codex" in said
    # checked through each: threads in new worktrees of a scratch project, deleted after
    spawns = [c for c in machine.calls() if c[:2] == ["thread", "spawn"]]
    assert [c[c.index("--provider") + 1] for c in spawns] == ["claude-code", "claude-code", "codex", "codex"]
    assert all(c[c.index("--new-environment") + 1] == "worktree" for c in spawns)
    deleted = json.loads(machine.state.read_text())["deleted"]
    assert "thread-1" in deleted and "project-1" in deleted
    assert "bb · claude-code: passed" in said and "bb · codex: passed" in said
    entry = next(t for t in report.tools() if t["name"] == "bb")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]


def test_connecting_again_replaces_axor_and_disconnect_leaves_theirs(machine) -> None:  # noqa: ANN001
    one = adapter.adapter("bb")
    one.connect(ask=adapter.asker(True), run_check=False)
    one.connect(ask=adapter.asker(True), run_check=False)
    assert [a["id"] for a in _agents(machine)] == ["gemini", "axor"]
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert _agents(machine) == THEIRS
    assert ["plugin", "remove", "bb", "--yes", "--json"] in machine.calls()
    assert not (state.folder() / "bb" / "plugin").exists()
    assert not (machine.home / ".axor" / "bin" / "claude").exists()


def test_a_custom_agents_setting_that_is_not_json_stops_connect(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CUSTOM", "[{not json")
    assert adapter.adapter("bb").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert not any(c[:5] == ["plugin", "config", "provider-acp", "set", "customAgents"] for c in machine.calls())


@pytest.mark.parametrize("where", ["env", "bb"])
def test_an_executable_past_the_shim_is_said_by_name(machine, monkeypatch, tmp_path, where, capsys) -> None:  # noqa: ANN001
    elsewhere = tools_machine.tools_fakes.write_cli(tmp_path / "opt", "claude", "agent_cli")
    one = adapter.adapter("bb")
    one.connect(ask=adapter.asker(True), run_check=False)
    if where == "env":
        monkeypatch.setenv("BB_CLAUDE_CODE_EXECUTABLE", str(elsewhere))
        one = adapter.adapter("bb")
    else:
        one = bb_tool.Bb(environs=lambda: [{"BB_CLAUDE_CODE_EXECUTABLE": str(elsewhere)}])
    why = one.guard_missing("claude-code")
    assert why.startswith("BB_CLAUDE_CODE_EXECUTABLE is set in") and str(elsewhere) in why
    assert ("this shell" if where == "env" else "bb's environment") in why
    found = one.found()
    level, note = one.level(found)
    assert level == "none" and "BB_CLAUDE_CODE_EXECUTABLE" in note
    # pointing at the shim, or naming it bare (bb's PATH has the shim first), is fine
    shim = machine.home / ".axor" / "bin" / "claude"
    for value in (str(shim), "claude"):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("BB_")}
        assert bb_tool.Bb(clean, environs=lambda v=value: [{"BB_CLAUDE_CODE_EXECUTABLE": v}]).override(
            "claude-code") == ""


def test_a_check_with_the_executable_past_the_shim_fails_by_name(machine, monkeypatch, tmp_path, capsys) -> None:  # noqa: ANN001
    elsewhere = tools_machine.tools_fakes.write_cli(tmp_path / "opt", "codex", "agent_cli")
    adapter.adapter("bb").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("BB_CODEX_BRIDGE_APP_SERVER_COMMAND", f"{elsewhere} app-server")
    assert adapter.run_checks("bb", "codex") == 1
    assert "BB_CODEX_BRIDGE_APP_SERVER_COMMAND is set in this shell" in capsys.readouterr().out
    assert not any(c[:2] == ["thread", "spawn"] for c in machine.calls())
    assert state.tool("bb")["checks"]["codex"]["ok"] is False


def test_bb_processes_environment_is_read_from_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    for pid, argv, env in (("10", b"/usr/lib/bb-app/bb\0server\0", b"BB_CLAUDE_CODE_EXECUTABLE=/x/claude\0HOME=/h\0"),
                           ("11", b"/usr/bin/python3\0x.py\0", b"BB_CLAUDE_CODE_EXECUTABLE=/y\0")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "environ").write_bytes(env)
    (proc / "self").mkdir()
    assert bb_tool.bb_environs(proc) == [{"BB_CLAUDE_CODE_EXECUTABLE": "/x/claude"}]
