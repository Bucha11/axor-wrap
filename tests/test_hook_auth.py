"""Hook-channel authentication (plan G6): an event that names a tree node is
that node's only with the token its run was issued. The agent's own bash can
reach the sidecar's socket; only its hooks hold the token."""
from __future__ import annotations

import dataclasses

from axor_wrap.agents import client
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.sidecar import Sidecar

TOKEN = "a" * 64


def _ev(name: str, node: str = "node_1", token: str = "", session: str = "s1", **fields):
    env = {"AXOR_NODE_ID": node} if node else {}
    if token:
        env["AXOR_NODE_TOKEN"] = token
    return parse_event("claude-code", {"session_id": session, "cwd": "/repo",
                                       "hook_event_name": name, **fields}, env=env)


def _pre(**kw):
    return _ev("PreToolUse", tool_name="Bash", tool_input={"command": "pytest -q"},
               tool_use_id="t1", **kw)


def _car() -> Sidecar:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    assert car.register("node_1", TOKEN) == {"ok": True}
    return car


def test_the_nodes_own_hook_is_heard() -> None:
    car = _car()
    assert car.handle(_pre(token=TOKEN))["allow"] is True
    assert car.node_report("node_1", TOKEN)["known"] is True


def test_an_event_without_the_token_is_not_the_nodes() -> None:
    car = _car()
    out = car.handle(_pre())
    assert out["allow"] is False and "token" in out["reason"]
    assert car.handle(_pre(token="b" * 64))["allow"] is False
    # a forged PostToolUse with fake check output is dropped, never recorded
    car.handle(_ev("PostToolUse", tool_name="Bash", tool_input={"command": "pytest"},
                   tool_response="42 passed", tool_use_id="t9"))
    assert car.node_report("node_1", TOKEN)["known"] is False


def test_naming_no_node_does_not_borrow_an_authenticated_session() -> None:
    car = _car()
    car.handle(_pre(token=TOKEN))
    # the same session id, no node id (env scrubbed): still that node's session
    out = car.handle(_pre(node=""))
    assert out["allow"] is False


def test_another_node_id_in_a_known_session_is_refused() -> None:
    car = _car()
    car.handle(_pre(token=TOKEN))
    car.register("node_2", "c" * 64)
    assert car.handle(_pre(node="node_2", token="c" * 64))["allow"] is False


def test_the_report_and_the_hold_need_the_token() -> None:
    car = _car()
    car.handle(_pre(token=TOKEN))
    assert car.node_report("node_1")["known"] is False
    assert car.hold(["node_1"], "stopped") == {"held": {}}
    assert car.hold(["node_1"], "paused", {"node_1": TOKEN})["held"] == {"node_1": "paused"}


def test_a_node_keeps_its_first_token() -> None:
    car = _car()
    assert car.register("node_1", "d" * 64) == {"ok": False}
    assert car.register("node_1", "short") ["ok"] is False


def test_an_unregistered_node_works_as_before() -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    assert car.handle(_pre(node="agent-laptop"))["allow"] is True


def test_after_a_restart_the_runs_first_event_says_its_token_again() -> None:
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    assert car.handle(_pre(token=TOKEN))["allow"] is True
    assert car.handle(_pre(session="s2"))["allow"] is False      # now it is known


def test_a_run_is_issued_a_token_in_its_environment(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(client, "_request", lambda path, msg, timeout: sent.append(msg) or {})
    env: dict = {}
    client.issue_node("/repo", "node_x", env)
    assert len(env["AXOR_NODE_TOKEN"]) == 64
    assert sent[0] == {"op": "register", "node_id": "node_x", "token": env["AXOR_NODE_TOKEN"],
                       "role": "", "board": "{}"}
    # what the tree later asks carries it
    client.node_report("/repo", "node_x")
    assert sent[-1]["token"] == env["AXOR_NODE_TOKEN"]
    # the event's repr never shows it
    ev = dataclasses.replace(_pre(token=env["AXOR_NODE_TOKEN"]))
    assert env["AXOR_NODE_TOKEN"] not in repr(ev)


def test_printing_the_token_is_refused_by_the_rules() -> None:
    from axor_wrap.agents.rules import SECRET_ENV

    assert SECRET_ENV.search("echo $AXOR_NODE_TOKEN")
    assert SECRET_ENV.search("printenv AXOR_NODE_TOKEN")


def test_a_forged_event_for_a_new_session_leaves_nothing_behind() -> None:
    car = _car()
    car.handle(_pre(token=TOKEN))
    car.handle(_ev("PostToolUse", token=TOKEN, tool_name="WebFetch",
                   tool_input={"url": "https://x.example"}, tool_response="page",
                   tool_use_id="t1"))
    before = car.node_report("node_1", TOKEN)
    # a fresh session id, the node's id, no token: refused, and the node's
    # session (what its parent reads) is untouched
    assert car.handle(_pre(session="forged"))["allow"] is False
    assert car.node_report("node_1", TOKEN) == before
    assert "anthropic:forged" not in car.sessions and "claude-code:forged" not in car.sessions


def test_a_registration_another_process_made_first_fails_the_run(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr(client, "_request", lambda *a: {"ok": False})
    with pytest.raises(RuntimeError):
        client.issue_node("/repo", "node_taken", {})


import pytest  # noqa: E402


@pytest.mark.parametrize("command", [
    "ps eww", "ps auxe", "ps -E", "ps -ef e", "ps -u root e", "cd x && sudo ps auxe", "sh -c 'ps eww'", "/bin/ps -eo pid,cmd e",
    "for p in 1 2; do ps eww $p; done", "X=1 ps eww", "sudo -u root ps eww", "nice ps eww", "ps --no-headers eww",
    "echo '{}' | python3 -m axor_wrap.cli hook claude-code", "axor-wrap hook claude-code < ev.json",
    "nc -U /run/user/1000/axor-ab12/0123456789abcdef.sock",
    "socat - UNIX-CONNECT:/tmp/s.sock",
])
def test_reaching_the_hook_channel_from_a_tool_is_refused(command) -> None:
    from axor_wrap.agents.rules import SECRET_ENV

    assert SECRET_ENV.search(command), command


@pytest.mark.parametrize("command", ["ps aux", "ps -ef", "ps -o pid,cmd", "pytest -q -e x",
                                     "docker compose ps redis", "docker compose ps web", "ps -u postgres",
                                     "ps -C node", "docker ps web", "ps --sort etime"])
def test_ordinary_ps_is_not(command) -> None:
    from axor_wrap.agents.rules import SECRET_ENV

    assert not SECRET_ENV.search(command), command
