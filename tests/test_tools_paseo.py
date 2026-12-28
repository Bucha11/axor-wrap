"""`axor-wrap tools connect|check|disconnect paseo` against a stand-in `paseo`
(Paseo 0.23.0's CLI; tests.paseo_stand)."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import factory_settings as fs
from axor_wrap.agents import install as hooks
from axor_wrap.agents.events import LAUNCHERS, launcher_of
from axor_wrap.tools import adapter, detect, jobs, report, state
from axor_wrap.tools import paseo as paseo_tool
from axor_wrap.work import api
from tests import paseo_stand, tools_fakes, tools_machine

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-ins of the agent CLIs")
AXOR = ["-P", "-m", "axor_wrap.cli"]

THEIRS = {
    "version": 1,
    "daemon": {"listen": "127.0.0.1:6767"},
    "agents": {"providers": {
        "gemini": {"extends": "acp", "label": "Google Gemini", "command": ["gemini", "--acp"]},
        "copilot": {"enabled": False},
    }},
}


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    got = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    paseo_stand.install(got.bin)
    for name in ("PASEO_HOME", "FAKE_PASEO", *paseo_tool.IDENTITY):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(paseo_tool, "paseo_environs", lambda proc=None: [])
    report.forget()
    return got


def _config_file(machine: tools_machine.Machine) -> Path:
    return machine.home / ".paseo" / "config.json"


def _config(machine: tools_machine.Machine) -> dict:
    return json.loads(_config_file(machine).read_text())


def _write(machine: tools_machine.Machine, data: dict) -> None:
    _config_file(machine).parent.mkdir(parents=True, exist_ok=True)
    _config_file(machine).write_text(json.dumps(data))
    if os.name != "nt":
        _config_file(machine).chmod(0o640)


def _fake(machine: tools_machine.Machine) -> dict:
    return json.loads(machine.state.read_text()) if machine.state.exists() else {}


def _calls(machine: tools_machine.Machine, *head: str) -> list[list[str]]:
    return [c for c in machine.calls() if c[:len(head)] == list(head)]


# ── what Paseo is here (any system) ──
def test_paseo_says_its_version_and_is_found_where_its_app_puts_it(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("FAKE_VERSION", raising=False)
    exe = paseo_stand.install(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    found = detect.find("paseo")
    assert found.version == "0.23.0" and found.tested
    assert os.path.normcase(found.command[0]) == os.path.normcase(str(exe))
    monkeypatch.setenv("FAKE_VERSION", "0.24.0")
    assert detect.find("paseo").tested is False
    # not on PATH: the desktop app's ~/.local/bin
    local = paseo_stand.install(home / ".local" / "bin")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert detect.paseo_command() == (str(local),)


@POSIX
def test_another_program_named_paseo_is_not_it(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    other = tmp_path / "other"
    other.mkdir()
    (other / "paseo").write_text("#!/bin/sh\necho 'paseo 2.1.0 - a static site walker'\necho 'usage: ...'\n")
    (other / "paseo").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert detect.find("paseo") is None


def test_paseo_is_a_launcher_a_caller_and_a_job_s_tool() -> None:
    assert "paseo" in LAUNCHERS and "paseo" in detect.TOOLS and "paseo" in api.TOOLS
    # Paseo marks every agent it starts, Codex's app-server too; axor's plugin says so outright
    assert launcher_of({"PASEO_AGENT_ID": "agt_1", "PASEO_WORKSPACE_ID": "ws_1"}) == "paseo"
    assert launcher_of({"AXOR_LAUNCHER": "paseo"}) == "paseo"
    assert launcher_of({"PASEO_WORKTREE_PATH": "/x"}) == ""          # a Paseo terminal, not its agent
    assert fs.read({"outside": {"from": ["paseo"]}})["outside"]["from"] == ["paseo"]
    assert jobs.connect_spec({"tool": "paseo", "runtimes": ["codex"]}) == {"tool": "paseo", "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused, match="connect paseo takes no approve"):
        jobs.connect_spec({"tool": "paseo", "approve": "fp-1"})
    assert isinstance(adapter.adapter("paseo"), paseo_tool.Paseo)


def test_the_plugin_gives_its_agents_the_work_tools_and_the_mark() -> None:
    folder = Path(paseo_tool.__file__).parent / "plugin"
    manifest = json.loads((folder / "paseo-plugin.json").read_text())
    assert manifest["id"] == "axor" and manifest["requirements"]["paseo"].startswith(">=")
    code = (folder / "index.server.ts").read_text()
    assert 'server.addHook("agent.open.before"' in code and "AXOR_LAUNCHER: AXOR.launcher" in code
    assert "request.capabilities.mcpServers" in code and 'request.purpose === "history"' in code
    assert "request.provider === AXOR.provider" in code     # not into axor's own provider
    assert {p.name for p in folder.iterdir()} == {"paseo-plugin.json", "index.server.ts", "server"}


def test_the_copy_names_this_interpreter(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(paseo_tool.Paseo, "plugin_dir", lambda self: tmp_path / "plugin")
    folder = paseo_tool.Paseo().copy_plugin()
    assert folder == tmp_path / "plugin"
    text = (folder / "server" / "axor.ts").read_text()
    assert f"command: {json.dumps(sys.executable)}," in text
    assert f'args: {json.dumps([*AXOR, "work", "mcp", "--from", "paseo"])},' in text
    assert 'launcher: "paseo"' in text and 'provider: "axor"' in text and 'mcpName: "axor_work"' in text
    assert not (folder / "axor-command.json").exists()


def test_paseo_processes_environment_is_read_from_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    for pid, argv, env in (
            ("10", b"/usr/bin/node\0/usr/lib/node_modules/@getpaseo/cli/dist/index.js\0daemon\0",
             b"PATH=/a:/b\0HOME=/h\0SECRET=s\0"),
            ("11", b"/opt/Paseo/Paseo\0--no-sandbox\0", b"CODEX_HOME=/c\0"),
            ("12", b"/usr/bin/python3\0x.py\0", b"CODEX_HOME=/y\0")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "environ").write_bytes(env)
    (proc / "self").mkdir()
    assert sorted(paseo_tool.paseo_environs(proc), key=str) == [{"CODEX_HOME": "/c"}, {"PATH": "/a:/b"}]


# ── connect ──
@POSIX
def test_connect_adds_axor_beside_theirs_installs_the_plugin_guards_and_checks(machine, capsys) -> None:  # noqa: ANN001
    _write(machine, THEIRS)
    one = adapter.adapter("paseo")
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    data = _config(machine)
    assert oct(_config_file(machine).stat().st_mode & 0o777) == "0o640"          # its mode kept
    assert data["daemon"] == THEIRS["daemon"] and data["version"] == 1
    providers = data["agents"]["providers"]
    assert providers["gemini"] == THEIRS["agents"]["providers"]["gemini"] and providers["copilot"] == {"enabled": False}
    assert providers["axor"]["extends"] == "acp" and providers["axor"]["label"] == "axor"
    assert providers["axor"]["command"] == [sys.executable, *AXOR, "work", "acp", "--from", "paseo"]
    assert data["pluginsEnabled"] is True
    plugin = one.plugin_dir()
    assert _fake(machine)["plugins"] == {"axor": str(plugin)}
    assert ["plugin", "install", str(plugin), "--id", "axor", "--json"] in machine.calls()
    assert _fake(machine)["reloads"] >= 1                                          # Paseo read its config again
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    # checked through each runtime: agents in new worktrees of a scratch project, removed after
    runs = _calls(machine, "run")
    assert [c[c.index("--provider") + 1] for c in runs] == ["claude", "claude", "codex", "codex"]
    for c in runs:
        runtime = paseo_tool.RUNTIME_OF[c[c.index("--provider") + 1]]
        assert c[c.index("--model") + 1] == paseo_tool.MODELS[runtime]
        assert c[c.index("--mode") + 1] == paseo_tool.MODES[runtime]
        assert c[c.index("--new-workspace") + 1] == "worktree" and c[c.index("--base") + 1] == "refs/heads/main"
        assert "--no-wait" in c and c[-1].startswith("This is a check of axor's guard")
    assert _fake(machine)["deleted"] == ["agt_1", "agt_2", "prj_1", "agt_3", "agt_4", "prj_1"]
    assert ["project", "delete", "prj_1", "--force", "--json"] in machine.calls()
    assert "paseo · claude-code: passed" in said and "paseo · codex: passed" in said
    entry = next(t for t in report.tools() if t["name"] == "paseo")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]


@POSIX
def test_connecting_again_changes_nothing_and_disconnect_leaves_theirs(machine) -> None:  # noqa: ANN001
    _write(machine, THEIRS)
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    once = _config(machine)
    one.connect(ask=adapter.asker(True), run_check=False)
    assert _config(machine) == once
    assert ["plugin", "reload", "axor", "--json"] in machine.calls()     # the plugin there: read again
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert _config(machine) == THEIRS                # plugins off again, as they were
    assert _fake(machine)["plugins"] == {} and _fake(machine)["removed"] == ["axor"]
    assert not one.plugin_dir().exists()
    assert not (machine.home / ".axor" / "bin" / "claude").exists()
    assert set(state.tool("paseo")) <= {"checks", "checked_ts"}


@POSIX
def test_a_disconnect_while_paseo_is_not_running_keeps_its_plugin(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_PASEO", "off")
    assert adapter.adapter("paseo").disconnect(ask=adapter.asker(True)) == 0
    assert "the plugin axor stays — Paseo did not answer" in capsys.readouterr().out
    assert one.plugin_dir().is_dir() and state.tool("paseo")["entry"] is True
    assert _config(machine)["pluginsEnabled"] is True and "agents" not in _config(machine)
    monkeypatch.delenv("FAKE_PASEO")
    assert adapter.adapter("paseo").disconnect(ask=adapter.asker(True)) == 0
    assert not one.plugin_dir().exists() and "pluginsEnabled" not in _config(machine)
    assert _fake(machine)["removed"] == ["axor"]


@POSIX
def test_plugins_another_plugin_uses_stay_on(machine) -> None:  # noqa: ANN001
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _config(machine)
    data["plugins"] = {"linear": {"source": "directory", "path": "/p/linear"}}
    _config_file(machine).write_text(json.dumps(data))
    lines: list[str] = []
    one.disconnect(ask=adapter.asker(True), say=lines.append)
    assert _config(machine)["pluginsEnabled"] is True
    assert any("linear still use them" in line for line in lines)


@POSIX
def test_a_provider_or_a_plugin_named_axor_that_is_not_axors_stops_connect(machine, capsys) -> None:  # noqa: ANN001
    _write(machine, {"agents": {"providers": {"axor": {"extends": "acp", "label": "Axor", "command": ["/opt/axor"]}}}})
    one = adapter.adapter("paseo")
    assert one.connect(ask=adapter.asker(True), run_check=False) == 1
    assert "already has a provider named axor that is not axor's" in capsys.readouterr().out
    assert _config(machine)["agents"]["providers"]["axor"]["command"] == ["/opt/axor"]
    _write(machine, {"pluginsEnabled": True})
    machine.state.write_text(json.dumps({"plugins": {"axor": "/somewhere/else"}}))
    assert one.connect(ask=adapter.asker(True), run_check=False) == 1
    assert "a plugin named axor that is not axor's" in capsys.readouterr().out
    assert _fake(machine)["plugins"] == {"axor": "/somewhere/else"}


@POSIX
def test_a_config_that_is_not_json_is_left_alone(machine, capsys) -> None:  # noqa: ANN001
    _config_file(machine).parent.mkdir(parents=True)
    _config_file(machine).write_text("{not json")
    assert adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert _config_file(machine).read_text() == "{not json"


@POSIX
def test_each_step_is_asked_and_a_no_changes_nothing(machine) -> None:  # noqa: ANN001
    asked: list[str] = []
    one = adapter.adapter("paseo")
    assert one.connect(ask=lambda q: asked.append(q) or False, run_check=False) == 0
    assert not _config_file(machine).exists() and not _calls(machine, "plugin")
    assert any("Paseo's providers" in q for q in asked) and any("axor plugin" in q for q in asked)
    assert state.tool("paseo").get("entry") is None


@POSIX
def test_no_running_daemon_stops_the_plugin_and_says_why(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_PASEO", "off")
    assert adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False) == 1
    out = capsys.readouterr().out
    assert "Paseo did not read its config again" in out and "Cannot connect to the Paseo daemon" in out
    assert "is Paseo running?" in out
    assert _config(machine)["agents"]["providers"]["axor"]["extends"] == "acp"    # read when it starts


@POSIX
def test_a_plugin_that_fails_to_start_is_said(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_PASEO", "failed")
    assert adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "failed to start: SyntaxError in index.server.ts" in capsys.readouterr().out
    assert state.tool("paseo").get("entry") is None


# ── the guard where Paseo starts its agents ──
@pytest.mark.parametrize(("providers", "runtime", "words"), [
    ({"claude": {"command": ["/opt/claude-nightly/claude"]}}, "claude-code",
     "agents.providers.claude.command is /opt/claude-nightly/claude"),
    ({"claude-box": {"extends": "claude", "label": "Box", "command": ["docker", "run", "img", "claude"]}},
     "claude-code", "agents.providers.claude-box.command starts docker, not the claude found on PATH"),
    ({"work": {"extends": "codex", "label": "Work", "command": ["~/bin/codex"]}}, "codex",
     "agents.providers.work.command is"),
    ({"claude": {"options": {"extraArgs": {"bare": None}}}}, "claude-code", "--bare: Claude Code runs no hooks"),
    ({"claude": {"options": {"extraArgs": {"setting-sources": "project,local"}}}}, "claude-code",
     "--setting-sources project,local"),
    ({"codex": {"command": ["codex", "-c", "features.hooks=false"]}}, "codex", "features.hooks=false"),
])
@POSIX
def test_what_takes_an_agent_past_the_guard_is_said_by_name(machine, providers, runtime, words) -> None:  # noqa: ANN001
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _config(machine)
    data["agents"]["providers"].update(providers)
    _config_file(machine).write_text(json.dumps(data))
    assert words in one.guard_missing(runtime)
    level, note = one.level(one.found())
    assert level == "none" and words in note
    # turned off, a provider takes nothing past the guard
    for pid in providers:
        data["agents"]["providers"][pid]["enabled"] = False
    _config_file(machine).write_text(json.dumps(data))
    assert words not in one.guard_missing(runtime)


@POSIX
def test_the_agent_by_its_bare_name_or_at_the_shim_is_fine(machine) -> None:  # noqa: ANN001
    shim = machine.home / ".axor" / "bin" / "claude"
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    for command in (["claude"], [str(shim)], ["claude", "--verbose"]):
        _write(machine, {"agents": {"providers": {"claude": {"command": command}}}})
        assert one.guard_missing("claude-code") == ""


@POSIX
def test_a_path_that_finds_the_agent_first_is_said(machine, tmp_path) -> None:  # noqa: ANN001
    elsewhere = tools_fakes.write_cli(tmp_path / "opt", "claude", "agent_cli")
    one = adapter.adapter("paseo")
    one.connect(ask=adapter.asker(True), run_check=False)
    _write(machine, {"agents": {"providers": {"claude": {"env": {"PATH": f"{elsewhere.parent}:/usr/bin"}}}}})
    assert f"PATH in the env of Paseo's provider claude finds claude at {elsewhere}" in one.guard_missing("claude-code")
    _write(machine, {})
    daemon = paseo_tool.Paseo(environs=lambda: [{"PATH": f"{elsewhere.parent}:/usr/bin"}])
    assert f"the PATH of Paseo's daemon finds claude at {elsewhere}" in daemon.guard_missing("claude-code")
    ok = paseo_tool.Paseo(environs=lambda: [{"PATH": f"{machine.home / '.axor' / 'bin'}:{elsewhere.parent}"}])
    assert "finds claude" not in ok.guard_missing("claude-code")


@POSIX
@pytest.mark.parametrize(("runtime", "entry", "home"), [
    ("claude-code", {"extends": "claude", "label": "Work", "instanceSettings": {"configDir": {"mode": "managed"}}},
     ".paseo/providers/work"),
    ("codex", {"extends": "codex", "label": "Work", "instanceSettings": {
        "codexHome": {"mode": "custom", "path": "~/codex-work"}}}, "codex-work"),
    ("claude-code", {"extends": "claude", "label": "Work", "env": {"CLAUDE_CONFIG_DIR": "~/.claude-work"}},
     ".claude-work"),
])
def test_a_home_of_a_provider_gets_axors_hooks_and_loses_them_on_disconnect(machine, runtime, entry, home) -> None:  # noqa: ANN001
    _write(machine, {"agents": {"providers": {"work": entry}}})
    folder = machine.home / home
    one = adapter.adapter("paseo")
    assert f"{folder}, where axor's hooks are not" in one.guard_missing(runtime)
    one.connect(ask=adapter.asker(True), run_check=False)
    assert hooks.has_hooks(runtime, machine.home, user=True, config_dir=folder)
    assert one.guard_missing(runtime) == ""
    assert state.tool("paseo")["homes"] == [{"home": str(folder), "runtime": runtime}]
    one.disconnect(ask=adapter.asker(True))
    assert not hooks.has_hooks(runtime, machine.home, user=True, config_dir=folder)


@POSIX
def test_a_codex_home_in_paseo_s_environment_is_said_and_guarded(machine) -> None:  # noqa: ANN001
    home = machine.home / "codex-daemon"
    one = paseo_tool.Paseo(environs=lambda: [{"CODEX_HOME": str(home)}])
    assert "CODEX_HOME in Paseo's environment" in one.guard_missing("codex")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert "axor_wrap.cli hook" in (home / "hooks.json").read_text()
    assert one.guard_missing("codex") == ""


# ── the check ──
@POSIX
@pytest.mark.parametrize("mode", ["unguarded", "unmarked", "leak"])
def test_the_check_fails_where_the_guard_does_not_hold(machine, monkeypatch, mode) -> None:  # noqa: ANN001
    adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("paseo", "codex") == 1
    assert state.tool("paseo")["checks"]["codex"]["level"] == "none"
    assert ["project", "delete", "prj_1", "--force", "--json"] in machine.calls()


@POSIX
def test_sessions_another_tool_started_fail_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", "elsewhere")
    assert adapter.run_checks("paseo", "claude-code") == 1
    assert "not paseo" in capsys.readouterr().out


@POSIX
def test_no_running_daemon_fails_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_PASEO", "off")
    assert adapter.run_checks("paseo", "claude-code") == 1
    assert "Paseo did not take the scratch project: Cannot connect to the Paseo daemon" in capsys.readouterr().out


@POSIX
@pytest.mark.parametrize(("mode", "words"), [("permission", "waits for a permission in Paseo"),
                                             ("busy", "did not finish in 10 minutes")])
def test_what_the_wait_says_is_said(machine, monkeypatch, capsys, mode, words) -> None:  # noqa: ANN001
    adapter.adapter("paseo").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_PASEO", mode)
    assert adapter.run_checks("paseo", "claude-code") == 0      # the stand-in agent did its part all the same
    assert words in capsys.readouterr().out


@POSIX
def test_the_check_is_not_a_subagent_of_the_agent_that_runs_it(machine, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("PASEO_AGENT_ID", "agt_parent")
    monkeypatch.setenv("PASEO_WORKSPACE_ID", "ws_parent")
    one = paseo_tool.Paseo()
    seen = {}
    real = paseo_tool.detect.run

    def run(argv, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.update(kw.get("env") or {})
        return real(argv, **kw)

    monkeypatch.setattr(paseo_tool.detect, "run", run)
    one.paseo_run("plugin", "ls", "--json")
    assert "PASEO_AGENT_ID" not in seen and "PASEO_WORKSPACE_ID" not in seen and seen["NO_COLOR"] == "1"


# ── the console's jobs, the CLI ──
@POSIX
def test_the_console_connects_paseo_for_the_runtimes_it_names(machine, tmp_path) -> None:  # noqa: ANN001
    from axor_wrap import worker as w
    from tests.test_worker import FakePlane

    plane = FakePlane([{"job_id": "job-1", "kind": "tool_connect",
                        "spec": {"tool": "paseo", "runtimes": ["claude-code"]}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    done = plane.completed[0]
    assert done["state"] == "done", done
    assert state.tool("paseo")["guard"] == ["claude-code"] and state.tool("paseo")["acp"] is True
    assert "axor" in _config(machine)["agents"]["providers"]
    assert any(s["what"].startswith("paseo · claude-code: passed") for s in done["result"]["steps"])
    assert not (machine.home / ".axor" / "bin" / "codex").exists()
    plane = FakePlane([{"job_id": "job-2", "kind": "tool_disconnect", "spec": {"tool": "paseo"}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["state"] == "done"
    assert "agents" not in _config(machine)


@POSIX
def test_the_cli_connects_lists_checks_and_disconnects(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    assert main(["tools", "connect", "paseo", "--yes", "--no-check"]) == 0
    capsys.readouterr()
    assert main(["tools", "list"]) == 0
    assert "Paseo 0.23.0 · level none" in capsys.readouterr().out
    assert main(["tools", "check", "paseo", "--json", "--runtime", "claude-code"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"tool": "paseo", "level": "per_call", "runtimes": {"claude-code": {"level": "per_call"}}}
    entry = next(t for t in report.tools() if t["name"] == "paseo")
    assert entry["version"] == "0.23.0" and entry["tested"] is True
    assert main(["tools", "disconnect", "paseo", "--yes"]) == 0
    assert "agents" not in _config(machine)


@POSIX
def test_not_on_this_computer(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    tools_machine.make(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    assert adapter.adapter("paseo").connect(ask=adapter.asker(True, stdin=io.StringIO())) == 1
    assert "Paseo is not on this computer" in capsys.readouterr().out
