"""The host's spend meter against a fake provider: no network beyond localhost."""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from axor_wrap.swarm.launcher import ProcessLauncher
from axor_wrap.swarm.meter import PLACEHOLDER_KEY, PRICES, Meter, price

REAL_KEY = "sk-host-only"


class Provider:
    """Answers /v1/messages like the Messages API, whole or as events."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.usage = {"input_tokens": 1_000_000, "output_tokens": 100_000}
        self.status = 200
        provider = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.seen.append({"path": self.path, "key": self.headers.get("x-api-key"),
                                      "auth": self.headers.get("authorization"), "body": body})
                if provider.status != 200:
                    self.send_response(provider.status)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"type":"error","usage":{"output_tokens":999999}}')
                    return
                model = body["model"]
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    u = provider.usage
                    events = [
                        {"type": "message_start", "message": {"model": model, "usage": {
                            **{k: v for k, v in u.items() if k != "output_tokens"},
                            "output_tokens": 1}}},
                        {"type": "content_block_delta", "delta": {"text": "hi"}},
                        {"type": "message_delta", "usage": {"output_tokens": u["output_tokens"]}},
                        {"type": "message_stop"}]
                    for e in events:
                        self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
                    return
                out = json.dumps({"model": model, "content": [], "usage": provider.usage}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def provider():
    p = Provider()
    yield p
    p.server.shutdown()


@pytest.fixture
def meter(provider, tmp_path: Path):
    m = Meter(provider.url, REAL_KEY, ledger=tmp_path / "meter.json")
    yield m
    m.close()


def _call(env: dict, *, model: str = "claude-opus-5-5", stream: bool = False,
          path: str = "/v1/messages") -> bytes:
    req = urllib.request.Request(
        env["ANTHROPIC_BASE_URL"] + path, method="POST",
        data=json.dumps({"model": model, "max_tokens": 10, "stream": stream,
                         "messages": []}).encode(),
        headers={"content-type": "application/json", "x-api-key": env["ANTHROPIC_API_KEY"]})
    with urllib.request.urlopen(req) as resp:   # noqa: S310 - localhost
        return resp.read()


def test_agent_call_through_the_meter_carries_the_host_key_and_is_priced(meter, provider) -> None:
    env = meter.env("answers/0#1")
    assert env["ANTHROPIC_API_KEY"] == PLACEHOLDER_KEY and env["ANTHROPIC_AUTH_TOKEN"] is None
    _call(env)
    assert provider.seen[0]["key"] == REAL_KEY and provider.seen[0]["path"] == "/v1/messages"
    # 1M input at $4 + 100k output at $20/M = $6
    assert meter.usd_cents("answers/0#1") == 600
    assert meter.usd_cents("answers/1#1") is None


def test_streamed_response_is_relayed_whole_and_priced_from_its_events(meter, provider) -> None:
    provider.usage = {"input_tokens": 10_000, "output_tokens": 50_000,
                      "cache_read_input_tokens": 1_000_000,
                      "cache_creation_input_tokens": 100_000}
    env = meter.env("answers/0#1")
    body = _call(env, stream=True)
    assert b"message_stop" in body and b'"text": "hi"' in body
    want = price(provider.usage, "claude-opus-5-5")   # 0.04 + 1.0 + 0.2 + 0.5
    assert want == pytest.approx(1.74)
    assert meter.usd_cents("answers/0#1") == 174


def test_unknown_token_is_refused_and_an_error_status_is_never_priced(meter, provider) -> None:
    with pytest.raises(urllib.error.HTTPError) as err:
        _call({"ANTHROPIC_BASE_URL": f"{meter.url}/forged", "ANTHROPIC_API_KEY": "x"})
    assert err.value.code == 403 and provider.seen == []
    provider.status = 429
    env = meter.env("answers/0#1")
    with pytest.raises(urllib.error.HTTPError) as err:
        _call(env)
    assert err.value.code == 429 and meter.usd_cents("answers/0#1") is None


def test_a_model_the_table_does_not_know_is_charged_at_the_dearest_row(meter, provider) -> None:
    env = meter.env("answers/0#1")
    _call(env, model="claude-made-up-9")
    dearest = max(PRICES.values(), key=lambda r: r[1])
    assert meter.usd_cents("answers/0#1") == round((dearest[0] + dearest[1] / 10) * 100)


def test_fast_mode_and_a_long_haiku_prompt_cost_more() -> None:
    usage = {"input_tokens": 200_000, "output_tokens": 0}
    assert price(usage, "claude-haiku-5-5") == pytest.approx(0.02 * 5)
    assert price({**usage, "speed": "fast"}, "claude-opus-5-5") == pytest.approx(0.8 * 2)


def test_a_restarted_host_keeps_counting_from_its_ledger(provider, tmp_path: Path) -> None:
    first = Meter(provider.url, REAL_KEY, ledger=tmp_path / "meter.json")
    _call(first.env("answers/0#1"))
    first.close()
    again = Meter(provider.url, REAL_KEY, ledger=tmp_path / "meter.json")
    try:
        _call(again.env("answers/0#1"))
        assert again.usd_cents("answers/0#1") == 1200
    finally:
        again.close()


def test_launched_agent_gets_the_meter_url_and_never_the_host_key(
        meter, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", REAL_KEY)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-token")
    script = ("import json, os; print(json.dumps({k: os.environ.get(k) for k in "
              "('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL')}))")
    launcher = ProcessLauncher([sys.executable, "-c", script], tmp_path, env_for=meter.env)
    launcher.start("answers/0#1", {"lane": "answers"}, "v1")
    launcher._procs["answers/0#1"].wait(10)
    seen = json.loads((launcher.workdir("answers/0#1") / "agent.log").read_text())
    assert seen["ANTHROPIC_API_KEY"] == PLACEHOLDER_KEY
    assert seen["ANTHROPIC_AUTH_TOKEN"] is None
    assert seen["ANTHROPIC_BASE_URL"].startswith(meter.url + "/")


def test_host_cli_refuses_to_run_without_a_meter_key_unless_told(
        tmp_path: Path, monkeypatch, capsys) -> None:
    from axor_wrap.cli import main

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    code = main(["swarm", "host", "--name", "h1", "--federation", "00" * 32, "--swarm", "bot",
                 "--dir", str(tmp_path), "--run", "true", "--operator", "11" * 32])
    assert code == 2 and "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_meter_counts_tokens_and_a_hold_refuses_calls_until_it_lapses(meter, provider) -> None:
    env = meter.env("answers/0#1")
    _call(env)
    assert meter.tokens("answers/0#1") == 1_100_000 and meter.tokens("answers/1#1") is None
    now = {"t": 100.0}
    meter.clock = lambda: now["t"]
    meter.hold(130)
    with pytest.raises(urllib.error.HTTPError) as err:
        _call(env)
    body = json.loads(err.value.read())
    assert err.value.code == 429 and body["error"]["type"] == "rate_limit_error"
    assert len(provider.seen) == 1 and meter.usd_cents("answers/0#1") == 600
    now["t"] = 131
    _call(env)
    assert len(provider.seen) == 2
