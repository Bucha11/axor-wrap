"""A swarm host on a connected machine: what it starts for each lane (agent,
provider account, model, behind the meter) and the ``swarm_host`` job."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from axor_wrap.swarm.runtime import Refused, Runtimes, price_table, prompt
from axor_wrap.swarm.spend import Prices

from tests.test_swarm_services import FED_PUB, OP_PUB, Swarm, _spec

QWEN = {"id": "claude-code:provider-qwen-ab12", "agent": "claude-code",
        "agents": ["claude-code", "qwen-code"], "provider": "qwen", "endpoint": "coding",
        "state": "ready", "name": "qwen work"}
CLAUDE = {"id": "claude-code:.claude", "agent": "claude-code", "name": "personal",
          "standard": True, "dir": "/home/u/.claude"}
CLAUDE_WORK = {"id": "claude-code:.claude-work", "agent": "claude-code", "name": "work",
               "standard": False, "dir": "/home/u/.claude-work"}
CODEX = {"id": "codex:.codex", "agent": "codex", "name": "personal", "standard": True,
         "dir": "/home/u/.codex"}
ROW = (1.0, 4.0, 1.25, 0.1)
PRICES = Prices({("qwen", "qwen3.7-plus"): ROW, ("anthropic", "claude-opus-5-5"): ROW,
                 ("openai", "gpt-6-codex"): ROW})


def _env_of(account: dict, agent: str) -> dict:
    if account.get("provider"):          # the key opened in memory, as spawn_env does
        return {"ANTHROPIC_BASE_URL": "https://qwen.example/apps/anthropic",
                "ANTHROPIC_AUTH_TOKEN": "sk-qwen-opened", "ANTHROPIC_MODEL": "qwen3.7-plus"}
    return {} if account.get("standard") else {"CLAUDE_CONFIG_DIR": account["dir"]}


def _runtimes(**over) -> Runtimes:
    kw = dict(prices=PRICES, signins=lambda: [CLAUDE_WORK, CLAUDE, CODEX],
              accounts=lambda: [QWEN], env_of=_env_of,
              focus=lambda lane: f"focus of {lane}", origin="git@example:repo.git")
    kw.update(over)
    return Runtimes(**kw)


def test_a_lane_with_no_provider_runs_on_the_machines_own_sign_in() -> None:
    plan = _runtimes().plan("answers/0#1", {"lane": "answers", "agent": "claude-code",
                                            "model": "claude-opus-5-5"})
    assert plan.argv[:2] == ["claude", "-p"]
    assert plan.argv[plan.argv.index("--model") + 1] == "claude-opus-5-5"
    assert "--settings" in plan.argv                      # the axor hooks: the sidecar sees it
    assert "focus of answers" in plan.argv[2] and "outbox/pr-answers-0-1-<n>.json" in plan.argv[2]
    # its own folder: the subscription its person signed in with, nothing set
    assert plan.env == {}
    assert (plan.agent, plan.provider, plan.model) == ("claude-code", "anthropic",
                                                       "claude-opus-5-5")
    # anthropic named: the same sign-in
    named = _runtimes().plan("answers/0#1", {"lane": "answers", "agent": "claude-code",
                                             "provider": "anthropic"})
    assert named.env == {} and named.provider == "anthropic"


def test_a_lane_on_a_provider_runs_on_the_machines_account_for_it() -> None:
    plan = _runtimes().plan("answers/0#1", {"lane": "answers", "agent": "claude-code",
                                            "provider": "qwen"})
    assert plan.env["ANTHROPIC_BASE_URL"] == "https://qwen.example/apps/anthropic"
    assert (plan.provider, plan.model) == ("qwen", "qwen3.7-plus")   # the account's default
    q = _runtimes().plan("answers/0#1", {"lane": "answers", "agent": "qwen-code",
                                         "provider": "qwen", "model": "qwen3.7-plus"})
    assert q.argv[0] == "qwen" and q.argv[1:3] == ["--auth-type", "openai"]
    assert ".axor-qwen-defaults.json" in q.files


def test_a_codex_lane_runs_on_its_chatgpt_sign_in_and_may_push() -> None:
    plan = _runtimes().plan("answers/0#1", {"lane": "answers", "agent": "codex",
                                            "model": "gpt-6-codex"})
    assert plan.argv[:2] == ["codex", "exec"] and plan.env == {}
    assert plan.argv[2:4] == ["-c", "sandbox_workspace_write.network_access=true"]
    assert (plan.provider, plan.model) == ("openai", "gpt-6-codex")


@pytest.mark.parametrize("labels, over, why", [
    ({"agent": "claude-code", "provider": "deepseek"}, {}, "no DeepSeek account"),
    ({"agent": "qwen-code"}, {"accounts": list}, "qwen-code is not signed in"),
    ({"agent": "codex"}, {"signins": lambda: [CLAUDE]}, "codex is not signed in"),
    ({"agent": "claude-code"}, {"prices": Prices({})}, "prices nothing of anthropic"),
    ({"agent": "aider"}, {}, "no agent 'aider'"),
    ({"agent": ""}, {}, "no agent command"),
])
def test_what_a_host_cannot_run_as_its_lane_says_is_refused_in_words(
        labels: dict, over: dict, why: str) -> None:
    with pytest.raises(Refused, match=why):
        _runtimes(**over).plan("answers/0#1", {"lane": "answers", **labels})


def test_a_provider_the_team_turned_off_is_refused() -> None:
    def refuse(account: dict, agent: str) -> None:
        if account.get("provider") == "qwen":
            raise ValueError("the team turned Qwen off")

    with pytest.raises(Refused, match="turned Qwen off"):
        _runtimes(refuse=refuse).plan("a/0#1", {"lane": "a", "agent": "claude-code",
                                                "provider": "qwen"})


def test_the_catalog_is_read_as_prices_and_a_model_without_one_has_none() -> None:
    table = price_table({"providers": [
        {"id": "qwen", "models": [
            {"id": "qwen3.7-max", "price": {"input": 1.2, "output": 6, "cache_read": 0.24}},
            {"id": "qwen4-max", "price": None},
            {"id": "deepseek-flash[1m]", "price": {"input": 0.2, "output": 0.8}}]}]})
    assert table[("qwen", "qwen3.7-max")] == (1.2, 6.0, 1.2, 0.24)
    assert ("qwen", "qwen4-max") not in table
    assert table[("qwen", "deepseek-flash")] == table[("qwen", "deepseek-flash[1m]")]


def test_the_prompt_names_the_protocol_whatever_model_runs_it() -> None:
    text = prompt("answers/0#1", "answers", "", "o")
    assert "agent/answers-0-1-<n>" in text and "inbox/" in text and "probe-" in text


def test_a_spawn_the_host_cannot_run_holds_its_slot_and_tells_the_operator_once(
        monkeypatch) -> None:
    sw = Swarm()
    for launcher in sw.launchers.values():
        real = launcher.start

        def start(agent: str, labels: dict, version: str, real=real) -> None:
            if labels["lane"] == "safety":
                raise Refused("this machine has no Qwen account claude-code can use")
            real(agent, labels, version)

        monkeypatch.setattr(launcher, "start", start)
    for t in range(0, 40, 5):
        sw.round(t)
    report = sw.plane.reports[-1]
    assert report["slots"]["safety/0"]["attempt"] == 1          # held, not respawned
    inbox = [e for r in sw.plane.reports for e in r.get("inbox", [])
             if e.get("kind") == "spawn_refused"]
    assert len(inbox) == 1 and "Qwen account" in inbox[0]["reason"]
    levels = [(e["agent"], e["level"]) for r in sw.plane.reports for e in r.get("exceptions", [])]
    assert levels == [("safety/0#1", "REFUSED")]


# ── the machine's job ────────────────────────────────────────────────────────

def _fake_claude(bin_dir: Path) -> None:
    """`claude` that records how it was started and waits to be stopped."""
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    # what its hook would do: name its transcript, where its usage is written
    line = json.dumps({"type": "assistant", "message": {
        "id": "m1", "model": "claude-opus-5-5", "role": "assistant",
        "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}}})
    exe.write_text("#!/bin/sh\n"
                   "env | grep -E '^(ANTHROPIC_|AXOR_SWARM_AGENT|CLAUDE_CONFIG_DIR)' "
                   "| sort > started.env\n"
                   f"echo '{line}' > session.jsonl\n"
                   "echo \"$PWD/session.jsonl\" >> \"$AXOR_SWARM_TRANSCRIPTS\"\n"
                   "echo \"$@\" > started.args\n"
                   "exec sleep 600\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)


def test_a_machine_job_serves_as_the_swarms_host_until_it_is_cancelled(
        tmp_path: Path, monkeypatch) -> None:
    from axor_wrap.swarm.machine import SwarmJobError, run_swarm_host, swarm_key

    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path / "host"))
    # the machine's own Claude sign-in: its agents run on that subscription
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    _fake_claude(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _signer, pub = swarm_key()
    lanes = [{"name": "answers", "replicas": 1, "focus": "make the answers right",
              "agent": "claude-code", "provider": "anthropic", "model": "claude-opus-5-5"}]
    sw = Swarm(lanes=lanes, host_keys={"h1": pub}, pools=[
        {"name": "a", "hosts": ["h1"], "slots_per_host": 2}])
    sw.dead = {"h1", "h2"}                       # the harness's own hosts stay out of it
    sw.plane.spec = _spec(lanes=lanes, host_keys={"h1": pub},
                          pools=[{"name": "a", "hosts": ["h1"], "slots_per_host": 2}])

    def http(method: str, path: str, body: dict | None) -> dict:
        if path == "/v1/models/catalog":
            return {"providers": [{"id": "anthropic", "models": [
                {"id": "claude-opus-5-5", "price": {"input": 4, "output": 20}}]}]}
        return sw.plane.http(method, path, body)

    clock = {"t": 0, "steps": 0}

    def sleep(_s: float) -> None:          # the other parties move while the host waits
        time.sleep(0.02)
        clock["t"] += 5
        clock["steps"] += 1
        sw.round(clock["t"])

    job = {"spec": {"swarm": "bot", "federation": FED_PUB, "operators": [OP_PUB],
                    "origin": str(origin)}}
    work = tmp_path / "host" / "swarms" / "bot" / "answers_0-1"

    def cancelled() -> bool:
        # until its agent has started (a real process: give it a moment), or long past it
        if (work / "started.args").exists():
            clock.setdefault("seen", clock["steps"])
        return clock["steps"] >= clock.get("seen", 200) + 2 or clock["steps"] >= 400

    result = run_swarm_host(job, tmp_path, http=http, machine="h1", private=lambda: None,
                            cancelled=cancelled, now=lambda: clock["t"], sleep=sleep)
    # what it spent, from its transcript: 1M in at $4 + 100k out at $20 = $6
    assert result == {"swarm": "bot", "host": "h1", "agents": 1, "usd_cents": 600,
                      "tokens": 1_100_000}
    started = (work / "started.env").read_text()
    # straight to its provider on the machine's own sign-in: no proxy, no key set
    assert "127.0.0.1" not in started and "CLAUDE_CONFIG_DIR" not in started
    assert "AXOR_SWARM_AGENT=answers/0#1" in started
    assert "make the answers right" in (work / "started.args").read_text()
    assert (work / "repo" / ".git").is_dir()          # its own clone of the swarm's repo

    # a spec that pins another key for this machine, or leaves it out, is not served
    sw.plane.spec = _spec(lanes=lanes, host_keys={"h1": "ab" * 32},
                          pools=[{"name": "a", "hosts": ["h1"], "slots_per_host": 2}])
    with pytest.raises(SwarmJobError, match="another key"):
        run_swarm_host(job, tmp_path, http=http, machine="h1", private=lambda: None,
                       cancelled=lambda: True)
    with pytest.raises(SwarmJobError, match="none of"):
        run_swarm_host(job, tmp_path, http=http, machine="h9", private=lambda: None,
                       cancelled=lambda: True)
    with pytest.raises(SwarmJobError, match="not signed"):
        run_swarm_host({"spec": {**job["spec"], "operators": [FED_PUB]}}, tmp_path, http=http,
                       machine="h1", private=lambda: None, cancelled=lambda: True)
