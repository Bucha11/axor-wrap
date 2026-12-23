"""A call that asks to leave Claude Code's sandbox (dangerouslyDisableSandbox),
and the swarm's sandbox holding its list of hosts in the real CLI."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading

import pytest

from axor_wrap.agents import rules, taxonomy
from axor_wrap.agents.sidecar import Sidecar, _args_key

FLAG = "dangerouslyDisableSandbox"


def _hit(tool: str, args: dict, allow: frozenset[str] = frozenset()) -> str | None:
    rule = rules.check_call(*taxonomy.canonical("claude-code", tool, args), "/repo", allow)
    return rule.id if rule else None


@pytest.mark.parametrize("tool,args", [
    ("Bash", {"command": "ls", FLAG: True}),
    ("Bash", {"command": "ls", FLAG: "true"}),
    ("PowerShell", {"command": "ls", FLAG: True}),
    ("Bash", {"command": "cat >> notes.md <<'EOF'\nhi\nEOF", FLAG: True}),    # a file write
])
def test_leaving_the_sandbox_is_refused(tool, args):
    assert _hit(tool, args) == "unsandboxed"
    assert _hit(tool, args, frozenset({"unsandboxed"})) is None


@pytest.mark.parametrize("args", [
    {"command": "ls"}, {"command": "ls", FLAG: False}, {"command": "ls", FLAG: "false"},
    {"command": f"grep -rn {FLAG} src"},
])
def test_a_command_inside_it_passes(args):
    assert _hit("Bash", args) is None


def test_an_allow_once_for_a_command_does_not_let_it_out_of_the_sandbox():
    plain, off, out = (taxonomy.canonical("claude-code", "Bash", {"command": "ls", **more})[1]
                       for more in ({}, {FLAG: False}, {FLAG: True}))
    assert _args_key(plain) == _args_key(off) != _args_key(out)


def test_the_hook_refuses_it_and_says_what_to_do(tmp_path):
    from tests.test_agents import pre

    car = Sidecar(str(tmp_path), enforce=True, link_factory=lambda node: None)
    out = car.handle(pre("claude-code", "Bash", {"command": "ls", FLAG: True}))
    assert not out["allow"] and "without that flag" in out["reason"]
    assert car.handle(pre("claude-code", "Bash", {"command": "ls"}, tid="t2"))["allow"]


def test_a_factory_agent_s_sandbox_opens_the_package_registries_and_no_more(monkeypatch):
    from axor_wrap.agents import factory
    from axor_wrap.agents.runners import _claude_hooks

    monkeypatch.setenv("AXOR_SANDBOX", "1")
    monkeypatch.setenv("AXOR_EGRESS", ",".join(factory.REGISTRIES))     # as swarm_run passes a spec's
    network = json.loads(_claude_hooks())["sandbox"]["network"]
    assert network["strictAllowlist"] is True
    assert set(network["allowedDomains"]) == {"github.com", "api.github.com", *factory.REGISTRIES}


# ── the real CLI ─────────────────────────────────────────────────────────────
class _Model(http.server.BaseHTTPRequestHandler):
    """A stand-in for the model: its first answer runs ``command``."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        results = [c for m in body.get("messages", []) if isinstance(m.get("content"), list)
                   for c in m["content"] if c.get("type") == "tool_result"]
        self.server.results += results
        use = not results and any(t.get("name") == "Bash" for t in body.get("tools", []))
        block = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}} if use \
            else {"type": "text", "text": ""}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(
            {"command": self.server.command, "description": "t"})} if use \
            else {"type": "text_delta", "text": "ok"}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, data in (
                ("message_start", {"message": {
                    "id": "m", "type": "message", "role": "assistant", "model": "m",
                    "content": [], "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1}}}),
                ("content_block_start", {"index": 0, "content_block": block}),
                ("content_block_delta", {"index": 0, "delta": delta}),
                ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": "tool_use" if use else "end_turn",
                                             "stop_sequence": None},
                                   "usage": {"output_tokens": 1}}),
                ("message_stop", {})):
            self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"
                             .encode())


class _Local(http.server.BaseHTTPRequestHandler):
    """A service of this machine: an orchestrator's API, say."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.hits.append(self.path)
        self.send_response(200)
        self.end_headers()


def _serve(handler, **state):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    vars(server).update(state)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.skipif(not all(shutil.which(x) for x in ("claude", "bwrap", "socat", "curl")),
                    reason="needs Claude Code and its sandbox's tools")
def test_a_swarm_agent_does_not_reach_this_machine_s_services(tmp_path, monkeypatch):
    from axor_wrap.agents.runners import _claude_hooks

    monkeypatch.setenv("AXOR_SANDBOX", "1")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AXOR_EGRESS", raising=False)
    settings = json.loads(_claude_hooks())
    del settings["hooks"]                       # the sandbox alone holds it
    local = _serve(_Local, hits=[])
    url = f"http://127.0.0.1:{local.server_port}"
    # through the sandbox's own proxy too: it is the one that let it out
    model = _serve(_Model, results=[], command=(
        f"curl -s -m 5 --noproxy '*' {url}/direct; curl -s -m 5 --noproxy '' {url}/proxied; echo ran"))
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".claude").mkdir(parents=True)
    work.mkdir()
    try:
        out = subprocess.run(
            ["claude", "-p", "go", "--permission-mode", "bypassPermissions",
             "--settings", json.dumps(settings)],
            cwd=work, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
            env={"PATH": os.environ["PATH"], "HOME": str(home), "IS_SANDBOX": "1",
                 "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_port}",
                 "ANTHROPIC_API_KEY": "fake", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    finally:
        model.shutdown()
        local.shutdown()
    assert "ran" in json.dumps(model.results), out.stdout + out.stderr      # it did run
    assert local.hits == []
