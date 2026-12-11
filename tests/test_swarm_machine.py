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

from axor_wrap.swarm.meter import Meter
from axor_wrap.swarm.runtime import Refused, Runtimes, price_table, prompt

from tests.test_swarm_services import FED_PUB, OP_PUB, Swarm, _spec

QWEN = {"id": "claude-code:provider-qwen-ab12", "agent": "claude-code",
        "agents": ["claude-code", "qwen-code"], "provider": "qwen", "endpoint": "coding",
        "state": "ready", "name": "qwen work"}
ROW = (1.0, 4.0, 1.25, 0.1)


@pytest.fixture
def meter():
    m = Meter("http://127.0.0.1:9", "")
    yield m
    m.close()


def _runtimes(meter: Meter, **over) -> Runtimes:
    kw = dict(meter=meter, accounts=lambda: [QWEN], open_key=lambda _a: "sk-qwen-secret",
              price_of=lambda p, m: ROW if (p, m) in (("qwen", "qwen3.7-plus"),
                                                       ("anthropic", "claude-opus-5-5")) else None,
              focus=lambda lane: f"focus of {lane}", origin="git@example:repo.git")
    kw.update(over)
    return Runtimes(**kw)


def test_a_lane_on_a_provider_account_runs_claude_code_behind_the_meter(meter) -> None:
    plan = _runtimes(meter).plan("answers/0#1", {"lane": "answers", "agent": "claude-code",
                                                 "provider": "qwen", "model": "qwen3.7-plus"})
    assert plan.argv[:2] == ["claude", "-p"]
    assert plan.argv[plan.argv.index("--model") + 1] == "qwen3.7-plus"
    assert "focus of answers" in plan.argv[2] and "outbox/pr-answers-0-1-<n>.json" in plan.argv[2]
    assert plan.env["ANTHROPIC_BASE_URL"].startswith(meter.url + "/")
    assert plan.env["ANTHROPIC_SMALL_FAST_MODEL"] == "qwen3.7-plus"
    # the key never reaches the agent: only the meter's route holds it
    assert "sk-qwen-secret" not in json.dumps(plan.env) + " ".join(plan.argv)
    assert plan.route is not None and plan.route.key == "sk-qwen-secret"
    assert plan.route.upstream == "https://coding-intl.dashscope.aliyuncs.com/apps/anthropic"
    assert plan.route.auth == "bearer" and plan.route.price == ROW


def test_qwen_code_runs_on_the_accounts_openai_endpoint(meter) -> None:
    plan = _runtimes(meter).plan("answers/0#1", {"lane": "answers", "agent": "qwen-code",
                                                 "provider": "qwen", "model": "qwen3.7-plus"})
    assert plan.argv[0] == "qwen" and plan.argv[1:3] == ["--auth-type", "openai"]
    assert plan.env["OPENAI_BASE_URL"].startswith(meter.url + "/")
    assert plan.env["OPENAI_MODEL"] == "qwen3.7-plus"
    assert plan.route is not None and plan.route.style == "openai"
    assert plan.route.upstream == "https://coding-intl.dashscope.aliyuncs.com/v1"
    assert ".axor-qwen-defaults.json" in plan.files


@pytest.mark.parametrize("labels, over, why", [
    ({"agent": "claude-code", "provider": "deepseek", "model": "deepseek-flash"}, {},
     "no DeepSeek account"),
    ({"agent": "claude-code", "provider": "qwen", "model": "qwen9-ultra"}, {}, "no price"),
    ({"agent": "codex", "model": "luna"}, {}, "OPENAI_API_KEY"),
    ({"agent": "codex", "provider": "qwen", "model": "luna"}, {}, "OpenAI's API only"),
    ({"agent": "codex"}, {"openai_key": "sk-o"}, "names its model"),
    ({"agent": "codex", "model": "luna"}, {"openai_key": "sk-o"}, "no price for openai luna"),
    ({"agent": "claude-code", "provider": "openai", "model": "gpt-6"}, {"openai_key": "sk-o"},
     "openrouter account"),
    ({"agent": "aider"}, {}, "cannot be metered"),
    ({"agent": "claude-code", "provider": "anthropic", "model": "claude-opus-5-5"}, {},
     "ANTHROPIC_API_KEY"),
    ({"agent": ""}, {}, "no agent command"),
])
def test_what_a_host_cannot_run_as_its_lane_says_is_refused_in_words(
        meter, labels: dict, over: dict, why: str) -> None:
    with pytest.raises(Refused, match=why):
        _runtimes(meter, **over).plan("answers/0#1", {"lane": "answers", **labels})


def test_a_codex_lane_runs_on_openai_behind_the_meter_as_a_provider_of_its_own(meter) -> None:
    from axor_wrap.swarm.meter import PLACEHOLDER_KEY

    rt = _runtimes(meter, openai_key="sk-openai-secret",
                   price_of=lambda p, m: ROW if (p, m) == ("openai", "gpt-6-codex") else None)
    plan = rt.plan("answers/0#1", {"lane": "answers", "agent": "codex", "model": "gpt-6-codex"})
    assert plan.argv[:2] == ["codex", "exec"]
    assert plan.argv[plan.argv.index("-m") + 1] == "gpt-6-codex"
    flags = [plan.argv[i + 1] for i, a in enumerate(plan.argv) if a == "-c"]
    assert 'model_provider="axor"' in flags and 'model_providers.axor.wire_api="responses"' in flags
    assert 'model_providers.axor.env_key="AXOR_METER_KEY"' in flags
    assert "sandbox_workspace_write.network_access=true" in flags     # it pushes its branch
    url = json.loads(next(f for f in flags if f.startswith("model_providers.axor.base_url="))
                     .split("=", 1)[1])
    assert url.startswith(meter.url + "/") and not url.endswith("/v1")   # the upstream's is
    assert plan.env["AXOR_METER_KEY"] == PLACEHOLDER_KEY and "AXOR_METER_URL" not in plan.env
    assert plan.env["OPENAI_API_KEY"] is None and plan.env["CODEX_API_KEY"] is None
    assert "sk-openai-secret" not in json.dumps(plan.env) + " ".join(plan.argv)
    assert plan.route is not None and plan.route.style == "responses"
    assert (plan.route.upstream, plan.route.key) == ("https://api.openai.com/v1",
                                                     "sk-openai-secret")
    # without a meter it talks to OpenAI itself, still by those flags
    plan = _runtimes(None, openai_key="sk-o", price_of=lambda p, m: ROW).plan(
        "answers/0#1", {"lane": "answers", "agent": "codex", "model": "gpt-6-codex"})
    assert 'model_providers.axor.base_url="https://api.openai.com/v1"' in plan.argv
    assert plan.env == {"AXOR_METER_KEY": "sk-o"}


def test_an_anthropic_lane_uses_the_hosts_own_key_and_the_catalog_price(meter) -> None:
    plan = _runtimes(meter, anthropic_key="sk-ant-host").plan(
        "answers/0#1", {"lane": "answers", "agent": "claude-code", "provider": "anthropic",
                        "model": "claude-opus-5-5"})
    assert plan.route is not None and plan.route.key == "sk-ant-host"
    assert plan.route.auth == "x-api-key" and plan.route.price == ROW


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
    exe.write_text("#!/bin/sh\n"
                   "env | grep -E '^(ANTHROPIC_|AXOR_SWARM_AGENT)' | sort > started.env\n"
                   "echo \"$@\" > started.args\n"
                   "exec sleep 600\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)


def test_a_machine_job_serves_as_the_swarms_host_until_it_is_cancelled(
        tmp_path: Path, monkeypatch) -> None:
    from axor_wrap.swarm.machine import SwarmJobError, run_swarm_host, swarm_key

    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path / "host"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-machine")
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
    assert result == {"swarm": "bot", "host": "h1", "agents": 1}
    started = (work / "started.env").read_text()
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:" in started
    assert "sk-ant-machine" not in started and "AXOR_SWARM_AGENT=answers/0#1" in started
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
