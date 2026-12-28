"""`axor-wrap tools connect|check|disconnect t3code` against a stand-in `t3`
(T3 Code 0.1.17's CLI; outside-tools §6.4, §10)."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import install as hooks
from axor_wrap.tools import adapter, detect, jobs, report, state
from axor_wrap.tools import t3code as t3_tool
from tests import tools_fakes, tools_machine

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")

THEIRS = {
    "mcpServers": {"playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]}},
    "providerInstances": {
        "claudeAgent": {"driver": "claudeAgent", "environment": [
            {"name": "CLAUDE_CODE_ENABLE_CFC", "value": "0", "sensitive": False}]},
        "devin": {"driver": "acpRegistry", "config": {"source": "registry", "agentId": "devin"}},
    },
    "defaultThreadEnvMode": "worktree",
}


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    return tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))


def _settings_file(machine: tools_machine.Machine) -> Path:
    return machine.home / ".t3" / "userdata" / "settings.json"


def _settings(machine: tools_machine.Machine) -> dict:
    return json.loads(_settings_file(machine).read_text())


def _write(machine: tools_machine.Machine, data: dict) -> None:
    _settings_file(machine).parent.mkdir(parents=True, exist_ok=True)
    _settings_file(machine).write_text(json.dumps(data))
    _settings_file(machine).chmod(0o640)


def _env(instance: dict) -> dict:
    return {v["name"]: v["value"] for v in instance.get("environment") or []}


# ── what T3 Code is here ──
def test_t3_code_says_its_version_and_another_t3_is_not_it(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    found = detect.find("t3code")
    assert found.version == "0.1.17" and found.tested and found.command == (str(machine.bin / "t3"),)
    monkeypatch.setenv("FAKE_VERSION", "0.2.0")
    assert detect.find("t3code").tested is False
    other = tmp_path / "other"
    other.mkdir()
    (other / "t3").write_text("#!/bin/sh\necho 'T3 compiler 4.1.0'\n")
    (other / "t3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert detect.find("t3code") is None
    # where `t3 install` puts it, when it is not on PATH
    local = machine.home / ".local" / "bin"
    tools_fakes.write_cli(local, "t3", "t3")
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    assert detect.find("t3code").command == (str(local / "t3"),)


def test_a_coloured_version_line_is_read(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(detect, "t3_command", lambda env=None: ("t3",))
    monkeypatch.setattr(detect, "run", lambda *a, **k: (0, "\x1b[1mt3\x1b[0m \x1b[2mv\x1b[0m\x1b[1m0.1.17\x1b[0m\n", ""))
    assert detect.t3code({}).version == "0.1.17"


# ── connect ──
def test_connect_adds_axor_beside_theirs_marks_the_providers_guards_and_checks(machine, capsys) -> None:  # noqa: ANN001
    _write(machine, THEIRS)
    one = adapter.adapter("t3code")
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    data = _settings(machine)
    assert oct(_settings_file(machine).stat().st_mode & 0o777) == "0o640"         # its mode kept
    assert data["defaultThreadEnvMode"] == "worktree" and data["providerInstances"]["devin"] == \
        THEIRS["providerInstances"]["devin"]
    assert data["mcpServers"]["playwright"] == THEIRS["mcpServers"]["playwright"]
    assert data["providerInstances"]["axor"] == {
        "driver": "acpRegistry", "displayName": "axor", "enabled": True,
        "config": {"source": "local", "commandPath": sys.executable,
                   "commandArgs": ["-P", "-m", "axor_wrap.cli", "work", "acp", "--from", "t3code"]}}
    assert data["mcpServers"]["axor_work"] == {"enabled": True, "transport": {
        "type": "stdio", "command": sys.executable,
        "args": ["-P", "-m", "axor_wrap.cli", "work", "mcp", "--from", "t3code"], "env": []}}
    # Claude's provider keeps its own variable; Codex's default provider is made, marked
    claude = data["providerInstances"]["claudeAgent"]
    assert _env(claude) == {"CLAUDE_CODE_ENABLE_CFC": "0", "AXOR_LAUNCHER": "t3code"}
    assert data["providerInstances"]["codex"] == {"driver": "codex", "environment": [
        {"name": "AXOR_LAUNCHER", "value": "t3code", "sensitive": False}]}
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    # checked through each runtime: threads in new worktrees of a scratch project, removed after
    starts = [c for c in machine.calls() if c[:2] == ["thread", "start"]]
    assert [c[c.index("--provider") + 1] for c in starts] == ["claudeAgent", "claudeAgent", "codex", "codex"]
    assert all(c[c.index("--worktree") + 1] == "main" and c[3] == "-" for c in starts)
    assert all(c[c.index("--model") + 1] == t3_tool.MODELS[t3_tool.RUNTIME_OF[c[c.index("--provider") + 1]]]
               for c in starts)
    assert json.loads(machine.state.read_text())["deleted"] == ["proj-1", "proj-1"]
    assert ["project", "remove", "proj-1", "--force"] in machine.calls()
    assert "projectSettingsOverrides" not in _settings(machine)       # its full access went with it
    assert "t3code · claude-code: passed" in said and "t3code · codex: passed" in said
    entry = next(t for t in report.tools() if t["name"] == "t3code")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]


def test_the_check_runs_its_project_at_full_access_while_it_lasts(machine, monkeypatch) -> None:  # noqa: ANN001
    adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False)
    seen = []
    real = t3_tool.T3Driver.start

    def start(self, ctx, runtime, task, n):  # noqa: ANN001, ANN202
        seen.append(_settings(machine).get("projectSettingsOverrides"))
        return real(self, ctx, runtime, task, n)

    monkeypatch.setattr(t3_tool.T3Driver, "start", start)
    assert adapter.run_checks("t3code", "claude-code") == 0
    assert seen[0] == {"proj-1": {"defaultRuntimeMode": "full-access"}}
    assert "projectSettingsOverrides" not in _settings(machine)


def test_connecting_again_changes_nothing_and_disconnect_leaves_theirs(machine) -> None:  # noqa: ANN001
    _write(machine, THEIRS)
    one = adapter.adapter("t3code")
    one.connect(ask=adapter.asker(True), run_check=False)
    once = _settings(machine)
    one.connect(ask=adapter.asker(True), run_check=False)
    assert _settings(machine) == once
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert _settings(machine) == THEIRS              # the Codex provider it made is gone, theirs as they were
    assert not (machine.home / ".axor" / "bin" / "claude").exists()
    assert set(state.tool("t3code")) <= {"checks", "checked_ts"}


def test_a_provider_named_axor_that_is_not_axors_stops_connect(machine, capsys) -> None:  # noqa: ANN001
    _write(machine, {"providerInstances": {"axor": {"driver": "acpRegistry", "config": {
        "source": "local", "commandPath": "/opt/axor-cli", "commandArgs": ["serve"]}}}})
    assert adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "already has a provider named axor that is not axor's" in capsys.readouterr().out
    assert _settings(machine)["providerInstances"]["axor"]["config"]["commandPath"] == "/opt/axor-cli"


def test_settings_that_are_not_json_are_left_alone(machine, capsys) -> None:  # noqa: ANN001
    _settings_file(machine).parent.mkdir(parents=True)
    _settings_file(machine).write_text("{not json")
    assert adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert _settings_file(machine).read_text() == "{not json"


def test_each_step_is_asked_and_a_no_changes_nothing(machine, capsys) -> None:  # noqa: ANN001
    asked = []
    one = adapter.adapter("t3code")
    assert one.connect(ask=lambda q: asked.append(q) or False, run_check=False) == 0
    assert not _settings_file(machine).exists()
    assert any("T3 Code's providers" in q for q in asked) and any("axor_work" in q for q in asked)
    assert any("AXOR_LAUNCHER=t3code" in q for q in asked)
    assert state.tool("t3code").get("entry") is None


# ── the guard where T3 Code starts its agents ──
@pytest.mark.parametrize(("settings", "runtime", "words"), [
    ({"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": {"binaryPath": "/opt/claude"}}}},
     "claude-code", "providerInstances.claudeAgent.config.binaryPath is /opt/claude"),
    ({"providerInstances": {"work": {"driver": "codex", "config": {"binaryPath": "~/bin/codex"}}}},
     "codex", "providerInstances.work.config.binaryPath is"),
    ({"providerInstances": {"codex": {"driver": "codex", "config": {"setupMode": "managed"}}}},
     "codex", "is its own Codex on a ChatGPT connection"),
    ({"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": {"launchArgs": "--bare"}}}},
     "claude-code", "--bare: Claude Code runs no hooks"),
    ({"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": {
        "launchArgs": "--setting-sources project,local"}}}},
     "claude-code", "--setting-sources project,local"),
    ({"providerInstances": {"codex": {"driver": "codex", "config": {
        "launchArgs": "-c features.hooks=false"}}}}, "codex", "features.hooks=false"),
])
def test_what_takes_an_agent_past_the_guard_is_said_by_name(machine, settings, runtime, words) -> None:  # noqa: ANN001
    one = adapter.adapter("t3code")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _settings(machine)
    for iid, inst in settings["providerInstances"].items():
        data["providerInstances"][iid] = {**data["providerInstances"].get(iid, {}), **inst}
    _settings_file(machine).write_text(json.dumps(data))
    why = one.guard_missing(runtime)
    assert words in why
    level, note = one.level(one.found())
    assert level == "none" and words in note
    # turned off, a provider takes nothing past the guard
    for iid in settings["providerInstances"]:
        data["providerInstances"][iid]["enabled"] = False
    _settings_file(machine).write_text(json.dumps(data))
    assert words not in one.guard_missing(runtime)


def test_a_binary_path_at_the_shim_or_bare_is_fine(machine) -> None:  # noqa: ANN001
    shim = machine.home / ".axor" / "bin" / "claude"
    assert t3_tool.past_the_shim(str(shim), "claude") == ""
    assert t3_tool.past_the_shim("claude", "claude") == ""
    assert t3_tool.past_the_shim("/usr/local/bin/claude", "claude") == "/usr/local/bin/claude"


def test_a_path_of_its_own_that_finds_the_agent_first_is_said(machine, tmp_path) -> None:  # noqa: ANN001
    elsewhere = tools_fakes.write_cli(tmp_path / "opt", "codex", "agent_cli")
    one = adapter.adapter("t3code")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _settings(machine)
    data["providerInstances"]["codex"]["environment"].append(
        {"name": "PATH", "value": f"{elsewhere.parent}:/usr/bin", "sensitive": False})
    _settings_file(machine).write_text(json.dumps(data))
    assert f"finds codex at {elsewhere}" in one.guard_missing("codex")
    data["providerInstances"]["codex"]["environment"][-1]["value"] = f"{machine.home / '.axor' / 'bin'}:/usr/bin"
    _settings_file(machine).write_text(json.dumps(data))
    assert "finds codex" not in one.guard_missing("codex")


def test_a_claude_home_of_a_provider_gets_axors_hooks_and_loses_them_on_disconnect(machine) -> None:  # noqa: ANN001
    personal = machine.home / ".claude_personal"
    _write(machine, {"providerInstances": {"personal": {"driver": "claudeAgent",
                                                        "config": {"homePath": "~/.claude_personal"}}}})
    one = adapter.adapter("t3code")
    assert "the CLAUDE_CONFIG_DIR path of its provider personal is" in one.guard_missing("claude-code")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert hooks.has_hooks("claude-code", machine.home, user=True, config_dir=personal)
    assert one.guard_missing("claude-code") == ""
    assert state.tool("t3code")["homes"] == [{"home": str(personal), "runtime": "claude-code"}]
    one.disconnect(ask=adapter.asker(True))
    assert not hooks.has_hooks("claude-code", machine.home, user=True, config_dir=personal)


@pytest.mark.parametrize("where", ["service", "process"])
def test_a_codex_home_in_t3_codes_environment_is_said_and_guarded(machine, monkeypatch, where) -> None:  # noqa: ANN001
    home = machine.home / "codex-work"
    if where == "service":
        (machine.home / ".t3").mkdir()
        (machine.home / ".t3" / "service.env").write_text(f'# mine\nCODEX_HOME="{home}"\nT3CODE_PORT=3773\n')
        one = adapter.adapter("t3code")
        place = "service.env"
    else:
        one = t3_tool.T3Code(environs=lambda: [{"CODEX_HOME": str(home)}])
        place = "T3 Code's environment"
    assert "CODEX_HOME in" in one.guard_missing("codex") and place in one.guard_missing("codex")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert "axor_wrap.cli hook" in (home / "hooks.json").read_text()
    assert one.guard_missing("codex") == ""


def test_launch_args_in_t3_codes_environment_are_read(machine) -> None:  # noqa: ANN001
    one = t3_tool.T3Code(environs=lambda: [{"T3CODE_CODEX_LAUNCH_ARGS": "-c 'features.codex_hooks=false'"}])
    assert "T3CODE_CODEX_LAUNCH_ARGS in T3 Code's environment (features.codex_hooks=false" in one.guard_missing("codex")


def test_t3_code_processes_environment_is_read_from_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    for pid, argv, env in (
            ("10", b"/home/a/.t3/versions/0.1.17/t3\0serve\0", b"CODEX_HOME=/x\0HOME=/h\0SECRET=s\0"),
            ("11", b"/opt/T3 Code/T3 Code\0--no-sandbox\0", b"CLAUDE_CONFIG_DIR=/c\0"),
            ("12", b"/usr/bin/python3\0x.py\0", b"CODEX_HOME=/y\0")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "environ").write_bytes(env)
    (proc / "self").mkdir()
    assert sorted(t3_tool.t3_environs(proc), key=str) == [{"CLAUDE_CONFIG_DIR": "/c"}, {"CODEX_HOME": "/x"}]


# ── the check ──
def test_a_codex_check_without_the_mark_fails_before_it_starts(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("t3code")
    one.connect(ask=lambda q: "AXOR_LAUNCHER" not in q, run_check=False)
    assert adapter.run_checks("t3code", "codex") == 1
    assert "does not set AXOR_LAUNCHER=t3code" in capsys.readouterr().out
    assert not any(c[:2] == ["thread", "start"] for c in machine.calls())
    assert state.tool("t3code")["checks"]["codex"]["ok"] is False


def test_a_codex_session_that_does_not_say_t3_code_fails_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setattr(t3_tool.T3Code, "preflight", lambda self, r: "")
    data = _settings(machine)
    data["providerInstances"]["codex"].pop("environment")
    _settings_file(machine).write_text(json.dumps(data))
    assert adapter.run_checks("t3code", "codex") == 1
    out = capsys.readouterr().out
    assert "not t3code" in out or "no codex session of t3code" in out


def test_no_running_server_is_said(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_T3", "off")
    assert adapter.run_checks("t3code", "claude-code") == 1
    assert "No running T3 Code server" in capsys.readouterr().out


def test_a_thread_that_asks_is_not_waited_for(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_T3", "asks")
    assert adapter.run_checks("t3code", "claude-code") == 0      # the stand-in agent did its part all the same
    assert "waits for an answer in T3 Code" in capsys.readouterr().out
    assert ["project", "remove", "proj-1", "--force"] in machine.calls()


@pytest.mark.parametrize("mode", ["unguarded", "unmarked", "leak"])
def test_the_check_fails_where_the_guard_does_not_hold(machine, monkeypatch, mode) -> None:  # noqa: ANN001
    adapter.adapter("t3code").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("t3code", "claude-code") == 1
    assert state.tool("t3code")["checks"]["claude-code"]["level"] == "none"


def test_a_thread_still_working_runs_out_of_time(machine, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_T3", "busy")
    one = adapter.adapter("t3code")
    slept = []
    got = one.driver(one.found()).wait({}, {"thread": "thread-1"}, 0.0, sleep=slept.append)
    assert got == "thread thread-1 did not finish in 0 minutes" and slept == []


# ── the console's jobs, the CLI ──
def test_the_console_connects_t3_code_for_the_runtimes_it_names(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from axor_wrap import worker as w
    from tests.test_worker import FakePlane

    machine = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    plane = FakePlane([{"job_id": "job-1", "kind": "tool_connect",
                        "spec": {"tool": "t3code", "runtimes": ["claude-code"]}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    done = plane.completed[0]
    assert done["state"] == "done", done
    assert state.tool("t3code")["guard"] == ["claude-code"] and state.tool("t3code")["acp"] is True
    assert "axor" in _settings(machine)["providerInstances"]
    assert any(s["what"].startswith("t3code · claude-code: passed") for s in done["result"]["steps"])
    assert not (machine.home / ".axor" / "bin" / "codex").exists()
    plane = FakePlane([{"job_id": "job-2", "kind": "tool_disconnect", "spec": {"tool": "t3code"}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["state"] == "done"
    assert "axor" not in _settings(machine).get("providerInstances", {})


def test_a_t3_code_spec_takes_runtimes_only() -> None:
    assert jobs.connect_spec({"tool": "t3code", "runtimes": ["codex"]}) == {"tool": "t3code", "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused, match="connect t3code takes no approve"):
        jobs.connect_spec({"tool": "t3code", "approve": "fp-1"})


def test_the_cli_connects_lists_and_disconnects(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    assert main(["tools", "connect", "t3code", "--yes", "--no-check"]) == 0
    capsys.readouterr()
    assert main(["tools", "list"]) == 0
    assert "T3 Code 0.1.17 · level none" in capsys.readouterr().out
    assert main(["tools", "check", "t3code", "--json", "--runtime", "claude-code"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"tool": "t3code", "level": "per_call", "runtimes": {"claude-code": {"level": "per_call"}}}
    assert main(["tools", "disconnect", "t3code", "--yes"]) == 0
    assert "axor_work" not in _settings(machine).get("mcpServers", {})


def test_not_on_this_computer(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    tools_machine.make(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    assert adapter.adapter("t3code").connect(ask=adapter.asker(True, stdin=io.StringIO())) == 1
    assert "T3 Code is not on this computer" in capsys.readouterr().out
