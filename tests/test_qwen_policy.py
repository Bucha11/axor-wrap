"""Qwen Code under the team's provider policy, data residency and cost (M2/M3).

Its provider is its OPENAI_BASE_URL's — a preset's OpenAI-compatible
endpoint is that preset's, none at all is Qwen's own sign-in — so a provider
or region turned off stops a Qwen Code session from the phone or a job that
runs it, and a Qwen Code session started by hand on one is an incident. What
it spends is read from its transcript's usageMetadata, in OpenAI's names, for
the plane's catalog to price."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from axor_wrap import issued
from axor_wrap import worker as w
from axor_wrap.agents import parse_event
from axor_wrap.agents.sidecar import Sidecar
from axor_wrap.remote import accounts, providers, registry, terminal, transcript
from axor_wrap.remote.devices import HostKey
from axor_wrap.remote.host import Host
from tests.test_refusal_workaround import Link

KEY = "sk-fake-qwen-key-for-tests-000000000000"
MACHINE = "h-test"
ACCOUNT_ID = "claude-code:provider-qwen-cn-a1b2c3"
CN = "https://dashscope.aliyuncs.com/compatible-mode/v1"
INTL_CODING = "https://coding-intl.dashscope.aliyuncs.com/v1"
CN_OFF = {"providers": {"off": [], "regions_off": ["cn"]}}
QWEN_OFF = {"providers": {"off": ["qwen"], "regions_off": []}}
OWN = {"id": "qwen-code:.qwen", "agent": "qwen-code", "name": "personal", "standard": True,
       "dir": "/nowhere/.qwen"}


def test_qwen_codes_provider_and_region_come_from_its_openai_base_url() -> None:
    assert providers.of_base("", "qwen-code") == ("qwen", "global")
    assert providers.of_base(CN, "qwen-code") == ("qwen-cn", "cn")
    assert providers.of_base(INTL_CODING + "/", "qwen-code") == ("qwen", "global")
    assert providers.of_base("http://localhost:11434/v1", "qwen-code") == ("ollama", "local")
    assert providers.of_base("https://gw.example.com/v1", "qwen-code") == ("custom", "")
    # Claude Code's stays its own
    assert providers.of_base("") == ("anthropic", "global")
    assert providers.of_env({"OPENAI_BASE_URL": CN}, "qwen-code") == ("qwen-cn", "cn")
    assert providers.of_env({"OPENAI_BASE_URL": CN}, "codex") is None
    assert providers.of_account({"agent": "qwen-code"}) == ("qwen", "global")
    assert providers.of_account({"agent": "claude-code", "provider": "qwen-cn"},
                                "qwen-code") == ("qwen-cn", "cn")


def test_a_qwen_code_event_names_its_provider_and_region() -> None:
    ev = parse_event("qwen-code", {"session_id": "s1", "hook_event_name": "Stop"},
                     {"OPENAI_BASE_URL": CN})
    assert (ev.provider, ev.region) == ("qwen-cn", "cn")
    ev = parse_event("qwen-code", {"session_id": "s1", "hook_event_name": "Stop"}, {})
    assert (ev.provider, ev.region) == ("qwen", "global")
    ev = parse_event("codex", {"session_id": "s1", "hook_event_name": "Stop"},
                     {"OPENAI_BASE_URL": CN})
    assert (ev.provider, ev.region) == ("", "")


def _ev(name: str, base: str = CN, **fields: object):
    return parse_event("qwen-code", {"session_id": "s1", "cwd": "/repo",
                                     "hook_event_name": name, **fields},
                       {"OPENAI_BASE_URL": base} if base else {})


def _provider_lines(link: Link) -> list[dict]:
    return [ln["payload"] for ln in link.lines
            if ln.get("kind") == "intent" and ln["payload"].get("role") == "provider"]


def test_a_hand_started_qwen_code_session_on_a_provider_turned_off_is_an_incident() -> None:
    link = Link(CN_OFF)
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    car.handle(_ev("UserPromptSubmit", prompt="fix the bug"))
    out = car.handle(_ev("PreToolUse", tool_name="read_file",
                         tool_input={"absolute_path": "/repo/a.py"}, tool_use_id="t1"))
    assert out["allow"] is False and "China (CN) provider" in out["reason"]
    car.handle(_ev("Stop"))
    assert _provider_lines(link) == [{
        "role": "provider", "provider": "qwen-cn", "region": "cn",
        "reason": "Qwen (China) is a China (CN) provider, and those are turned off by your "
                  "team's policy"}]
    # Qwen's own sign-in, allowed
    link = Link(CN_OFF)
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    out = car.handle(_ev("PreToolUse", "", tool_name="read_file",
                         tool_input={"absolute_path": "/repo/a.py"}, tool_use_id="t1"))
    assert out["allow"] is True and _provider_lines(link) == []


# ── nothing starts on it ────────────────────────────────────────────────────
@pytest.fixture
def host_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostKey:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    return HostKey(tmp_path / "host" / "key.json")


def _cn_account(key: HostKey) -> dict:
    return {"id": ACCOUNT_ID, "provider": "qwen-cn", "endpoint": "default",
            "models": {"model": "qwen3-coder-plus"}, "state": "ready",
            "sealed": issued.seal(key.public_b64(), MACHINE, ACCOUNT_ID, KEY)}


class _Plane:
    def __init__(self, commands: list[dict], accounts_: list[dict], policy: dict) -> None:
        self.commands, self.accounts, self.policy = commands, accounts_, policy

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path == "/v1/coding/policy":
            return self.policy
        if path.endswith("/heartbeat"):
            return {"provider_rev": "r-qwen"}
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


def test_new_session_refuses_qwen_code_on_a_provider_turned_off(
        host_key: HostKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "backends", lambda: [])
    monkeypatch.setattr(accounts, "trust_folder", lambda *a: None)
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)
    spawn = {"type": "spawn", "agent": "qwen-code", "cwd": str(tmp_path), "prompt": ""}
    plane = _Plane([{"seq": 1, **spawn, "account": ACCOUNT_ID},
                    {"seq": 2, **spawn, "account": OWN["id"]}], [_cn_account(host_key)], CN_OFF)
    spawner = _Spawner()
    host = Host(plane, machine=MACHINE, backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: [OWN], isdir=lambda p: True, spawner=spawner,
                host_key=host_key)
    host.heartbeat()
    first, second = host.poll_inbox()
    assert first["ok"] is False and "Qwen (China) is a China (CN) provider" in first["error"]
    # Qwen's own sign-in is Qwen's, global: allowed
    assert second["ok"] is True and len(spawner.spawned) == 1
    plane.policy = QWEN_OFF
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001
    plane.commands = [{"seq": 3, **spawn, "account": OWN["id"]}]
    [third] = host.poll_inbox()
    assert third["ok"] is False and "Qwen is turned off" in third["error"]


def test_a_job_running_qwen_code_on_a_provider_turned_off_does_not_start(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounts, "detect", lambda *a, **k: [OWN])
    providers.PLANE.configure(lambda m, p, b: QWEN_OFF if p == "/v1/coding/policy" else {},
                              MACHINE, lambda: None)

    def job(*nodes: dict) -> dict:
        return {"job_id": "j1", "kind": "tree_run",
                "spec": {"nodes": {f"n{i}": n for i, n in enumerate(nodes)}}}

    with pytest.raises(providers.ProviderRefused, match="Qwen is turned off"):
        w.job_env(job({"agent": "qwen-code"}), tmp_path)
    with pytest.raises(providers.ProviderRefused, match="Qwen is turned off"):
        w.job_env(job({"agent": "claude-code", "fallback": "qwen-code"}), tmp_path)
    # a job that does not run Qwen Code is not stopped by its account
    assert w.job_env(job({"agent": "claude-code"}), tmp_path) == {registry.ENV_JOB: "j1"}


# ── what it spent ───────────────────────────────────────────────────────────
def _qwen_line(uuid: str, model: str, **meta: int) -> bytes:
    return json.dumps({"uuid": uuid, "type": "assistant", "model": model,
                       "message": {"role": "model", "parts": [{"text": "hi"}]},
                       "usageMetadata": meta}).encode() + b"\n"


def test_a_qwen_code_transcripts_usage_is_read_in_openais_names(tmp_path: Path) -> None:
    log = tmp_path / "chat.jsonl"
    log.write_bytes(
        _qwen_line("u1", "qwen3-coder-plus", promptTokenCount=100, candidatesTokenCount=20,
                   thoughtsTokenCount=5, totalTokenCount=120, cachedContentTokenCount=40)
        + b'{"uuid":"u2","type":"user","message":{"role":"user","parts":[{"text":"go"}]}}\n'
        + _qwen_line("u3", "qwen3-coder-plus", promptTokenCount=10, candidatesTokenCount=2,
                     totalTokenCount=12, cachedContentTokenCount=0))
    assert transcript.Usage().read(str(log)) == {"qwen3-coder-plus": {
        "prompt_tokens": 110, "completion_tokens": 22,
        "prompt_tokens_details.cached_tokens": 40}}


def test_each_qwen_code_turns_end_sends_its_usage_and_provider(tmp_path: Path) -> None:
    log = tmp_path / "chat.jsonl"
    log.write_bytes(_qwen_line("u1", "qwen3-coder-plus", promptTokenCount=10,
                               candidatesTokenCount=2, cachedContentTokenCount=0))
    link = Link({})
    sent: list[tuple] = []

    async def post_usage(session: str, provider: str, region: str, usage: dict) -> bool:
        sent.append((session, provider, region, usage))
        return True

    link.connector.post_usage = post_usage
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    car.handle(_ev("Stop", transcript_path=str(log), last_assistant_message="done"))
    assert sent == [("s1", "qwen-cn", "cn", {"qwen3-coder-plus": {
        "prompt_tokens": 10, "completion_tokens": 2,
        "prompt_tokens_details.cached_tokens": 0}})]
