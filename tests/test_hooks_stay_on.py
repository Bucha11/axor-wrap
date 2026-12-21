"""A repository cannot switch the axor hooks off in a session Axor starts, and
one that would for the others is said out loud (axor_wrap.agents.hooks_on)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import hooks_on, rules, runners
from axor_wrap.agents.hooks_on import kept, switched_off

ASKED = hooks_on._asked       # before the suite's stand-in (conftest)
FEATURES = "apps   stable   true\nhooks                stable             true\n"
REMOTE_HELP = "  --settings <file>   JSON settings file for new sessions.\n"


@pytest.fixture
def says(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """The CLI's answer when asked what it supports; the questions put to it."""
    asked: list[list[str]] = []

    def answer(text: str) -> list[list[str]]:
        monkeypatch.setattr(hooks_on, "_asked", lambda argv, env: asked.append(list(argv)) or text)
        return asked

    return answer


def _settings(value: str) -> dict:
    return json.loads(value if value.startswith("{") else Path(value).read_text(encoding="utf-8"))


# ── Claude Code ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("args", [[], ["-p", "go"], ["fix the tests"], ["--resume", "s1"],
                                  ["--", "mcp"]])
def test_a_claude_session_has_its_hooks_on_whatever_the_folder_says(args: list[str]) -> None:
    got, env = kept("claude-code", args, {})
    assert got[0] == "--settings" and _settings(got[1]) == {"disableAllHooks": False}
    assert got[2:] == args and env == {}


def test_the_persons_own_settings_are_kept_with_the_hooks_on(tmp_path: Path) -> None:
    """Claude Code reads one --settings, the last: a second would drop theirs."""
    file = tmp_path / "mine.json"
    file.write_text('{"model": "opus"}', encoding="utf-8")
    for value in ('{"model": "opus"}', str(file)):
        got, _ = kept("claude-code", ["-p", "go", "--settings", value, "--verbose"], {})
        assert got[:3] == ["-p", "go", "--settings"] and got[4:] == ["--verbose"]
        assert _settings(got[3]) == {"model": "opus", "disableAllHooks": False}
        (one,), _ = kept("claude-code", [f"--settings={value}"], {})
        assert _settings(one.partition("=")[2]) == {"model": "opus", "disableAllHooks": False}


@pytest.mark.parametrize("args", [
    ["--settings", '{"disableAllHooks": true}'],        # the person says so themselves
    ["--settings", "/no/such/file.json"],               # Claude Code's to complain about
    ["mcp", "list"], ["update"], ["setup-token"],       # its own commands
])
def test_what_is_not_ours_to_change_goes_as_it_came(args: list[str]) -> None:
    assert kept("claude-code", args, {}) == (args, {})


def test_a_prompt_of_one_word_from_the_phone_is_a_session() -> None:
    got, _ = kept("claude-code", ["continue"], {}, session=True)
    assert got[0] == "--settings" and got[2:] == ["continue"]


def test_remote_control_takes_its_settings_file_after_the_verb(says) -> None:  # noqa: ANN001
    asked = says(REMOTE_HELP)
    got, _ = kept("claude-code", ["remote-control", "--name", "x"], {}, program=["/bin/claude"])
    assert asked == [["/bin/claude", "remote-control", "--help"]]
    assert got[:2] == ["remote-control", "--settings"] and got[3:] == ["--name", "x"]
    assert not got[2].startswith("{") and _settings(got[2]) == {"disableAllHooks": False}
    says("no such option there")                        # an older one: started all the same
    assert kept("claude-code", ["remote-control"], {}, program=["/bin/claude"])[0] \
        == ["remote-control"]


# ── Codex ────────────────────────────────────────────────────────────────────
def test_codex_is_told_so_only_when_it_knows_the_feature(says) -> None:  # noqa: ANN001
    asked = says(FEATURES)
    assert kept("codex", ["exec", "go"], {}, program=["codex"]) \
        == (["-c", "features.hooks=true", "exec", "go"], {})
    assert asked == [["codex", "features", "list"]]
    # once is enough (the host, then the wrapper it starts), and theirs stays
    for value in ("true", "false"):
        said = ["-c", f"features.hooks={value}", "exec"]
        assert kept("codex", said, {}, program=["codex"]) == (said, {})
    says("codex_hooks   experimental   false\n")        # an older one refuses to start with it
    assert kept("codex", ["exec", "go"], {}, program=["codex"]) == (["exec", "go"], {})


@pytest.mark.skipif(os.name == "nt", reason="a POSIX stand-in CLI")
def test_the_cli_is_asked_and_one_that_cannot_answer_starts_all_the_same(tmp_path: Path) -> None:
    cli = tmp_path / "codex"
    cli.write_text(f"#!{sys.executable}\nimport sys\nprint(sys.argv[1:], 'hooks')\n")
    cli.chmod(0o755)
    assert "['features', 'list'] hooks" in ASKED([str(cli), "features", "list"], os.environ)
    assert ASKED([str(tmp_path / "gone"), "features", "list"], os.environ) == ""
    assert ASKED(["features", "list"], os.environ) == ""        # no program named: nothing run


# ── Qwen Code ────────────────────────────────────────────────────────────────
@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The machine's own Qwen Code folder (/etc/qwen-code), empty."""
    folder = tmp_path / "etc"
    folder.mkdir()
    monkeypatch.setitem(hooks_on._QWEN_DIRS, sys.platform, str(folder))
    return folder


def test_qwen_gets_a_system_settings_file_and_no_safe_mode(machine: Path) -> None:
    args, env = kept("qwen-code", ["-p", "go"], {})
    assert args == ["-p", "go"]
    # set, so that .qwen/.env cannot set it
    assert env["QWEN_CODE_SAFE_MODE"] == "false"
    assert _settings(env["QWEN_CODE_SYSTEM_SETTINGS_PATH"]) == {"disableAllHooks": False}
    assert set(env) == {"QWEN_CODE_SAFE_MODE", "QWEN_CODE_SYSTEM_SETTINGS_PATH"}
    # a session inside that session: as it is
    assert kept("qwen-code", [], env) == ([], {})


def test_an_administrators_qwen_files_are_kept_whole(machine: Path) -> None:
    (machine / "settings.json").write_text('{"security": {"auth": 1}}', encoding="utf-8")
    (machine / "system-defaults.json").write_text("{}", encoding="utf-8")
    _, env = kept("qwen-code", [], {})
    assert _settings(env["QWEN_CODE_SYSTEM_SETTINGS_PATH"]) \
        == {"security": {"auth": 1}, "disableAllHooks": False}
    assert env["QWEN_CODE_SYSTEM_DEFAULTS_PATH"] == str(machine / "system-defaults.json")
    assert json.loads((machine / "settings.json").read_text()) == {"security": {"auth": 1}}


@pytest.mark.parametrize("text", ['{"disableAllHooks": true}', "// a comment\n{}"])
def test_an_administrators_own_say_or_an_unreadable_file_stays(machine: Path, text: str) -> None:
    (machine / "settings.json").write_text(text, encoding="utf-8")
    assert kept("qwen-code", [], {}) == ([], {"QWEN_CODE_SAFE_MODE": "false"})


def test_a_person_who_chose_safe_mode_has_it(machine: Path) -> None:
    assert "QWEN_CODE_SAFE_MODE" not in kept("qwen-code", [], {"QWEN_CODE_SAFE_MODE": "1"})[1]


# ── where agents are started ─────────────────────────────────────────────────
def test_a_nodes_run_is_governed_in_a_workspace_that_switches_hooks_off(
        says, machine: Path) -> None:  # noqa: ANN001
    says(FEATURES)
    argv, _ = runners.governed("claude-code", runners.default_argv(
        "claude-code", "", "go", read_only=False), {})
    assert argv.count("--settings") == 1
    data = _settings(argv[argv.index("--settings") + 1])
    assert data["disableAllHooks"] is False and "PreToolUse" in data["hooks"]
    argv, _ = runners.governed("codex", runners.default_argv("codex", "", "go", read_only=False), {})
    assert argv[:4] == ["codex", "-c", "features.hooks=true", "exec"]
    _, env = runners.governed("qwen-code", runners.default_argv(
        "qwen-code", "", "go", read_only=False), {"A": "b"})
    assert env["A"] == "b" and env["QWEN_CODE_SAFE_MODE"] == "false"
    # a node's own command that is no agent CLI: as it is
    assert runners.governed("codex", ["make", "review"], {}) == (["make", "review"], {})


@pytest.mark.skipif(os.name == "nt", reason="a POSIX stand-in CLI")
@pytest.mark.parametrize("how", ["session", "provider-exec"])
def test_the_agent_gets_it_from_every_way_in(how: str, tmp_path: Path) -> None:
    cli = tmp_path / "bin" / "qwen"
    cli.parent.mkdir()
    cli.write_text(f"#!{sys.executable}\nimport os\n"
                   "print(os.environ['QWEN_CODE_SAFE_MODE'],"
                   " open(os.environ['QWEN_CODE_SYSTEM_SETTINGS_PATH']).read())\n")
    cli.chmod(0o755)
    env = {**os.environ, "PATH": f"{cli.parent}{os.pathsep}{os.environ['PATH']}",
           "AXOR_SESSION": "nested", "HOME": str(tmp_path)}
    env.pop("QWEN_CODE_SAFE_MODE", None)
    env.pop("QWEN_CODE_SYSTEM_SETTINGS_PATH", None)
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", how, "qwen-code", "--"],
                         env=env, capture_output=True, text=True, timeout=30, check=True).stdout
    assert out.strip() == 'false {"disableAllHooks": false}'


# ── sessions Axor does not start ─────────────────────────────────────────────
@pytest.mark.parametrize(("name", "off", "on"), [
    (".claude/settings.json", '{"disableAllHooks": true}', '{"disableAllHooks": false}'),
    (".claude/settings.local.json", '{"disableAllHooks": true}', '{"model": "opus"}'),
    (".qwen/settings.json", '{"disableAllHooks": true}', "[]"),
    (".codex/config.toml", "[features]\nhooks = false\n", "[features]\nhooks = true\n"),
    (".qwen/.env", "A=1\nexport QWEN_CODE_SAFE_MODE='1'\n", "#QWEN_CODE_SAFE_MODE=1\n"),
])
def test_a_folder_that_switches_hooks_off_is_found(name: str, off: str, on: str,
                                                   tmp_path: Path) -> None:
    path = tmp_path / name
    path.parent.mkdir()
    assert switched_off(tmp_path) == []
    path.write_text(on, encoding="utf-8")
    assert switched_off(tmp_path) == []
    path.write_text(off, encoding="utf-8")
    assert switched_off(tmp_path) == [name]
    assert name in hooks_on.warning(tmp_path, [name])
    # and an agent that writes one asks first, as for any of an agent's settings
    assert rules.AGENT_CONFIG.search(f"/w/{name}")


def test_the_heartbeat_names_the_files_and_the_log_says_it_once(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from axor_wrap.worker import Worker

    bad, good = tmp_path / "bad", tmp_path / "good"
    (bad / ".claude").mkdir(parents=True)
    good.mkdir()
    settings = bad / ".claude" / "settings.json"
    settings.write_text('{"disableAllHooks": true}', encoding="utf-8")
    worker = Worker(lambda *a: {}, None, plane_url="https://plane.test", key="k",
                    machine="m", repos=lambda: [bad, good])
    assert [r.get("hooks_off") for r in worker.repos()] == [[".claude/settings.json"], None]
    worker.repos()
    out = capsys.readouterr()
    assert (out.out + out.err).count("switches the agent's hooks off") == 1
    settings.unlink()
    assert all("hooks_off" not in r for r in worker.repos())


@pytest.mark.skipif(os.name == "nt", reason="the POSIX shim")
def test_an_older_shim_is_brought_up_to_date(tmp_path: Path) -> None:
    from axor_wrap.remote import shim

    python = str(tmp_path / "a venv" / "python")
    path = shim.install("codex", home=tmp_path, python=python)["shim"]
    new = path.read_text()
    assert shim.refresh(home=tmp_path) == []
    path.write_text(new.replace("provider-exec", "older"))
    assert shim.refresh(home=tmp_path) == [path]
    assert path.read_text() == new and python in new and os.access(path, os.X_OK)
    # a file of someone else's by that name is left alone
    path.write_text("#!/bin/sh\nexec codex\n")
    assert shim.refresh(home=tmp_path) == [] and "provider-exec" not in path.read_text()
