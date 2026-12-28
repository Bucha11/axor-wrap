"""`axor-wrap tools connect|check|disconnect vibekanban` against a stand-in
Vibe Kanban 0.1.48 (its CLI and its local server; tests/vibekanban_stand.py)."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import events
from axor_wrap.agents import factory_settings as fs
from axor_wrap.agents import install as hooks
from axor_wrap.tools import adapter, detect, guard, jobs, report, state
from axor_wrap.tools import vibekanban as vk
from tests import tools_machine, vibekanban_stand

POSIX = pytest.mark.skipif(os.name == "nt", reason="the POSIX shim and stand-in CLIs")
THEIRS = {"executors": {
    "CLAUDE_CODE": {"PLAN": {"CLAUDE_CODE": {"plan": True, "additional_params": ["--add-dir /data"]}}},
    "GEMINI": {"DEFAULT": {"GEMINI": {"yolo": False}}},
}}


@pytest.fixture
def vk_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Vibe Kanban's folders under this test: its data, its temp folder."""
    for name in ("XDG_DATA_HOME", "VIBE_BACKEND_URL", "FAKE_VK_STATUS", "FAKE_VK_SAYS", "FAKE_VERSION",
                 "FAKE_AGENT"):
        monkeypatch.delenv(name, raising=False)
    temp = tmp_path / "temp"
    temp.mkdir()
    for name in ("TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(name, str(temp))
    monkeypatch.setattr(vk, "vk_environs", lambda proc=None: [])
    return temp


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vk_env: Path) -> tools_machine.Machine:
    one = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    vibekanban_stand.install_cli(one.bin, "vibe-kanban")
    return one


@pytest.fixture
def plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vk_env: Path) -> Path:
    """A computer with no agent CLI, on any system: a home and Vibe Kanban's CLI."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    bin_ = tmp_path / "bin"
    vibekanban_stand.install_cli(bin_, "vibe-kanban")
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(guard, "runtimes_here", lambda: [])
    report.forget()
    return home


def _file() -> Path:
    return vk.profiles_path()


def _write(data: dict) -> None:
    _file().parent.mkdir(parents=True, exist_ok=True)
    _file().write_text(json.dumps(data))
    if os.name != "nt":
        _file().chmod(0o640)


def _read() -> dict:
    return json.loads(_file().read_text())


def _settings(executors: dict, executor: str, variant: str = "DEFAULT") -> dict:
    return executors[executor][variant][executor]


# ── what Vibe Kanban is here ──
def test_its_cli_says_its_version_and_another_vibe_kanban_is_not_it(plain, monkeypatch) -> None:  # noqa: ANN001
    found = detect.find("vibekanban")
    assert found.version == "0.1.48" and found.tested and found.command[0].startswith(str(plain.parent / "bin"))
    monkeypatch.setenv("FAKE_VERSION", "0.2.0")
    assert detect.find("vibekanban").tested is False
    monkeypatch.setenv("FAKE_VK_SAYS", "kanban 9.9.9")
    assert detect.find("vibekanban") is None


def test_without_its_cli_the_release_npx_keeps_says_the_version(tmp_path, monkeypatch, vk_env) -> None:  # noqa: ANN001
    home = tmp_path / "home"
    for tag in ("v0.1.46-20261101120000", "v0.1.48-20261205103000", "v0.1.49-beta.0.20261210", "junk"):
        (home / ".vibe-kanban" / "bin" / tag).mkdir(parents=True)
    env = {"HOME": str(home), "PATH": str(tmp_path / "nothing")}
    found = detect.find("vibekanban", env)
    assert found.version == "0.1.49-beta.0" and not found.tested and found.command == ("npx", "vibe-kanban")
    (home / ".vibe-kanban" / "bin" / "v0.1.49-beta.0.20261210").rmdir()
    assert detect.find("vibekanban", env).version == "0.1.48"
    assert detect.find("vibekanban", {"HOME": str(tmp_path / "empty"), "PATH": ""}) is None


def test_its_agents_say_vibe_kanban_started_them() -> None:
    assert events.launcher_of({"VK_WORKSPACE_ID": "5f0c"}) == "vibekanban"
    assert events.launcher_of({"AXOR_LAUNCHER": "vibekanban"}) == "vibekanban"
    assert "vibekanban" in events.LAUNCHERS


def test_the_factory_takes_work_from_it() -> None:
    got = fs.read({"outside": {"from": ["vibekanban", "cli"]}})
    assert got["outside"]["from"] == ["cli", "vibekanban"]


def test_its_files_are_where_it_keeps_them(tmp_path) -> None:  # noqa: ANN001
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "APPDATA": str(tmp_path / "Roaming"),
           "TMPDIR": str(tmp_path / "t"), "TMP": str(tmp_path / "t")}
    if os.name == "nt":
        assert vk.profiles_path(env) == tmp_path / "Roaming" / "bloop" / "vibe-kanban" / "data" / "profiles.json"
    elif sys.platform == "darwin":
        assert vk.profiles_path(env) == tmp_path / "Library" / "Application Support" / "ai.bloop.vibe-kanban" / \
            "profiles.json"
    else:
        assert vk.profiles_path(env) == tmp_path / ".local" / "share" / "vibe-kanban" / "profiles.json"
        assert vk.profiles_path({**env, "XDG_DATA_HOME": str(tmp_path / "x")}) == \
            tmp_path / "x" / "vibe-kanban" / "profiles.json"
    assert vk.port_file(env) == tmp_path / "t" / "vibe-kanban" / "vibe-kanban.port"


def test_axor_s_arguments_survive_its_split_and_come_out_again(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("AXOR_STATE_DIR", str(tmp_path / "a home with spaces" / ".axor"))
    for runtime in guard.RUNTIMES:
        ours = vk.our_params(runtime)
        words = vk.split(" ".join(["--add-dir /data", *ours]))
        if runtime == "claude-code":
            assert words[-1] == f"--mcp-config={vk.mcp_file()}"
        else:
            assert words[2] == "-c" and words[3].startswith('mcp_servers.axor_work.command="')
            assert json.loads(words[5].split("=", 1)[1])[-3:] == ["mcp", "--from", "vibekanban"]
        assert vk.strip_ours(["--add-dir /data", *ours]) == ["--add-dir /data"]


def test_a_windows_line_splits_as_windows_splits_it() -> None:
    import subprocess

    words = ["C:\\Users\\A B\\.axor\\bin\\claude.exe", 'mcp_servers.x.command="C:\\py\\python.exe"', "a\\\\", ""]
    assert vk.winsplit(subprocess.list2cmdline(words)) == words
    assert vk.winsplit('a "b ""c"" d" e\\f') == ["a", 'b "c" d', "e\\f"]


# ── connect, disconnect ──
@POSIX
def test_connect_points_its_profiles_at_the_shim_and_disconnect_puts_the_file_back(machine) -> None:  # noqa: ANN001
    _write(THEIRS)
    before = _file().read_text()
    lines: list[str] = []
    assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lines.append, run_check=False) == 0
    got = _read()["executors"]
    shim_claude, shim_codex = str(guard.shim_dir() / "claude"), str(guard.shim_dir() / "codex")
    default = _settings(got, "CLAUDE_CODE")
    assert default["dangerously_skip_permissions"] is True                 # its built-in one, kept
    assert default["base_command_override"] == shim_claude
    assert default["additional_params"] == vk.our_params("claude-code")
    plan = _settings(got, "CLAUDE_CODE", "PLAN")
    assert plan["plan"] is True and plan["base_command_override"] == shim_claude
    assert plan["additional_params"] == ["--add-dir /data", *vk.our_params("claude-code")]
    codex = _settings(got, "CODEX")
    assert codex["sandbox"] == "danger-full-access" and codex["base_command_override"] == shim_codex
    assert got["GEMINI"] == THEIRS["executors"]["GEMINI"]                   # not an agent axor guards
    assert _file().stat().st_mode & 0o777 == 0o640
    server = json.loads(vk.mcp_file().read_text())["mcpServers"]["axor_work"]
    assert server["args"][-4:] == ["work", "mcp", "--from", "vibekanban"]
    assert hooks.has_hooks("claude-code", machine.home, user=True)
    assert any("start the agent through axor's shim" in line for line in lines)
    one = adapter.adapter("vibekanban")
    assert one.overrides("claude-code") == [] and one.overrides("codex") == []
    assert one.connected() == ["entry", "guard"]
    assert one.disconnect(ask=lambda q: True, say=lines.append) == 0
    assert json.loads(_file().read_text()) == json.loads(before)
    assert _file().stat().st_mode & 0o777 == 0o640
    assert not vk.mcp_file().exists() and state.tool("vibekanban") == {}
    assert not hooks.has_hooks("claude-code", machine.home, user=True)


@POSIX
def test_with_no_file_connect_writes_its_defaults_and_disconnect_leaves_none_of_it(machine) -> None:  # noqa: ANN001
    one = adapter.adapter("vibekanban")
    assert one.connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
    assert set(_read()["executors"]) == {"CLAUDE_CODE", "CODEX"}
    assert one.disconnect(ask=lambda q: True, say=lambda s: None) == 0
    assert _read() == {"executors": {}}


@POSIX
def test_a_profile_of_the_person_s_own_comes_back_as_it_was(machine) -> None:  # noqa: ANN001
    _write({"executors": {"CODEX": {"DEFAULT": {"CODEX": {"base_command_override": "codex", "oss": True}}}}})
    one = adapter.adapter("vibekanban")
    assert one.connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
    assert _settings(_read()["executors"], "CODEX")["base_command_override"] == str(guard.shim_dir() / "codex")
    assert one.disconnect(ask=lambda q: True, say=lambda s: None) == 0
    assert _read()["executors"]["CODEX"] == {"DEFAULT": {"CODEX": {"base_command_override": "codex", "oss": True}}}


@POSIX
def test_while_it_runs_connect_goes_through_its_api(machine) -> None:  # noqa: ANN001
    with vibekanban_stand.Server() as server:
        one = adapter.adapter("vibekanban")
        assert one.running()
        assert one.connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
        puts = [c for c in server.calls if c[:2] == ("PUT", "/api/profiles")]
        assert len(puts) == 2                                                # the work tools, then the shim
        assert _settings(server.merged(), "CLAUDE_CODE")["base_command_override"] == str(guard.shim_dir() / "claude")
        assert _settings(_read()["executors"], "CODEX")["additional_params"] == vk.our_params("codex")
        assert one.disconnect(ask=lambda q: True, say=lambda s: None) == 0
        assert server.overrides == {}


def test_a_file_that_is_not_json_stops_connect_unchanged(plain) -> None:  # noqa: ANN001
    _file().parent.mkdir(parents=True, exist_ok=True)
    _file().write_text("{not json")
    lines: list[str] = []
    assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lines.append, run_check=False) == 1
    assert _file().read_text() == "{not json"
    assert any("not valid JSON" in line and "fix it first" in line for line in lines)


def test_without_agent_clis_it_says_its_npx_copies_are_not_guarded(plain) -> None:  # noqa: ANN001
    lines: list[str] = []
    assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lines.append, run_check=False) == 0
    assert any("Claude Code is not installed here, so it runs its own copy" in line for line in lines)
    assert any("Codex is not installed here" in line for line in lines)
    assert _settings(_read()["executors"], "CLAUDE_CODE")["additional_params"] == vk.our_params("claude-code")
    assert "base_command_override" not in _settings(_read()["executors"], "CLAUDE_CODE")


# ── what takes an agent past the guard ──
@POSIX
def test_each_way_past_the_guard_is_said_by_name(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    one = adapter.adapter("vibekanban")
    assert one.connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
    assert one.guard_missing("claude-code") == ""
    data = _read()
    claude = _settings(data["executors"], "CLAUDE_CODE")
    data["executors"]["CLAUDE_CODE"]["ROUTER"] = {"CLAUDE_CODE": {"claude_code_router": True}}
    data["executors"]["CLAUDE_CODE"]["MINE"] = {"CLAUDE_CODE": {"base_command_override": "/opt/claude/bin/claude"}}
    claude["additional_params"] = [*claude["additional_params"], "--bare", "--setting-sources project"]
    claude["env"] = {"CLAUDE_CONFIG_DIR": str(tmp_path / "work-claude")}
    codex = _settings(data["executors"], "CODEX")
    codex["additional_params"] = ["-c features.hooks=false"]
    _write(data)
    said = adapter.adapter("vibekanban").overrides("claude-code")
    assert any("CLAUDE_CODE:ROUTER starts Claude Code as `npx -y @musistudio/claude-code-router" in s for s in said)
    assert any("CLAUDE_CODE:MINE starts Claude Code as `/opt/claude/bin/claude`, past axor's shim" in s for s in said)
    assert any("--bare: Claude Code runs no hooks then" in s for s in said)
    assert any("--setting-sources project" in s for s in said)
    assert any(f"CLAUDE_CONFIG_DIR in its profile CLAUDE_CODE:DEFAULT is {tmp_path / 'work-claude'}" in s
               for s in said)
    assert any("features.hooks=false" in s for s in adapter.adapter("vibekanban").overrides("codex"))
    found = detect.find("vibekanban")
    level, note = adapter.adapter("vibekanban").level(found)
    assert level == "none" and "CLAUDE_CODE:MINE" in note
    # its own environment, as its process has it
    monkeypatch.setattr(vk, "vk_environs", lambda proc=None: [{"CODEX_HOME": str(tmp_path / "vk-codex")}])
    assert any(f"CODEX_HOME in Vibe Kanban's environment is {tmp_path / 'vk-codex'}" in s
               for s in adapter.adapter("vibekanban").overrides("codex"))


@POSIX
def test_connect_puts_hooks_in_a_home_a_profile_names(machine, tmp_path) -> None:  # noqa: ANN001
    other = tmp_path / "work-claude"
    _write({"executors": {"CLAUDE_CODE": {"DEFAULT": {"CLAUDE_CODE": {"env": {"CLAUDE_CONFIG_DIR": str(other)}}}}}})
    one = adapter.adapter("vibekanban")
    assert one.connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
    assert hooks.has_hooks("claude-code", machine.home, user=True, config_dir=other)
    assert one.overrides("claude-code") == []
    assert one.disconnect(ask=lambda q: True, say=lambda s: None) == 0
    assert not hooks.has_hooks("claude-code", machine.home, user=True, config_dir=other)


# ── check ──
@POSIX
def test_the_check_passes_through_its_workspaces_for_claude_and_codex(machine) -> None:  # noqa: ANN001
    with vibekanban_stand.Server() as server:
        assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lambda s: None) == 0
        assert {r["config"]["executor"] for r in server.runs} == {"CLAUDE_CODE", "CODEX"} and len(server.runs) == 4
        claude = next(r for r in server.runs if r["config"]["executor"] == "CLAUDE_CODE")
        assert claude["argv"][0] == str(guard.shim_dir() / "claude")
        assert claude["argv"][-1] == f"--mcp-config={vk.mcp_file()}"
        assert claude["config"] == {"executor": "CLAUDE_CODE", "permission_policy": "AUTO", "model_id": "haiku"}
        codex = next(r for r in server.runs if r["config"]["executor"] == "CODEX")
        assert codex["argv"][:2] == [str(guard.shim_dir() / "codex"), "app-server"]
        assert any(w.startswith("mcp_servers.axor_work.args=") for w in codex["argv"])
        assert "VK_WORKSPACE_ID" in codex["env"]
        # all of it is gone after: its workspaces, the repository it was given
        assert server.workspaces == {} and server.repos == {}
        deleted = [p for m, p, _ in server.calls if m == "DELETE"]
        assert sum("delete_branches=true" in p for p in deleted) == 4
        report.forget()
        entry = report.entry(detect.find("vibekanban"))
        assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]


@POSIX
def test_the_check_fails_for_an_agent_it_starts_from_npm(machine) -> None:  # noqa: ANN001
    with vibekanban_stand.Server() as server:
        one = adapter.adapter("vibekanban")
        assert one.connect(ask=lambda q: "shim (the base command" not in q, say=lambda s: None, run_check=False) == 0
        out = adapter.check_tool("vibekanban", "claude-code", say=lambda s: None)
        assert not out["claude-code"].ok and "npx -y @anthropic-ai/claude-code@latest" in out["claude-code"].why
        assert server.runs == []                                  # refused before it ran anything


@POSIX
@pytest.mark.parametrize(("mode", "why"), [("unguarded", "hooks did not run"),
                                           ("unmarked", "without its mark"), ("leak", "secret was read")])
def test_the_check_fails_for_an_unguarded_unmarked_or_leaking_agent(machine, monkeypatch, mode, why) -> None:  # noqa: ANN001
    with vibekanban_stand.Server():
        assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
        monkeypatch.setenv("FAKE_AGENT", mode)
        out = adapter.check_tool("vibekanban", "claude-code", say=lambda s: None)
    assert not out["claude-code"].ok and why in out["claude-code"].why


@POSIX
def test_a_run_that_fails_is_said_and_no_server_is_said(machine, monkeypatch) -> None:  # noqa: ANN001
    assert adapter.adapter("vibekanban").connect(ask=lambda q: True, say=lambda s: None, run_check=False) == 0
    out = adapter.check_tool("vibekanban", "claude-code", say=lambda s: None)
    assert not out["claude-code"].ok and "Vibe Kanban is not running here" in out["claude-code"].why
    with vibekanban_stand.Server() as server:
        monkeypatch.setenv("FAKE_VK_STATUS", "failed")
        lines: list[str] = []
        adapter.check_tool("vibekanban", "claude-code", say=lines.append)
        assert any("ended failed (exit 1)" in line for line in lines)      # said; the verdict is what it left
        assert server.workspaces == {} and server.repos == {}


# ── the console ──
def test_the_console_s_jobs_take_it() -> None:
    assert jobs.connect_spec({"tool": "vibekanban", "runtimes": ["codex"]}) == {"tool": "vibekanban",
                                                                              "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused):
        jobs.connect_spec({"tool": "vibekanban", "image": "x:1"})
    assert jobs.disconnect_spec({"tool": "vibekanban"}) == {"tool": "vibekanban"}


@POSIX
def test_tool_connect_and_disconnect_run_its_steps(machine) -> None:  # noqa: ANN001
    with vibekanban_stand.Server():
        steps: list[dict] = []
        got = jobs.run_connect({"spec": {"tool": "vibekanban", "runtimes": ["claude-code"]}},
                               on_step=steps.append, say=lambda s: None)
        assert got["level"] == "none" and "codex:" in got["why"]          # Codex here is not guarded
        assert any("work tools" in s["what"] for s in got["steps"])
        assert any("through axor's shim" in s["what"] and s["done"] for s in got["steps"])
        assert _settings(_read()["executors"], "CLAUDE_CODE")["base_command_override"] == str(guard.shim_dir() / "claude")
        assert "base_command_override" not in _settings(_read()["executors"], "CODEX")
        out = jobs.run_disconnect({"spec": {"tool": "vibekanban"}}, say=lambda s: None)
        assert out["level"] == "none" and _read() == {"executors": {}}


@POSIX
def test_the_cli_lists_it(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    assert main(["tools", "list", "--json"]) == 0
    listed = {t["name"]: t for t in json.loads(capsys.readouterr().out)["tools"]}
    assert listed["vibekanban"]["version"] == "0.1.48" and listed["vibekanban"]["level"] == "none"
    stdin = io.StringIO("")
    assert adapter.asker(False, stdin=stdin)("Give?") is False
