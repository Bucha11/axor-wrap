"""Package managers in a sandboxed agent: cache folders of the run's own, and the sandbox's proxy."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from axor_wrap.agents import runners, tool_caches

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI is a shell script")


def _run(tmp_path, monkeypatch, agent: str, **env) -> tuple[list[str], str]:
    """The run's arguments, and the cache folder it was given ("": none)."""
    for name in ("claude", "codex"):
        cli = tmp_path / name
        cli.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "codex-cli 0.179.0" && exit\n'
                       f'printf "%s\\n" "$@" > {tmp_path}/args\nprintf %s "$npm_config_cache" > {tmp_path}/cache\n'
                       f'printf %s "$NPM_CONFIG_CACHE" > {tmp_path}/other\n'
                       '[ -z "$npm_config_cache" ] || echo x > "$npm_config_cache/written"\n')
        cli.chmod(0o755)
    monkeypatch.setattr(runners, "governed", lambda _who, argv, env: (argv, env))
    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    node = runners.CliAgent(agent, workspace=str(tmp_path), tree_run="t", role="r")
    asyncio.run(node._run("go", {**os.environ, "CODEX_HOME": str(tmp_path)}))
    return (tmp_path / "args").read_text().splitlines(), (tmp_path / "cache").read_text()


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_a_run_has_a_cache_of_its_own_gone_when_it_ends(tmp_path, monkeypatch, agent):
    _, first = _run(tmp_path, monkeypatch, agent, AXOR_SANDBOX="1", NPM_CONFIG_CACHE="/home/me/.npm")
    assert first and not os.path.exists(first)
    assert (tmp_path / "other").read_text() == ""            # npm reads either name
    assert _run(tmp_path, monkeypatch, agent, AXOR_SANDBOX="1")[1] != first


def test_claude_code_s_sandbox_may_write_there_only(tmp_path, monkeypatch):
    args, cache = _run(tmp_path, monkeypatch, "claude-code", AXOR_SANDBOX="1")
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["sandbox"]["filesystem"]["allowWrite"] == [os.path.dirname(cache)]


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_off_a_swarm_host_npm_keeps_its_own(tmp_path, monkeypatch, agent):
    assert _run(tmp_path, monkeypatch, agent, AXOR_SANDBOX="")[1] == ""


@pytest.fixture
def made(tmp_path):
    tops = []

    def make(**env):
        top, out = tool_caches.make({"HOME": str(tmp_path), "PATH": os.environ["PATH"], **env})
        tops.append(top)
        return Path(top), out

    yield make
    for top in tops:
        tool_caches.remove(top)


def test_the_person_s_own_settings_are_still_read(tmp_path, made):
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo/config.toml").write_text("mine")
    (tmp_path / "g/init.d").mkdir(parents=True)
    _, env = made(GRADLE_USER_HOME=str(tmp_path / "g"), GEM_HOME="/my/gems", MAVEN_OPTS="-Xmx1g",
                  COREPACK_NPM_REGISTRY="https://npm.example")
    assert (Path(env["CARGO_HOME"]) / "config.toml").read_text() == "mine"
    assert (Path(env["GRADLE_USER_HOME"]) / "init.d").is_dir()
    assert env["GEM_PATH"] == "/my/gems" + os.pathsep
    assert env["MAVEN_OPTS"].startswith("-Xmx1g ")
    assert env["COREPACK_NPM_REGISTRY"] == "https://npm.example"


def test_removed_with_folders_left_read_only_and_not_what_is_linked(tmp_path, made):
    (tmp_path / ".gradle/init.d").mkdir(parents=True)
    (tmp_path / ".gradle/init.d/a.gradle").write_text("mine")
    top, env = made()
    mod = Path(env["GOMODCACHE"]) / "m"
    mod.mkdir()
    (mod / "f").write_text("x")
    mod.chmod(0o555)
    tool_caches.remove(str(top))
    assert not top.exists()
    assert (tmp_path / ".gradle/init.d/a.gradle").read_text() == "mine"


def test_no_shell_reads_a_file_the_agent_may_write(made):
    top, env = made()
    assert not Path(env["BASH_ENV"]).is_relative_to(top)
    assert not Path(env["ZDOTDIR"]).is_relative_to(top)
    assert Path(env["BASH_ENV"]).is_file()


SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]
_SAY = 'printf "%s|" "$AXOR_PROXY_PORT" "$MAVEN_ARGS" "$GRADLE_OPTS" "$YARN_HTTPS_PROXY" "$MINE"'


def _say(shell: str, env: dict) -> list[str]:
    ours, theirs = socket.socketpair()                           # as Node starts them
    with ours, theirs:
        done = subprocess.run([shell, "-c", _SAY], env=env, stdin=theirs, capture_output=True, text=True, check=True)
    assert done.stderr == ""
    return done.stdout.split("|")


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("sandbox", ["SANDBOX_RUNTIME", "CODEX_NETWORK_PROXY_ACTIVE"])
def test_a_shell_in_the_sandbox_tells_java_and_yarn_its_proxy(tmp_path, made, shell, sandbox):
    (tmp_path / "mine").write_text("export MINE=1\n")
    (tmp_path / ".zshenv").write_text("export MINE=1\n")
    _, env = made(BASH_ENV=str(tmp_path / "mine"))
    url = "http://me:pw@127.0.0.1:3128"
    port, maven, gradle, yarn, mine, _ = _say(shell, {**env, sandbox: "1", "HTTPS_PROXY": url})
    assert (port, yarn, mine) == ("3128", url, "1")
    assert "-Dhttps.proxyPort=3128" in gradle and "-Dhttps.proxyPassword=pw" in gradle
    settings = Path(maven.split()[1]).read_text()
    assert "<port>3128</port>" in settings and "pw" not in settings
    assert "threads=1" in maven


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("env", [
    {"HTTPS_PROXY": "http://127.0.0.1:3128"},                               # outside the sandbox
    {"SANDBOX_RUNTIME": "1", "HTTPS_PROXY": "http://proxy.corp:3128"},      # not the sandbox's own
    {"SANDBOX_RUNTIME": "1"},
])
def test_otherwise_a_shell_is_as_it_was(tmp_path, made, shell, env):
    assert _say(shell, {**made()[1], **env}) == [""] * 6
