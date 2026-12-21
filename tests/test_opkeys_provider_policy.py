"""The team's provider policy and what a session spends (M2/M3).

An admin may turn a provider (DeepSeek, Kimi, …) or a whole region (CN) off
on the plane: this machine then starts nothing on it — a session from the
phone, a job, a tree's fallback — and a session started on it by hand, with
its own ANTHROPIC_BASE_URL, is an incident on the plane (and, enforcing, its
calls are held). What a session spent is read from its transcript, per model,
and sent for the plane to price from its catalog."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from axor_wrap import worker as w
from axor_wrap.agents import operator_keys, parse_event
from axor_wrap.agents.sidecar import Sidecar
from axor_wrap.remote import accounts, providers, terminal, transcript
from axor_wrap.remote.devices import HostKey
from axor_wrap.remote.host import Host
from tests.test_providers import (  # noqa: F401 - fixtures
    ACCOUNT_ID,
    MACHINE,
    _account,
    _Plane,
    _Spawner,
    host_key,
)
from tests.test_refusal_workaround import Link

DEEPSEEK = "https://api.deepseek.com/anthropic"
CN_OFF = {"providers": {"off": [], "regions_off": ["cn"]}}


# ── which provider, which region ────────────────────────────────────────────
def test_a_base_url_is_a_provider_and_a_region() -> None:
    assert providers.of_base("") == ("anthropic", "global")
    assert providers.of_base("https://api.anthropic.com/") == ("anthropic", "global")
    assert providers.of_base(DEEPSEEK) == ("deepseek", "cn")
    assert providers.of_base("https://api.moonshot.cn/anthropic") == ("kimi-cn", "cn")
    assert providers.of_base("https://api.moonshot.ai/anthropic") == ("kimi", "global")
    assert providers.of_base("http://localhost:11434") == ("ollama", "local")
    assert providers.of_base("http://127.0.0.1:9999") == ("custom", "local")
    # an address says nothing of where its data goes: region unknown
    assert providers.of_base("https://gw.example.com/x") == ("custom", "")
    assert providers.of_account({"agent": "codex"}) is None
    assert providers.of_account({"agent": "claude-code"}) == ("anthropic", "global")
    assert providers.of_account({"provider": "deepseek"}) == ("deepseek", "cn")


def test_everything_is_allowed_until_an_admin_turns_it_off() -> None:
    assert providers.refusal(None, "deepseek", "cn") is None
    assert providers.refusal({"skills_off": []}, "deepseek", "cn") is None
    assert providers.refusal({"providers": {"off": ["kimi"]}}, "deepseek", "cn") is None
    assert providers.refusal({"providers": {"off": ["deepseek"]}}, "deepseek", "cn") == \
        "DeepSeek is turned off by your team's policy"
    assert providers.refusal(CN_OFF, "deepseek", "cn") == (
        "DeepSeek is a China (CN) provider, and those are turned off by your team's policy")
    assert providers.refusal(CN_OFF, "custom", "") is None
    assert providers.refusal({"providers": {"off": ["anthropic"]}}, "anthropic", "global") == \
        "Anthropic is turned off by your team's policy"


def test_with_operator_keys_a_provider_turned_off_stays_off_until_signed() -> None:
    from axor_core.kernel.jcs import canonicalize
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(b"\x07" * 32)
    keys = {"op": key.public_key().public_bytes(serialization.Encoding.Raw,
                                                serialization.PublicFormat.Raw).hex()}
    doc = {"kind": "coding_policy", "org": "o", "seq": 2, "rules": None, "skills_team": [],
           "providers": {"off": ["deepseek"], "regions_off": []}}
    sig = key.sign(canonicalize(doc)).hex()
    statement = {"payload": doc, "operator": "op", "sig": sig}
    # the plane turned DeepSeek back on, unsigned: still off here
    out, seq, ok = operator_keys.trusted_policy(keys, {"providers": {"off": [], "regions_off": ["cn"]},
                                                "signed": statement}, 0)
    assert ok and seq == 2
    assert out["providers"] == {"off": ["deepseek"], "regions_off": ["cn"]}
    # nothing signed: what narrows is taken as it is
    out, _, ok = operator_keys.trusted_policy(keys, CN_OFF, 0)
    assert not ok and out["providers"] == CN_OFF["providers"]


# ── nothing starts on a provider turned off ─────────────────────────────────
class _PolicyPlane(_Plane):
    def __init__(self, commands: list[dict], accounts_: list[dict], policy: dict) -> None:
        super().__init__(commands, accounts_)
        self.policy = policy

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path == "/v1/coding/policy":
            self.calls.append((method, path, body))
            return self.policy
        return super().__call__(method, path, body)


def test_a_session_from_the_phone_is_refused_on_a_provider_turned_off(
        host_key: HostKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(terminal, "backends", lambda: [])
    monkeypatch.setattr(accounts, "trust_folder", lambda *a: None)
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)
    spawn = {"type": "spawn", "agent": "claude-code", "cwd": str(tmp_path), "prompt": "",
             "account": ACCOUNT_ID}
    plane = _PolicyPlane([{"seq": 1, **spawn}], [_account(host_key)], CN_OFF)
    spawner = _Spawner()
    host = Host(plane, machine=MACHINE, backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: [], isdir=lambda p: True, spawner=spawner,
                host_key=host_key)
    host.heartbeat()
    [result] = host.poll_inbox()
    assert result["ok"] is False and "China (CN) provider" in result["error"]
    assert spawner.spawned == []
    # turned on again: it starts (asked again after the policy's time)
    plane.policy = {"providers": {"off": [], "regions_off": []}}
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001
    plane.commands = [{"seq": 2, **spawn}]
    assert [r["ok"] for r in host.poll_inbox()] == [True]
    assert len(spawner.spawned) == 1


def test_a_job_on_a_provider_turned_off_does_not_start(host_key: HostKey, tmp_path: Path,  # noqa: F811
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounts, "detect", lambda: [])
    plane = _PolicyPlane([], [_account(host_key)], {"providers": {"off": ["deepseek"]}})
    providers.PLANE.configure(plane, MACHINE, host_key.private)
    providers.PLANE.on_heartbeat({"provider_rev": "r1"})
    job = {"job_id": "job-1", "account_rules": {"defaults": {"claude-code": ACCOUNT_ID}}}
    with pytest.raises(providers.ProviderRefused, match="DeepSeek is turned off"):
        w.job_env(job, tmp_path)
    plane.policy = {}
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001
    assert w.job_env(job, tmp_path)["ANTHROPIC_BASE_URL"] == DEEPSEEK


def test_a_trees_fallback_on_a_provider_turned_off_stops_the_tree(
        host_key: HostKey, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    from axor_wrap.agents.tree import TreeSpecError, fallback_account_env

    monkeypatch.setattr(accounts, "detect", lambda: [])
    plane = _PolicyPlane([], [_account(host_key)], CN_OFF)
    providers.PLANE.configure(plane, MACHINE, host_key.private)
    providers.PLANE.on_heartbeat({"provider_rev": "r1"})
    with pytest.raises(TreeSpecError, match="China \\(CN\\) provider"):
        fallback_account_env(ACCOUNT_ID)


# ── a session started by hand on it: an incident ────────────────────────────
def ev(name: str, base: str = DEEPSEEK, **fields: object):
    return parse_event("claude-code", {"session_id": "s1", "cwd": "/repo",
                                       "hook_event_name": name, **fields},
                       {"ANTHROPIC_BASE_URL": base} if base else {})


def _provider_lines(link: Link) -> list[dict]:
    return [ln["payload"] for ln in link.lines
            if ln.get("kind") == "intent" and ln["payload"].get("role") == "provider"]


def test_a_hand_started_session_on_a_provider_turned_off_is_an_incident() -> None:
    link = Link(CN_OFF)
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    car.handle(ev("UserPromptSubmit", prompt="fix the bug"))
    out = car.handle(ev("PreToolUse", tool_name="Read", tool_input={"file_path": "/repo/a.py"},
                        tool_use_id="t1"))
    assert out["allow"] is False and "China (CN) provider" in out["reason"]
    car.handle(ev("Stop"))
    assert _provider_lines(link) == [{
        "role": "provider", "provider": "deepseek", "region": "cn",
        "reason": "DeepSeek is a China (CN) provider, and those are turned off by your "
                  "team's policy"}]                                     # once, not per event


def test_observing_it_records_the_incident_and_holds_nothing() -> None:
    link = Link({**CN_OFF, "rules": {"allow": [], "mode": "observe"}})
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    out = car.handle(ev("PreToolUse", tool_name="Read", tool_input={"file_path": "/repo/a.py"},
                        tool_use_id="t1"))
    assert out["allow"] is True
    assert [p["provider"] for p in _provider_lines(link)] == ["deepseek"]


def test_an_allowed_provider_is_no_incident() -> None:
    for base in (DEEPSEEK, ""):
        link = Link({"providers": {"off": ["kimi"], "regions_off": []}})
        car = Sidecar("/repo", enforce=True, link_factory=lambda n, link=link: link)
        out = car.handle(ev("PreToolUse", base, tool_name="Read",
                            tool_input={"file_path": "/repo/a.py"}, tool_use_id="t1"))
        assert out["allow"] is True and _provider_lines(link) == []


# ── what a session spent ────────────────────────────────────────────────────
def _assistant(mid: str, model: str, **usage: object) -> bytes:
    return json.dumps({"type": "assistant", "message": {
        "id": mid, "model": model, "content": [], "usage": usage}}).encode() + b"\n"


def test_a_sessions_usage_is_read_once_per_message_as_the_transcript_grows(tmp_path: Path) -> None:
    log = tmp_path / "t.jsonl"
    # one message written a line per content block, each with its usage
    log.write_bytes(_assistant("m1", "deepseek-flash", input_tokens=100, output_tokens=5,
                               cache_read_input_tokens=50)
                    + _assistant("m1", "deepseek-flash", input_tokens=100, output_tokens=20,
                                 cache_read_input_tokens=50)
                    + b'{"type":"user","message":{"content":"hi"}}\n'
                    + _assistant("m2", "<synthetic>", input_tokens=9))
    tally = transcript.Usage()
    assert tally.read(str(log)) == {"deepseek-flash": {
        "input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50}}
    with log.open("ab") as f:
        f.write(_assistant("m3", "deepseek-pro", input_tokens=7, output_tokens=3,
                           cache_creation={"ephemeral_5m_input_tokens": 4},
                           service_tier="standard"))
        f.write(b'{"type":"assistant","message":{"id":"m4"')      # half-written: next time
    assert tally.read(str(log)) == {
        "deepseek-flash": {"input_tokens": 100, "output_tokens": 20,
                           "cache_read_input_tokens": 50},
        "deepseek-pro": {"input_tokens": 7, "output_tokens": 3,
                         "cache_creation.ephemeral_5m_input_tokens": 4}}
    assert tally.read(str(tmp_path / "gone.jsonl")) == {}


def test_each_turns_end_sends_the_sessions_usage_and_provider(tmp_path: Path) -> None:
    log = tmp_path / "t.jsonl"
    log.write_bytes(_assistant("m1", "deepseek-flash", input_tokens=10, output_tokens=2))
    link = Link({})
    sent: list[tuple] = []

    async def post_usage(session: str, provider: str, region: str, usage: dict) -> bool:
        sent.append((session, provider, region, usage))
        return True

    link.connector.post_usage = post_usage
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: link)
    car.handle(ev("Stop", transcript_path=str(log), last_assistant_message="done"))
    assert sent == [("s1", "deepseek", "cn",
                     {"deepseek-flash": {"input_tokens": 10, "output_tokens": 2}})]


# ── a skill eval says which provider and model ran ──────────────────────────
def test_a_skill_eval_report_names_its_provider_and_model() -> None:
    report = {"agent": "claude-code", "model": "", "overall": {"arms": []}}
    out = w.price_unknown(report, {"ANTHROPIC_BASE_URL": DEEPSEEK,
                                   "ANTHROPIC_MODEL": "deepseek-flash"})
    assert out["pricing"] == {"provider": "deepseek", "model": "deepseek-flash"}
    assert out["price"] == "unknown"
    out = w.price_unknown({**report, "model": "claude-sonnet-4-5"}, {})
    assert out["pricing"] == {"provider": "anthropic", "model": "claude-sonnet-4-5"}
    assert "price" not in out
