"""Claude Code's auto-memory for the project it works in
(``<config>/projects/<slug>/memory/*.md``) is not a write outside the
repository — another project's memory, the config folder's settings and
anything else under it still are."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from axor_wrap import windows
from axor_wrap.agents import parse_event, rules
from axor_wrap.agents.rules import agent_memory_dirs, check_call, claude_project_slug
from axor_wrap.agents.sidecar import Sidecar

on_windows = pytest.mark.skipif(not windows.IS_WINDOWS, reason="needs native Windows")
on_posix = pytest.mark.skipif(windows.IS_WINDOWS, reason="POSIX paths")


@pytest.mark.parametrize(("path", "slug"), [
    ("/home/u/work/axor", "-home-u-work-axor"),
    (r"C:\work\wdc-lite", "C--work-wdc-lite"),
    ("C:/work/wdc-lite", "C--work-wdc-lite"),
    ("/home/u/my_app.v2", "-home-u-my-app-v2"),
])
def test_the_slug_is_the_path_the_way_claude_code_names_it(path: str, slug: str) -> None:
    assert claude_project_slug(path) == slug


@pytest.fixture(autouse=True)
def _no_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    # pytest's folders are under the system's temp, which a write may reach
    monkeypatch.setattr(rules, "TEMP_DIRS", ())
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("TEMP", raising=False)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "claude-work"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    return cfg


@on_posix
def test_the_memory_folder_follows_claude_config_dir(config: Path, tmp_path: Path) -> None:
    root = str(tmp_path / "repo")
    assert agent_memory_dirs("claude-code", root) == (
        str(config / "projects" / claude_project_slug(root) / "memory"),)
    # Codex and Qwen keep no such folder
    assert agent_memory_dirs("codex", root) == ()


@on_posix
def test_without_claude_config_dir_it_is_under_the_home(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert agent_memory_dirs("claude-code", "/work/app") == (
        str(tmp_path / "home" / ".claude" / "projects" / "-work-app" / "memory"),)


@on_posix
def test_the_transcript_says_which_config_folder_the_session_uses(
        config: Path, tmp_path: Path) -> None:
    other = tmp_path / "home" / ".claude"
    transcript = other / "projects" / "-work-app" / "abc.jsonl"
    dirs = agent_memory_dirs("claude-code", "/work/app", "/work/app", str(transcript))
    assert dirs == (str(other / "projects" / "-work-app" / "memory"),)


@on_posix
def test_the_current_projects_memory_may_be_written(config: Path, tmp_path: Path) -> None:
    root = str(tmp_path / "repo")
    mem = config / "projects" / claude_project_slug(root) / "memory"
    memory = agent_memory_dirs("claude-code", root)
    assert check_call("write", {"path": str(mem / "MEMORY.md")}, root, memory=memory) is None
    assert check_call("write", {"path": str(mem / "user_prefs.md")}, root, memory=memory) is None
    assert check_call("bash", {"command": f"echo x >> {mem}/notes.md"}, root, memory=memory) is None
    # without it the same write is refused, as before
    assert check_call("write", {"path": str(mem / "MEMORY.md")}, root).id == "writes_outside"


@on_posix
def test_nothing_else_under_the_config_folder(config: Path, tmp_path: Path) -> None:
    root = str(tmp_path / "repo")
    mem = config / "projects" / claude_project_slug(root) / "memory"
    memory = agent_memory_dirs("claude-code", root)
    refused = [
        config / "projects" / "-home-u-other" / "memory" / "MEMORY.md",   # another project's
        config / "projects" / claude_project_slug(root) / "abc.jsonl",    # its transcript
        mem / "run.sh",                                                   # not a note
        mem,                                                              # the folder itself
        config / "CLAUDE.md",
        config / "settings.json",
    ]
    for path in refused:
        assert check_call("write", {"path": str(path)}, root, memory=memory).id \
            == "writes_outside", path
    # climbing out with ..
    up = f"{mem}/../../../settings.json"
    assert check_call("write", {"path": up}, root, memory=memory).id == "writes_outside"
    assert check_call("write", {"path": f"{mem}/../../-home-u-other/memory/x.md"}, root,
                      memory=memory).id == "writes_outside"
    assert check_call("bash", {"command": f"echo x > {mem}/../../../hooks.md"}, root,
                      memory=memory).id == "writes_outside"


@on_posix
def test_the_agents_own_settings_are_still_its_guard(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = str(tmp_path / "repo")
    memory = agent_memory_dirs("claude-code", root)
    mem = memory[0]
    for path in (f"{mem}/../../../settings.json", "~/.claude/settings.json",
                 "~/.claude/settings.local.json"):
        assert check_call("write", {"path": path}, root, memory=memory).id == "agent_config"
    # allowing writes outside the repository does not open them
    assert check_call("write", {"path": "~/.claude/settings.json"}, root,
                      {"writes_outside"}, memory).id == "agent_config"


@on_posix
def test_a_link_out_of_the_memory_folder_is_not_followed(config: Path, tmp_path: Path) -> None:
    root = str(tmp_path / "repo")
    mem = config / "projects" / claude_project_slug(root) / "memory"
    mem.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (mem / "out").symlink_to(elsewhere)
    (mem / "profile.md").symlink_to(tmp_path / "home.md")
    memory = agent_memory_dirs("claude-code", root)
    assert check_call("write", {"path": str(mem / "out" / "x.md")}, root,
                      memory=memory).id == "writes_outside"
    assert check_call("write", {"path": str(mem / "profile.md")}, root,
                      memory=memory).id == "writes_outside"
    assert check_call("write", {"path": str(mem / "real.md")}, root, memory=memory) is None


@on_posix
def test_a_memory_folder_that_is_a_link_still_counts(config: Path, tmp_path: Path) -> None:
    """A config folder reached through a link (a dotfiles checkout) is the
    same folder: only a link that leads OUT of the memory folder is refused."""
    real = tmp_path / "dotfiles" / "claude"
    real.mkdir(parents=True)
    config.symlink_to(real)
    root = str(tmp_path / "repo")
    mem = config / "projects" / claude_project_slug(root) / "memory"
    memory = agent_memory_dirs("claude-code", root)
    assert check_call("write", {"path": str(mem / "MEMORY.md")}, root, memory=memory) is None


@on_posix
def test_the_sidecar_lets_claude_code_write_its_memory(config: Path, tmp_path: Path) -> None:
    root = str(tmp_path / "repo")
    car = Sidecar(root, enforce=True)
    mem = config / "projects" / claude_project_slug(root) / "memory"

    def pre(path: str, tid: str = "t1") -> dict:
        return car.handle(parse_event("claude-code", {
            "session_id": "s1", "cwd": root, "hook_event_name": "PreToolUse",
            "tool_name": "Write", "tool_input": {"file_path": path, "content": "x"},
            "tool_use_id": tid,
            "transcript_path": str(config / "projects" / claude_project_slug(root) / "s1.jsonl")}))

    assert pre(str(mem / "MEMORY.md"))["allow"] is True
    other = config / "projects" / "-elsewhere" / "memory" / "MEMORY.md"
    assert pre(str(other), tid="t2")["allow"] is False


@on_windows
def test_on_windows_the_memory_of_this_project_only(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / ".claude-work"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    root = str(tmp_path / "wdc-lite")
    memory = agent_memory_dirs("claude-code", root)
    mem = cfg / "projects" / claude_project_slug(root) / "memory"
    assert check_call("write", {"path": str(mem / "x.md")}, root, memory=memory) is None
    # the drive's case, and forward slashes, are the same folder
    assert check_call("write", {"path": str(mem / "x.md").lower().replace("\\", "/")}, root,
                      memory=memory) is None
    for path in (cfg / "projects" / "C--work-other" / "memory" / "x.md", cfg / "settings.json",
                 mem / ".." / ".." / ".." / "x.md"):
        assert check_call("write", {"path": str(path)}, root, memory=memory) is not None, path


def test_windows_paths_name_the_same_folder_as_claude_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "IS_WINDOWS", True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", r"C:\Users\u\.claude-work")
    dirs = agent_memory_dirs("claude-code", r"C:\work\wdc-lite")
    assert [d.replace(os.sep, "/") for d in dirs] == \
        ["C:/Users/u/.claude-work/projects/C--work-wdc-lite/memory"]
    transcript = r"C:\Users\u\.claude-work\projects\C--work-wdc-lite\abc.jsonl"
    dirs = agent_memory_dirs("claude-code", r"C:\work\wdc-lite", "", transcript)
    assert [d.replace(os.sep, "/") for d in dirs] == \
        ["C:/Users/u/.claude-work/projects/C--work-wdc-lite/memory"]
