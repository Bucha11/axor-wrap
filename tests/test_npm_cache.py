"""npm in a sandboxed agent: a cache folder of the run's own, which its sandbox may write to."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from axor_wrap.agents import runners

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
    assert settings["sandbox"]["filesystem"]["allowWrite"] == [cache]


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_off_a_swarm_host_npm_keeps_its_own(tmp_path, monkeypatch, agent):
    assert _run(tmp_path, monkeypatch, agent, AXOR_SANDBOX="")[1] == ""
