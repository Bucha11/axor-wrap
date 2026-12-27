"""A Codex agent on a swarm host reaches the hosts Claude Code's may, and no other."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import subprocess
import threading
import tomllib

import pytest

from axor_wrap.agents import runners

OFF = ["-c", "sandbox_workspace_write.network_access=false"]


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A swarm host with a Codex of 0.179: (its folder, its environment)."""
    if os.name == "nt":
        pytest.skip("the stand-in CLI is a shell script")
    work = tmp_path / "work"
    for d in (work, tmp_path / "codex", tmp_path / "bin"):
        d.mkdir()
    _codex(tmp_path, "0.179.0")
    monkeypatch.setenv("AXOR_EGRESS", "pypi.org,*.npmjs.org")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return work, {**os.environ, "AXOR_SANDBOX": "1", "CODEX_HOME": str(tmp_path / "codex")}


def _codex(tmp_path, version: str) -> None:
    cli = tmp_path / "bin" / "codex"
    cli.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "codex-cli {version}" && exit\nprintf "%s\\n" "$@" > "$ARGS"\n')
    cli.chmod(0o755)


def _settings(argv: list[str]) -> dict:
    assert argv[::2] == ["-c"] * (len(argv) // 2)
    return tomllib.loads("\n".join(argv[1::2]))


def test_the_list_is_given_and_only_with_the_network(host):
    got = _settings(runners.codex_network(str(host[0]), host[1]))
    assert got["sandbox_workspace_write"] == {"network_access": True}
    assert got["features"]["network_proxy"] == {"enabled": True, "domains": dict.fromkeys(
        ("github.com", "api.github.com", "codeload.github.com", "*.npmjs.org", "pypi.org"), "allow")}


def test_off_a_swarm_host_nothing_changes(host):
    assert runners.codex_network(str(host[0]), {**host[1], "AXOR_SANDBOX": ""}) == []


@pytest.mark.parametrize("version,holds", [("0.105.0", False), ("0.144.9", False), ("0.145.0", True),
                                           ("1.0.0", True), ("what", False)])
def test_a_codex_that_cannot_hold_a_list_has_no_network(host, tmp_path, version, holds):
    _codex(tmp_path, version)
    assert (runners.codex_network(str(host[0]), host[1]) == OFF) is not holds


@pytest.mark.parametrize("text,closed", [
    ('[features.network_proxy]\nallow_local_binding = true\n', True),
    ('features = {"network\\u005fproxy" = {domains = {"*" = "allow"}}}\n', True),
    ('[profiles.x.features.network_proxy]\nenabled = true\n', True),
    ("not toml [", True),
    ("[features]\nnetwork_proxy = true\n", False),
    ('model = "m"\n', False)])
@pytest.mark.parametrize("where", ["codex/config.toml", "work/.codex/config.toml", ".codex/config.toml"])
def test_a_config_file_that_widens_the_list_closes_the_network(host, tmp_path, where, text, closed):
    path = tmp_path / where
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    assert (runners.codex_network(str(host[0]), host[1]) == OFF) is closed


@pytest.mark.parametrize("read_only", [False, True])
def test_the_run_itself_is_started_with_it(host, tmp_path, monkeypatch, read_only):
    monkeypatch.setattr(runners, "governed", lambda _who, argv, env: (argv, env))
    node = runners.CliAgent("codex", workspace=str(host[0]), tree_run="t", role="r",
                            read_only=read_only)
    asyncio.run(node._run("go", {**host[1], "ARGS": str(tmp_path / "args")}))
    args = (tmp_path / "args").read_text().splitlines()
    assert args[0] == "exec" and args[-1] == "go"
    assert any(a.startswith("features.network_proxy=") for a in args) is not read_only


# ── the real CLI ─────────────────────────────────────────────────────────────
class _Here(http.server.BaseHTTPRequestHandler):
    """The model (POST: its first answer runs ``command``), and a service of this machine (GET)."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.hits.append(self.path)
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        said = [i for i in body["input"] if str(i.get("type")).endswith("call_output")]
        self.server.said += said
        run = json.dumps({"cmd": self.server.command, "yield_time_ms": 20000})
        item = {"type": "message", "role": "assistant", "id": "m", "content": [{"type": "output_text", "text": "ok"}]} \
            if said else {"type": "custom_tool_call", "id": "f", "call_id": "c", "namespace": "functions",
                          "name": "exec", "input": f"text(await tools.exec_command({run}))"}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for d in ({"type": "response.created", "response": {"id": "r"}},
                  {"type": "response.output_item.done", "item": item},
                  {"type": "response.completed", "response": {"id": "r", "usage": {
                      "input_tokens": 1, "input_tokens_details": None, "output_tokens": 1,
                      "output_tokens_details": None, "total_tokens": 2}}}):
            self.wfile.write(f"event: {d['type']}\ndata: {json.dumps(d)}\n\n".encode())


@pytest.mark.skipif(not all(shutil.which(x) for x in ("codex", "bwrap", "curl")),
                    reason="needs Codex and its sandbox's tools")
@pytest.mark.parametrize("how", ["--noproxy '*'", "--noproxy ''"])
def test_a_codex_agent_does_not_reach_this_machine_s_services(tmp_path, monkeypatch, how):
    monkeypatch.setenv("AXOR_EGRESS", "pypi.org")
    here = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Here)
    url = f"http://127.0.0.1:{here.server_port}"
    here.hits, here.said, here.command = [], [], f"curl -s -m 5 {how} {url}/in; echo ran"
    threading.Thread(target=here.serve_forever, daemon=True).start()
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    env = {**os.environ, "CODEX_HOME": str(home), "AXOR_SANDBOX": "1", "KEY": "fake"}
    network = runners.codex_network(str(work), env)
    assert network != OFF
    try:
        out = subprocess.run(
            ["codex", "exec", *network, "--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
             # or it leaves an empty .git in /tmp, and every folder there reads as a repository
             "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
             "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
             "-c", 'model_provider="here"', "-c",
             f'model_providers.here={{name="here",base_url="{url}/v1",env_key="KEY",wire_api="responses"}}', "go"],
            cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    finally:
        here.shutdown()
    said = json.dumps(here.said)
    assert "ran" in said or "was blocked" in said, out.stdout + out.stderr       # it was tried
    assert here.hits == []
