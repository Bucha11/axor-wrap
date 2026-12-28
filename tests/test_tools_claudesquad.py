"""`axor-wrap tools connect|check|disconnect claudesquad` against a stand-in
Claude Squad 1.0.20 and the tmux it runs in (tests/claudesquad_fakes.py)."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import events, factory_settings
from axor_wrap.agents import install as hooks
from axor_wrap.tools import adapter, detect, jobs, report, state
from axor_wrap.tools import claudesquad as cs_tool
from tests import claudesquad_fakes, tools_machine

posix = pytest.mark.skipif(os.name == "nt", reason="Claude Squad runs its agents in tmux: POSIX stand-ins")


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    one = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    claudesquad_fakes.install(one.bin, "cs", "cs")
    claudesquad_fakes.install(one.bin, "tmux", "tmux")
    monkeypatch.setenv("FAKE_TMUX", str(tmp_path / "tmux.json"))
    for name in ("FAKE_CS", "FAKE_TMUX_ENV", "TMUX", "TMUX_PANE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cs_tool, "PACE", 0.0)
    monkeypatch.setattr(cs_tool, "cs_processes", lambda found, proc=None: [])
    return one


def _config_file(machine: tools_machine.Machine) -> Path:
    return machine.home / ".claude-squad" / "config.json"


def _theirs(machine: tools_machine.Machine) -> dict:
    """As Claude Squad writes it on its first start: the path `which claude` found."""
    return {"default_program": "claude", "auto_yes": False, "daemon_poll_interval": 1000,
            "branch_prefix": "me/", "profiles": [
                {"name": "claude", "program": f"{machine.bin / 'claude'} --model sonnet"},
                {"name": "codex", "program": "codex"},
                {"name": "aider", "program": "aider --model ollama_chat/gemma3:1b"}]}


def _write(machine: tools_machine.Machine, data: dict) -> None:
    _config_file(machine).parent.mkdir(parents=True, exist_ok=True)
    _config_file(machine).write_text(json.dumps(data, indent=2) + "\n")
    _config_file(machine).chmod(0o640)


def _config(machine: tools_machine.Machine) -> dict:
    return json.loads(_config_file(machine).read_text())


def _programs(machine: tools_machine.Machine) -> dict:
    return {p["name"]: p["program"] for p in _config(machine)["profiles"]}


def _shim(machine: tools_machine.Machine, name: str) -> str:
    return str(machine.home / ".axor" / "bin" / name)


# ── a program as Claude Squad runs it, through tmux's shell ──
@posix
def test_a_program_is_read_and_made_as_the_shell_would_run_it(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cs_tool.parts("CLAUDE_CONFIG_DIR=~/.c env claude -p 'a b'") == (
        {"CLAUDE_CONFIG_DIR": "~/.c"}, (27, 33, "claude"), ["-p", "a b"])
    assert cs_tool.runtime_of("/opt/x/codex --full-auto") == "codex"
    assert cs_tool.runtime_of("aider --model x") == "" and cs_tool.runtime_of("") == ""
    was = "~/bin/claude --append-system-prompt 'be brief' $EXTRA"
    made = cs_tool.compose(was, work=True, shim=True)
    shim = str(Path.home() / ".axor" / "bin" / "claude")
    assert made.startswith(f"{shim} --append-system-prompt 'be brief' $EXTRA --mcp-config ")
    assert cs_tool.compose(was, work=False, shim=False) == was
    assert cs_tool.compose("aider", work=True, shim=True) == "aider"
    # a program the person changed since loses axor's words, and keeps theirs
    assert cs_tool.strip(made + " --verbose", "~/bin/claude") == \
        "~/bin/claude --append-system-prompt 'be brief' $EXTRA --verbose"
    codex = cs_tool.compose("codex", work=True, shim=False)
    assert "-c 'mcp_servers.axor_work.command=" in codex and '"--from", "claudesquad"' in codex
    assert cs_tool.strip(codex) == "codex"


def test_its_sessions_say_claude_squad_started_them(tmp_path) -> None:  # noqa: ANN001
    home = str(tmp_path)
    tree = os.path.join(home, ".claude-squad", "worktrees", "me_fix_18a2")
    assert "claudesquad" in events.LAUNCHERS
    assert events.launcher_of({"TMUX": "/tmp/tmux-1/default,7,0", "PWD": tree, "HOME": home}) == "claudesquad"
    assert events.launcher_of({"PWD": tree, "HOME": home}) == ""                 # not in tmux
    assert events.launcher_of({"TMUX": "x", "PWD": home, "HOME": home}) == ""   # not its worktree
    assert events.launcher_of({"TMUX": "x", "PWD": tree, "HOME": home, "BB_THREAD_ID": "t"}) == "bb"
    assert events.launcher_of({"AXOR_LAUNCHER": "claudesquad"}) == "claudesquad"


def test_the_factory_takes_work_from_it_when_its_settings_name_it() -> None:
    s = factory_settings.read({"outside": {"from": ["claudesquad"]}})
    assert s["outside"]["from"] == ["claudesquad"]


def test_a_claude_squad_spec_takes_runtimes_only() -> None:
    assert jobs.connect_spec({"tool": "claudesquad", "runtimes": ["codex"]}) == {
        "tool": "claudesquad", "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused, match="connect claudesquad takes no image"):
        jobs.connect_spec({"tool": "claudesquad", "image": "x:1"})


# ── what Claude Squad is here ──
@posix
def test_claude_squad_says_its_version_and_another_cs_is_not_it(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    found = detect.find("claudesquad")
    assert found.version == "1.0.20" and found.tested and found.command == (str(machine.bin / "cs"),)
    monkeypatch.setenv("FAKE_VERSION", "1.1.0")
    assert detect.find("claudesquad").tested is False
    other = tmp_path / "other"
    other.mkdir()
    (other / "cs").write_text("#!/bin/sh\necho 'cs version 3.0.0 (CoffeeScript)'\n")
    (other / "cs").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert detect.find("claudesquad") is None
    # where its install.sh puts it, when that is not on PATH
    local = machine.home / ".local" / "bin"
    claudesquad_fakes.install(local, "cs", "cs")
    assert detect.find("claudesquad").command == (str(local / "cs"),)


# ── connect ──
@posix
def test_connect_adds_the_work_tools_guards_points_at_the_shim_and_checks(machine, capsys) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    assert adapter.adapter("claudesquad").connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    assert oct(_config_file(machine).stat().st_mode & 0o777) == "0o640"        # its mode kept
    data, programs = _config(machine), _programs(machine)
    assert {k: v for k, v in data.items() if k != "profiles"} == \
        {k: v for k, v in _theirs(machine).items() if k != "profiles"}
    mcp = str(cs_tool.mcp_file())
    assert programs["claude"] == f"{_shim(machine, 'claude')} --model sonnet --mcp-config {mcp}"
    assert programs["codex"].startswith(f"{_shim(machine, 'codex')} -c 'mcp_servers.axor_work.command=")
    assert programs["aider"] == "aider --model ollama_chat/gemma3:1b"          # not an agent axor guards
    assert json.loads(Path(mcp).read_text())["mcpServers"]["axor_work"] == {
        "type": "stdio", "command": sys.executable,
        "args": ["-P", "-m", "axor_wrap.cli", "work", "mcp", "--from", "claudesquad"]}
    assert "its profile aider runs aider, which axor does not guard" in said
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    # checked through Claude Squad itself: its app in tmux, a session made with n, title, Enter
    starts = [c for c in machine.calls() if c[:2] == ["tmux", "new-session"]]
    assert len(starts) == 2 and all(c[-1].startswith(f"{machine.bin / 'cs'} -p ") for c in starts)
    assert "--dangerously-skip-permissions" in starts[0][-1]
    assert "--dangerously-bypass-approvals-and-sandbox" in starts[1][-1]
    agents = [c for c in machine.calls() if c[0] == "agent"]
    assert len(agents) == 4 and all(c[1].startswith("claudesquad_axe") for c in agents)
    assert "claudesquad · claude-code: passed" in said and "claudesquad · codex: passed" in said
    # nothing of the check is left: its sessions, its list, its worktrees
    assert json.loads(Path(os.environ["FAKE_TMUX"]).read_text())["sessions"] == {}
    assert json.loads((machine.home / ".claude-squad" / "state.json").read_text())["instances"] == []
    assert list((machine.home / ".claude-squad" / "worktrees").iterdir()) == []
    entry = next(t for t in report.tools() if t["name"] == "claudesquad")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]
    assert entry["version"] == "1.0.20" and entry["tested"] is True


@posix
def test_connecting_again_changes_nothing_and_disconnect_leaves_theirs(machine) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    before = _config_file(machine).read_text()
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    once = _config(machine)
    one.connect(ask=adapter.asker(True), run_check=False)
    assert _config(machine) == once
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert _config(machine) == json.loads(before)
    assert not (machine.home / ".axor" / "bin" / "claude").exists()
    assert not cs_tool.mcp_file().exists()
    assert set(state.tool("claudesquad")) <= {"checks", "checked_ts"}


@posix
def test_a_program_changed_since_keeps_the_persons_words_on_disconnect(machine) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _config(machine)
    data["profiles"][0]["program"] += " --verbose"
    _config_file(machine).write_text(json.dumps(data))
    one.disconnect(ask=adapter.asker(True))
    assert _programs(machine)["claude"] == f"{machine.bin / 'claude'} --model sonnet --verbose"
    assert _programs(machine)["codex"] == "codex"


@posix
def test_each_step_is_asked_and_a_no_changes_nothing(machine) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    before = _config_file(machine).read_text()
    asked = []
    assert adapter.adapter("claudesquad").connect(ask=lambda q: asked.append(q) or False, run_check=False) == 0
    assert _config_file(machine).read_text() == before
    assert any("axor's work tools" in q for q in asked) and any("guard for Claude Code" in q for q in asked)
    assert state.tool("claudesquad").get("entry") is None


@posix
def test_settings_that_are_not_json_are_left_alone(machine, capsys) -> None:  # noqa: ANN001
    _config_file(machine).parent.mkdir(parents=True)
    _config_file(machine).write_text("{not json")
    assert adapter.adapter("claudesquad").connect(ask=adapter.asker(True), run_check=False) == 1
    assert "not valid JSON" in capsys.readouterr().out
    assert _config_file(machine).read_text() == "{not json"


@posix
def test_before_its_first_start_it_is_said_what_to_do(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("claudesquad")
    assert one.connect(ask=adapter.asker(True), run_check=False) == 0
    assert "has not written its settings yet" in capsys.readouterr().out
    assert not _config_file(machine).exists()
    assert "on its first start it writes the path of claude it finds" in one.guard_missing("claude-code")


# ── the guard where Claude Squad starts its agents ──
@posix
def test_a_program_past_the_shim_is_said_by_name_when_not_pointed_at_it(machine) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=lambda q: "Point" not in q, run_check=False)
    why = one.guard_missing("claude-code")
    assert f"Claude Squad's profile claude runs {machine.bin / 'claude'}, past axor's shim" in why
    assert f"PATH finds codex at {machine.bin / 'codex'} before axor's shim" in one.guard_missing("codex")
    level, note = one.level(one.found())
    assert level == "none" and "past axor's shim" in note


@posix
def test_tmuxs_server_path_is_the_one_a_bare_name_is_found_on(machine, monkeypatch) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _config(machine)
    data["profiles"][1]["program"] = "codex"                 # by name again
    _config_file(machine).write_text(json.dumps(data))
    monkeypatch.setenv("FAKE_TMUX_ENV", json.dumps({"PATH": f"{machine.bin}{os.pathsep}/usr/bin"}))
    assert "tmux's server PATH finds codex" in adapter.adapter("claudesquad").guard_missing("codex")
    monkeypatch.setenv("FAKE_TMUX_ENV", json.dumps({"PATH": f"{machine.home / '.axor' / 'bin'}{os.pathsep}"
                                                            f"{machine.bin}"}))
    assert "finds codex" not in adapter.adapter("claudesquad").guard_missing("codex")


@pytest.mark.parametrize(("program", "runtime", "words"), [
    ("{shim}/claude --bare", "claude-code", "--bare: Claude Code runs no hooks"),
    ("{shim}/claude --setting-sources project", "claude-code", "--setting-sources project"),
    ("{shim}/codex -c features.hooks=false", "codex", "features.hooks=false"),
])
@posix
def test_arguments_that_switch_hooks_off_are_said(machine, program, runtime, words) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    data = _config(machine)
    data["profiles"][0 if runtime == "claude-code" else 1]["program"] = program.format(
        shim=machine.home / ".axor" / "bin")
    _config_file(machine).write_text(json.dumps(data))
    assert "the arguments of Claude Squad's profile" in one.guard_missing(runtime)
    assert words in one.guard_missing(runtime)


@posix
def test_a_session_made_before_past_the_shim_is_said(machine) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    (machine.home / ".claude-squad" / "state.json").write_text(json.dumps({"help_screens_seen": 0, "instances": [
        {"title": "old-fix", "program": f"{machine.bin / 'claude'}", "status": 3}]}))
    assert "session old-fix (made before) runs" in one.guard_missing("claude-code")
    assert one.guard_missing("codex") == ""


@posix
def test_a_claude_home_of_a_program_gets_axors_hooks_and_loses_them(machine) -> None:  # noqa: ANN001
    work = machine.home / ".claude-work"
    theirs = _theirs(machine)
    theirs["profiles"][0]["program"] = f"CLAUDE_CONFIG_DIR=~/.claude-work {machine.bin / 'claude'}"
    _write(machine, theirs)
    one = adapter.adapter("claudesquad")
    assert "CLAUDE_CONFIG_DIR in Claude Squad's profile claude is" in one.guard_missing("claude-code")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert hooks.has_hooks("claude-code", machine.home, user=True, config_dir=work)
    assert _programs(machine)["claude"].startswith(f"CLAUDE_CONFIG_DIR=~/.claude-work {_shim(machine, 'claude')} ")
    assert one.guard_missing("claude-code") == ""
    one.disconnect(ask=adapter.asker(True))
    assert not hooks.has_hooks("claude-code", machine.home, user=True, config_dir=work)


@posix
def test_a_codex_home_in_tmuxs_environment_is_said_and_guarded(machine, monkeypatch) -> None:  # noqa: ANN001
    home = machine.home / "codex-work"
    monkeypatch.setenv("FAKE_TMUX_ENV", json.dumps({"CODEX_HOME": str(home)}))
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    assert "CODEX_HOME in tmux's server environment" in one.guard_missing("codex")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert "axor_wrap.cli hook" in (home / "hooks.json").read_text()
    assert one.guard_missing("codex") == ""


# ── the check ──
@posix
@pytest.mark.parametrize("mode", ["unguarded", "unmarked", "leak"])
def test_the_check_fails_where_the_guard_does_not_hold(machine, monkeypatch, mode) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    adapter.adapter("claudesquad").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("claudesquad", "claude-code") == 1
    assert state.tool("claudesquad")["checks"]["claude-code"]["level"] == "none"


@posix
def test_an_agent_past_the_shim_is_not_seen_by_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = adapter.adapter("claudesquad")
    one.connect(ask=lambda q: "Point" not in q, run_check=False)
    monkeypatch.setattr(cs_tool.ClaudeSquad, "preflight", lambda self, r: "")
    assert adapter.run_checks("claudesquad", "claude-code") == 1
    assert "no claude-code session of claudesquad reached axor" in capsys.readouterr().out


@posix
def test_an_agent_that_asks_is_not_waited_for(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    adapter.adapter("claudesquad").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_CS", "asks")
    assert adapter.run_checks("claudesquad", "claude-code") == 1
    assert "waits for an answer in Claude Squad" in capsys.readouterr().out
    assert json.loads(Path(os.environ["FAKE_TMUX"]).read_text())["sessions"] == {}


@posix
def test_a_session_it_does_not_make_fails_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    adapter.adapter("claudesquad").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setattr(cs_tool, "START_S", 0.5)
    monkeypatch.setenv("FAKE_CS", "nostart")
    assert adapter.run_checks("claudesquad", "claude-code") == 1
    assert "Claude Squad did not start agent 1" in capsys.readouterr().out


@posix
def test_an_agent_still_working_runs_out_of_time(machine, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_CS", "busy")
    one = adapter.adapter("claudesquad")
    one.tmux("new-session", "-d", "-s", "claudesquad_axe1", "-c", str(machine.home), "x")
    data = json.loads(Path(os.environ["FAKE_TMUX"]).read_text())
    data["sessions"]["claudesquad_axe1"].update(kind="agent", busy=True)
    Path(os.environ["FAKE_TMUX"]).write_text(json.dumps(data))
    got = one.driver(one.found()).wait({}, {"session": "claudesquad_axe1", "title": "axe1", "before": ""}, 0.0)
    assert got == "agent axe1 did not finish in 0 minutes"


@posix
def test_the_check_waits_until_claude_squad_is_not_running(machine, monkeypatch) -> None:  # noqa: ANN001
    _write(machine, _theirs(machine))
    one = cs_tool.ClaudeSquad(processes=lambda found: [4242])
    one.connect(ask=adapter.asker(True), run_check=False)
    assert "Claude Squad is running here (pid 4242)" in one.preflight("claude-code")
    theirs = _theirs(machine)
    theirs["profiles"] = theirs["profiles"][:1]
    _write(machine, theirs)
    assert "none of Claude Squad's programs runs codex" in cs_tool.ClaudeSquad(
        processes=lambda found: []).preflight("codex")


@posix
def test_the_auto_yes_daemon_it_quits_into_is_ended_with_the_check(machine, monkeypatch) -> None:  # noqa: ANN001
    theirs = {**_theirs(machine), "auto_yes": True}
    _write(machine, theirs)
    one = adapter.adapter("claudesquad")
    one.connect(ask=adapter.asker(True), run_check=False)
    started = []
    real = cs_tool.ClaudeSquadDriver.cleanup

    def cleanup(self, ctx, handles):  # noqa: ANN001, ANN202
        got = real(self, ctx, handles)
        started.append(ctx)
        return got

    monkeypatch.setattr(cs_tool.ClaudeSquadDriver, "cleanup", cleanup)
    assert adapter.run_checks("claudesquad", "claude-code") == 0
    assert started and not (machine.home / ".claude-squad" / "daemon.pid").exists()
    assert ["tmux", "send-keys", "-t", started[0]["tui"], "q"] in machine.calls()


# ── the console's jobs, the CLI ──
@posix
def test_the_console_connects_claude_squad_for_the_runtimes_it_names(tmp_path, monkeypatch, machine) -> None:  # noqa: ANN001
    from axor_wrap import worker as w
    from tests.test_worker import FakePlane

    _write(machine, _theirs(machine))
    plane = FakePlane([{"job_id": "job-1", "kind": "tool_connect",
                        "spec": {"tool": "claudesquad", "runtimes": ["claude-code"]}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    done = plane.completed[0]
    assert done["state"] == "done", done
    assert state.tool("claudesquad")["guard"] == ["claude-code"]
    assert any(s["what"].startswith("claudesquad · claude-code: passed") for s in done["result"]["steps"])
    assert _programs(machine)["codex"].startswith("codex -c ")          # its work tools; no shim it lacks
    plane = FakePlane([{"job_id": "job-2", "kind": "tool_disconnect", "spec": {"tool": "claudesquad"}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["state"] == "done"
    assert _config(machine) == _theirs(machine)


@posix
def test_the_cli_connects_lists_checks_and_disconnects(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    _write(machine, _theirs(machine))
    assert main(["tools", "connect", "claudesquad", "--yes", "--no-check"]) == 0
    capsys.readouterr()
    assert main(["tools", "list"]) == 0
    assert "Claude Squad 1.0.20 · level none" in capsys.readouterr().out
    assert main(["tools", "check", "claudesquad", "--json", "--runtime", "codex"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"tool": "claudesquad", "level": "per_call", "runtimes": {"codex": {"level": "per_call"}}}
    assert main(["tools", "disconnect", "claudesquad", "--yes"]) == 0
    assert _config(machine) == _theirs(machine)


@posix
def test_not_on_this_computer(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    tools_machine.make(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    assert adapter.adapter("claudesquad").connect(ask=adapter.asker(True, stdin=io.StringIO())) == 1
    assert "Claude Squad is not on this computer" in capsys.readouterr().out
