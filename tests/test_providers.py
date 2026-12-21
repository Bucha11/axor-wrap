"""Other providers behind Claude Code (axor_wrap.remote.providers): the preset
table, an account's environment, its key sealed to this machine and opened
only in memory — in the process that becomes the agent for a terminal's
session, in the job for a job — its model list asked of the provider here,
and what the plane is told about it. No real provider is called: a fake
Anthropic-compatible server on localhost stands in, with a fake key."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from axor_wrap import issued
from axor_wrap import worker as w
from axor_wrap.agents.events import backend, parse_event
from axor_wrap.remote import accounts, profiles, providers, registry, spawn, terminal, transcript
from axor_wrap.remote.devices import HostKey
from axor_wrap.remote.host import Host
from tests import kept
from tests.test_tree import spec, workspace  # noqa: F401 - a tree and its workspace

KEY = "sk-fake-provider-key-for-tests-0000000000"
MACHINE = "h-test"
ACCOUNT_ID = "claude-code:provider-deepseek-a1b2c3"


@pytest.fixture
def host_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostKey:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    return HostKey(tmp_path / "host" / "key.json")


def _account(key: HostKey, **more: object) -> dict:
    return {"id": ACCOUNT_ID, "provider": "deepseek", "endpoint": "default",
            "models": {"model": "deepseek-flash"}, "state": "ready",
            "sealed": issued.seal(key.public_b64(), MACHINE, ACCOUNT_ID, KEY), **more}


class _Fake(BaseHTTPRequestHandler):
    seen: list[dict] = []
    models: list[str] = ["deepseek-flash", "deepseek-flash[1m]", "deepseek-pro"]

    def do_GET(self) -> None:  # noqa: N802
        type(self).seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                "x-api-key": self.headers.get("x-api-key")})
        if self.path.endswith("/models"):
            body = json.dumps({"object": "list", "data": [{"id": m, "object": "model"}
                                                          for m in type(self).models]}).encode()
            self.send_response(200)
        else:
            body = b'{"error": "not found"}'
            self.send_response(404)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def fake_provider() -> Iterator[str]:
    _Fake.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


# ── the table ────────────────────────────────────────────────────────────────
def test_every_preset_says_where_how_and_which_models() -> None:
    ids = [p["id"] for p in providers.PRESETS]
    assert ids == ["deepseek", "kimi", "kimi-cn", "qwen", "qwen-cn", "glm", "glm-cn", "minimax",
                   "minimax-cn", "mimo", "stepfun", "stepfun-cn", "openrouter", "ollama", "custom"]
    for p in providers.PRESETS:
        assert p["region"] in ("global", "cn", "local")
        assert p["auth"] in (providers.AUTH_TOKEN, providers.API_KEY)
        assert set(p["models"]) == set(providers.SLOTS)
        for e in p["endpoints"]:
            assert e["base_url"].startswith("https://") or p["region"] == "local"
            assert not e["base_url"].endswith("/")
        if p["id"] != "custom":
            assert p["docs"].startswith("https://")
    # what could not be read on the vendor's own page is said so
    assert [p["id"] for p in providers.PRESETS if p["unverified"]] == ["mimo"]
    wire = {p["id"]: p for p in providers.public()}
    assert wire["deepseek"]["lists_models"] and not wire["glm"]["lists_models"]
    assert wire["custom"]["lists_models"] and wire["custom"]["endpoints"] == []
    assert "models_url" not in wire["deepseek"]       # where the laptop asks is its own business


def test_an_accounts_environment_is_its_presets_with_its_models_and_key(host_key: HostKey) -> None:
    env = providers.env_for(_account(host_key), KEY)
    assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert env["ANTHROPIC_AUTH_TOKEN"] == KEY
    assert env["ANTHROPIC_API_KEY"] == ""            # a key in the shell never goes there
    assert env["ANTHROPIC_MODEL"] == "deepseek-flash"  # the account's choice
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "deepseek-flash[1m]"   # the preset's default
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == env["ANTHROPIC_SMALL_FAST_MODEL"] == "deepseek-flash"
    # an endpoint of its own (Qwen's Coding Plan) brings its models; GLM its variables
    qwen = providers.env_for({"id": "x", "provider": "qwen", "endpoint": "coding"}, KEY)
    assert qwen["ANTHROPIC_BASE_URL"] == "https://coding-intl.dashscope.aliyuncs.com/apps/anthropic"
    assert qwen["ANTHROPIC_MODEL"] == "qwen3.7-plus"
    assert providers.env_for({"id": "x", "provider": "glm"}, KEY)["API_TIMEOUT_MS"] == "3000000"
    # local Ollama needs no key: its docs' placeholder token
    assert providers.env_for({"id": "x", "provider": "ollama",
                              "models": {"model": "qwen3.5"}}, "")["ANTHROPIC_AUTH_TOKEN"] == "ollama"
    custom = providers.env_for({"id": "x", "provider": "custom", "base_url": "https://gw.test/"},
                               KEY)
    assert custom["ANTHROPIC_BASE_URL"] == "https://gw.test"
    with pytest.raises(ValueError, match="no provider 'nope'"):
        providers.env_for({"id": "x", "provider": "nope"}, KEY)
    assert providers.label(_account(host_key)) == "DeepSeek · deepseek-flash"


def test_spawn_env_opens_the_key_in_memory_with_this_machines_key(host_key: HostKey) -> None:
    providers.PLANE.configure(lambda *a: {}, MACHINE, host_key.private)
    env = accounts.spawn_env(_account(host_key))
    assert env["ANTHROPIC_AUTH_TOKEN"] == KEY
    other = HostKey(host_key.path.parent / "other.json")
    providers.PLANE.configure(lambda *a: {}, MACHINE, other.private)
    with pytest.raises(issued.IssuedError):
        accounts.spawn_env(_account(host_key))


# ── a session from the phone: the key rides sealed, opened in the agent's process ─
class _Plane:
    def __init__(self, commands: list[dict], accounts_: list[dict]) -> None:
        self.commands, self.accounts, self.calls = commands, accounts_, []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        self.calls.append((method, path, body))
        if path.endswith("/heartbeat"):
            return {"provider_rev": "r1"}
        if path.endswith("/provider-accounts"):
            return {"accounts": self.accounts}
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": out[-1]["seq"] if out else 0}
        return {}


class _Spawner:
    conf: dict = {}

    def __init__(self) -> None:
        self.spawned: list[tuple] = []

    def choose(self, asked: object, recent: object) -> str:
        return "wezterm"

    def spawn(self, name: str, agent: str, cwd: str, argv: list, env: dict, panes: list) -> None:
        self.spawned.append((agent, argv, env))


def test_a_new_session_of_a_provider_account_starts_with_its_preset_and_no_plain_key(
        host_key: HostKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "backends", lambda: [])
    monkeypatch.setattr(accounts, "trust_folder", lambda *a: None)
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)
    plane = _Plane([{"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": str(tmp_path),
                     "prompt": "", "account": ACCOUNT_ID}], [_account(host_key)])
    spawner = _Spawner()
    host = Host(plane, machine=MACHINE, backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: [], isdir=lambda p: True, spawner=spawner,
                host_key=host_key)
    host.heartbeat()
    beat = next(b for m, p, b in plane.calls if p.endswith("/heartbeat"))
    assert beat["seal_key"] == host_key.public_b64()
    assert [p["id"] for p in beat["providers"]][0] == "deepseek"
    assert [r["ok"] for r in host.poll_inbox()] == [True]
    agent, argv, env = spawner.spawned[0]
    assert argv == kept.claude()
    assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert env["ANTHROPIC_MODEL"] == "deepseek-flash"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert "ANTHROPIC_AUTH_TOKEN" not in env               # opened by the agent's own process
    assert KEY not in json.dumps(spawner.spawned)
    assert env[providers.ENV_NAME] == ACCOUNT_ID and env[providers.ENV_MACHINE] == MACHINE
    # nowhere in what went to the plane either
    assert KEY not in json.dumps(plane.calls)

    # the process that becomes the agent opens it, and says it is issued (redacted)
    environ = dict(env, ANTHROPIC_API_KEY="")
    providers.unseal_environ(environ, host_key.private())
    assert environ["ANTHROPIC_AUTH_TOKEN"] == KEY
    assert "ANTHROPIC_API_KEY" not in environ               # unset, not merely empty
    assert not any(k.startswith("AXOR_PROVIDER_") for k in environ)
    assert environ[issued.ENV_ISSUED] == "ANTHROPIC_AUTH_TOKEN"
    assert issued.redact_text(f"token {KEY} leaked", issued.values(environ)) == \
        "token [redacted] leaked"


def test_a_native_terminal_starts_the_agent_through_the_launcher_when_a_key_is_sealed() -> None:
    class Native:
        name, opens = "wezterm", True

        def __init__(self) -> None:
            self.got: list = []

        def available(self) -> bool:
            return True

        def spawn(self, cwd: str, argv: list, env: dict, via: object = None) -> None:
            self.got.append((argv, env))

    native = Native()
    s = spawn.Spawner([native], conf={}, opener_map={})
    s.spawn("wezterm", "claude-code", "/w", ["claude", "fix it"],
            {providers.ENV_SEALED: "c2VhbGVk", "ANTHROPIC_BASE_URL": "https://x"}, [])
    s.spawn("wezterm", "claude-code", "/w", ["claude"], {}, [])
    assert native.got[0][0] == [sys.executable, "-P", "-m", "axor_wrap.cli", "provider-exec",
                                "claude-code", "--", "fix it"]
    assert native.got[1][0] == ["claude"]


@pytest.mark.skipif(sys.platform == "win32", reason="exec(2) and a shell-script agent: POSIX")
def test_provider_exec_opens_the_key_then_becomes_the_agent(host_key: HostKey,
                                                            tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_bytes(b"#!/bin/sh\n"
                     b"printf '%s|%s|%s|%s' \"$ANTHROPIC_BASE_URL\" \"${ANTHROPIC_API_KEY-unset}\" "
                     b"\"$AXOR_ISSUED\" \"$1\"\n"
                     b"[ \"$ANTHROPIC_AUTH_TOKEN\" = \"$EXPECT\" ] && echo ' key-ok'\n")
    fake.chmod(0o755)
    account = _account(host_key)
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
           **providers.launch_env(account, MACHINE), "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
           registry.ENV_DIR: str(host_key.path.parent), "EXPECT": KEY}
    assert KEY not in json.dumps(env).replace(f'"EXPECT": "{KEY}"', "")
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "provider-exec", "claude-code",
                          "--", "hello"], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ("https://api.deepseek.com/anthropic|unset|ANTHROPIC_AUTH_TOKEN|"
                                  "hello key-ok")
    # sealed to another machine: refused in words, the agent never starts
    bad = {**env, providers.ENV_MACHINE: "h-other"}
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "provider-exec", "claude-code",
                          "--", "hello"], env=bad, capture_output=True, text=True, timeout=60)
    assert out.returncode == 1 and "add the account again" in out.stderr and "key-ok" not in out.stdout


# ── the model list, asked of the provider on this machine ────────────────────
def test_the_model_list_comes_from_the_provider_else_the_preset(fake_provider: str,
                                                                host_key: HostKey,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    deepseek = dict(providers.preset("deepseek"), models_url=f"{fake_provider}/models")
    monkeypatch.setitem(providers._BY_ID, "deepseek", deepseek)  # noqa: SLF001
    ids, source = providers.list_models({"provider": "deepseek"}, KEY)
    assert (ids, source) == (["deepseek-flash", "deepseek-flash[1m]", "deepseek-pro"], "provider")
    assert _Fake.seen[-1] == {"path": "/models", "auth": f"Bearer {KEY}", "x-api-key": None}
    # an Anthropic-style list (a custom endpoint): the key in x-api-key too
    ids, source = providers.list_models({"provider": "custom", "base_url": fake_provider}, KEY)
    assert source == "provider" and _Fake.seen[-1]["path"] == "/v1/models"
    assert _Fake.seen[-1]["x-api-key"] == KEY
    # no list there (404, nothing listening): the preset's own
    gone = dict(deepseek, models_url=f"{fake_provider}/nothing")
    monkeypatch.setitem(providers._BY_ID, "deepseek", gone)  # noqa: SLF001
    assert providers.list_models({"provider": "deepseek"}, KEY) == (
        ["deepseek-flash", "deepseek-flash[1m]"], "preset")
    assert providers.list_models({"provider": "glm"}, KEY)[1] == "preset"     # GLM documents none


def test_a_new_account_is_answered_with_its_models_and_the_key_never_leaves(
        fake_provider: str, host_key: HostKey, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(providers._BY_ID, "deepseek", dict(  # noqa: SLF001
        providers.preset("deepseek"), models_url=f"{fake_provider}/models"))
    listing = _account(host_key, state="listing", models={})
    plane = _Plane([], [listing])
    sync = providers.Accounts()
    sync.configure(plane, MACHINE, host_key.private)
    done = threading.Event()
    real = sync.answer_models
    monkeypatch.setattr(sync, "answer_models", lambda a: (real(a), done.set()))
    sync.on_heartbeat({"provider_rev": "r1"})
    assert done.wait(10)
    posted = [(p, b) for m, p, b in plane.calls if m == "POST"]
    assert posted == [(f"/v1/machines/{MACHINE}/provider-accounts/{ACCOUNT_ID}/models",
                       {"models": ["deepseek-flash", "deepseek-flash[1m]", "deepseek-pro"],
                        "source": "provider"})]
    assert KEY not in json.dumps(plane.calls)
    assert sync.accounts() == []                     # not usable until its models are picked
    sync.on_heartbeat({"provider_rev": "r1"})        # same revision: not fetched again
    assert sum(p.endswith("/provider-accounts") for _, p, _ in plane.calls) == 1
    plane.accounts = [_account(host_key)]
    sync.on_heartbeat({"provider_rev": "r2"})
    assert [(a["id"], a["agent"], a["name"]) for a in sync.accounts()] == [
        (ACCOUNT_ID, "claude-code", "DeepSeek · deepseek-flash")]


# ── naming what a session really talks to ───────────────────────────────────
def test_a_sessions_provider_and_model_are_named(host_key: HostKey, tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path), "ANTHROPIC_BASE_URL": "https://api.moonshot.ai/anthropic/",
           "ANTHROPIC_AUTH_TOKEN": KEY, "ANTHROPIC_MODEL": "kimi-k3[1m]"}
    ins = profiles.inputs(env)
    assert ins["provider"] == "kimi" and ins["model"] == "kimi-k3[1m]"
    assert KEY not in json.dumps(ins)
    assert profiles.fingerprint("claude-code", ins).startswith("anthropic_token_fp:")
    assert backend(env) == "Kimi · kimi-k3[1m]"
    assert backend({"ANTHROPIC_BASE_URL": "https://gw.example.com/x"}, "m1") == "gw.example.com · m1"
    assert backend({}) == "" and backend({"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}) == ""
    event = parse_event("claude-code", {"hook_event_name": "SessionStart", "session_id": "s"}, env)
    assert event.backend == "Kimi · kimi-k3[1m]"
    # the session belongs to the account whose base URL it talks to
    account = _account(host_key, provider="kimi")
    assert accounts.of_session("claude-code", ins, [account]) == ACCOUNT_ID
    log = tmp_path / "t.jsonl"
    log.write_bytes(b'{"type":"assistant","message":{"model":"kimi-k3","content":[]}}\n'
                    b'{"type":"user","message":{"content":"hi"}}\n'
                    b'{"type":"assistant","message":{"model":"<synthetic>","content":[]}}\n')
    assert transcript.model(str(log)) == "kimi-k3"
    assert transcript.model(str(tmp_path / "none.jsonl")) == ""


# ── jobs: the key in the job's environment, named issued; no Claude prices ──
def test_a_job_under_a_provider_account_gets_its_key_issued(host_key: HostKey,
                                                           tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounts, "detect", lambda: [])
    plane = _Plane([], [_account(host_key)])
    providers.PLANE.configure(plane, MACHINE, host_key.private)
    providers.PLANE.on_heartbeat({"provider_rev": "r1"})
    env = w.job_env({"job_id": "job-1", "account_rules": {"defaults": {"claude-code": ACCOUNT_ID}}},
                    tmp_path)
    assert env["ANTHROPIC_AUTH_TOKEN"] == KEY and env[issued.ENV_ISSUED] == "ANTHROPIC_AUTH_TOKEN"
    assert issued.values(env) == [KEY]


def test_claude_codes_own_cost_is_not_shown_for_another_provider() -> None:
    report = {"agent": "claude-code", "arms": [{"arm": "none", "mean_cost_usd": 0.12, "tokens": 9}],
              "per_skill": [{"alone": {"cost_delta_usd": 0.01, "token_delta": 3.0}}]}
    for env in ({}, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}):
        same = w.price_unknown(report, env)
        assert {k: v for k, v in same.items() if k != "pricing"} == report
    out = w.price_unknown(report, {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic"})
    assert out["price"] == "unknown"
    assert out["arms"] == [{"arm": "none", "mean_cost_usd": None, "tokens": 9}]
    assert out["per_skill"] == [{"alone": {"cost_delta_usd": None, "token_delta": 3.0}}]


# ── a tree's fallback: "Claude → DeepSeek" ───────────────────────────────────
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in claude is a POSIX script")
async def test_a_node_that_cannot_work_falls_back_to_a_provider_account(
        workspace: str, host_key: HostKey, tmp_path: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents.tree import TreeSpecError, parse_tree, run_tree

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    # works only with the account's endpoint and key, the other key variable empty
    claude.write_bytes(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "ok = (os.environ.get('ANTHROPIC_BASE_URL') == 'https://api.deepseek.com/anthropic'\n"
        f"      and os.environ.get('ANTHROPIC_AUTH_TOKEN') == {KEY!r}\n"
        "      and not os.environ.get('ANTHROPIC_API_KEY'))\n"
        "print(json.dumps({'type': 'result', 'result': json.dumps({'findings': []})}))\n"
        "sys.exit(0 if ok else 3)\n".encode())
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(accounts, "detect", lambda: [])
    plane = _Plane([], [_account(host_key)])
    providers.PLANE.configure(plane, MACHINE, host_key.private)
    providers.PLANE.on_heartbeat({"provider_rev": "r1"})
    tree = spec()
    read = tree.node("read")
    read.command = [sys.executable, "-c", "import json, sys; print(json.dumps({'type': 'error', "
                    "'message': \"You've hit your usage limit.\"})); sys.exit(1)"]
    read.fallback, read.fallback_account = "claude-code", ACCOUNT_ID
    notes: list[str] = []
    run = await run_tree(tree, workspace, on_note=notes.append)
    assert [o["status"] for o in run.report["nodes"]["read"]] == ["ok"] * 5
    assert notes == ["read: codex was out of quota → read by DeepSeek · deepseek-flash"] * 5
    assert KEY not in json.dumps(run.report)

    # the spec: a fallback account is a Claude Code one, and this machine's
    parsed = parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code",
                                                      "fallback_account": ACCOUNT_ID}}})
    assert (parsed.node("a").fallback, parsed.node("a").fallback_account) == ("claude-code", ACCOUNT_ID)
    with pytest.raises(TreeSpecError, match="a fallback account is a Claude Code account"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code", "fallback": "codex",
                                                 "fallback_account": ACCOUNT_ID}}})
    with pytest.raises(TreeSpecError, match="a fallback is the other agent"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code", "fallback": "claude-code"}}})
    gone = parse_tree({"task": "t", "nodes": {"a": {"agent": "claude-code", "command": ["true"],
                                                    "fallback_account": "claude-code:provider-x-0a0a0a"}}})
    with pytest.raises(TreeSpecError, match="no account"):
        await run_tree(gone, workspace)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in claude is a POSIX script")
async def test_a_node_runs_on_the_account_its_recipe_step_names(
        workspace: str, host_key: HostKey, tmp_path: Path,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents.tree import TreeSpecError, parse_tree, run_tree

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    # works only with the account's endpoint and key: never on the default one
    claude.write_bytes(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "ok = (os.environ.get('ANTHROPIC_BASE_URL') == 'https://api.deepseek.com/anthropic'\n"
        f"      and os.environ.get('ANTHROPIC_AUTH_TOKEN') == {KEY!r})\n"
        "print(json.dumps({'type': 'result', 'result': 'done'}))\n"
        "sys.exit(0 if ok else 3)\n".encode())
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(accounts, "detect", lambda: [])
    plane = _Plane([], [_account(host_key)])
    providers.PLANE.configure(plane, MACHINE, host_key.private)
    providers.PLANE.on_heartbeat({"provider_rev": "r1"})
    tree = parse_tree({"task": "t", "nodes": {"build": {"agent": "claude-code",
                                                        "account": ACCOUNT_ID}}})
    assert tree.node("build").account == ACCOUNT_ID
    run = await run_tree(tree, workspace)
    assert [o["status"] for o in run.report["nodes"]["build"]] == ["ok"]
    assert KEY not in json.dumps(run.report)

    # an account this machine does not have stops the tree before anything runs
    gone = parse_tree({"task": "t", "nodes": {"build": {"agent": "claude-code",
                                                        "account": "claude-code:provider-x-0a0a0a"}}})
    with pytest.raises(TreeSpecError, match="no account"):
        await run_tree(gone, workspace)
