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


class OpenAIProvider:
    """Answers /v1/chat/completions like an OpenAI-compatible endpoint (Qwen's)."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        provider = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.seen.append({"auth": self.headers.get("authorization"),
                                      "key": self.headers.get("x-api-key"), "body": body,
                                      "path": self.path})
                usage = {"prompt_tokens": 1_000_000, "completion_tokens": 100_000,
                         "prompt_tokens_details": {"cached_tokens": 400_000}}
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    chunks = [{"model": body["model"], "choices": [{"delta": {"content": "hi"}}]}]
                    if (body.get("stream_options") or {}).get("include_usage"):
                        chunks.append({"model": body["model"], "choices": [], "usage": usage})
                    for c in chunks:
                        self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                out = json.dumps({"model": body["model"], "choices": [],
                                  "usage": usage}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_a_provider_route_takes_its_own_key_header_model_and_catalog_price(
        meter, provider) -> None:
    from axor_wrap.swarm.meter import Route

    route = Route(provider.url, "sk-qwen", auth="bearer", model="qwen3.7-max[1m]",
                  price=(1.0, 4.0, 1.25, 0.1))
    env = meter.env("answers/0#1", route)
    # Claude Code fills every model slot with the lane's model
    assert env["ANTHROPIC_MODEL"] == env["ANTHROPIC_SMALL_FAST_MODEL"] == "qwen3.7-max[1m]"
    _call(env, model="qwen3.7-max")
    assert provider.seen[0]["auth"] == "Bearer sk-qwen" and provider.seen[0]["key"] is None
    # 1M input at $1 + 100k output at $4/M = $1.40, from the catalog row, not the table
    assert meter.usd_cents("answers/0#1") == 140
    with pytest.raises(urllib.error.HTTPError) as err:
        _call(env, model="claude-fable-5-2")         # a dearer model than its lane's
    assert err.value.code == 403 and "qwen3.7-max" in json.loads(err.value.read())[
        "error"]["message"]
    assert len(provider.seen) == 1


def test_an_openai_route_prices_whole_and_streamed_answers_and_asks_for_the_usage(
        meter) -> None:
    from axor_wrap.swarm.meter import Route

    up = OpenAIProvider()
    try:
        route = Route(up.url + "/v1", "sk-qwen", auth="bearer", style="openai",
                      model="qwen3.7-plus", price=(1.0, 4.0, 1.25, 0.1))
        env = meter.env("answers/0#1", route)
        assert env["OPENAI_MODEL"] == "qwen3.7-plus"
        assert env["OPENAI_API_KEY"] == PLACEHOLDER_KEY
        for stream in (False, True):
            req = urllib.request.Request(
                env["OPENAI_BASE_URL"] + "/chat/completions", method="POST",
                data=json.dumps({"model": "qwen3.7-plus", "stream": stream,
                                 "messages": []}).encode(),
                headers={"content-type": "application/json",
                         "authorization": f"Bearer {env['OPENAI_API_KEY']}"})
            with urllib.request.urlopen(req) as resp:   # noqa: S310 - localhost
                resp.read()
        assert all(s["auth"] == "Bearer sk-qwen" for s in up.seen)
        # the upstream's own base ("…/v1") and the client's path after it, once
        assert [s["path"] for s in up.seen] == ["/v1/chat/completions"] * 2
        assert up.seen[1]["body"]["stream_options"] == {"include_usage": True}
        # each: 600k input at $1 + 400k cached at $0.10 + 100k output at $4 = $1.04
        assert meter.usd_cents("answers/0#1") == 208
        assert meter.tokens("answers/0#1") == 2 * 1_100_000
    finally:
        up.server.shutdown()


class ResponsesProvider:
    """Answers /v1/responses like OpenAI's Responses API (what Codex calls)."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        provider = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider.seen.append({"auth": self.headers.get("authorization"),
                                      "path": self.path, "body": body})
                usage = {"input_tokens": 1_000_000, "output_tokens": 100_000,
                         "input_tokens_details": {"cached_tokens": 400_000},
                         "output_tokens_details": {"reasoning_tokens": 60_000}}
                done = {"model": body["model"] + "-2026-05-01", "usage": usage}
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for e in ({"type": "response.created", "response": {"model": body["model"]}},
                              {"type": "response.output_text.delta", "delta": "hi"},
                              {"type": "response.completed", "response": done}):
                        self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
                    return
                out = json.dumps(done).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_a_codex_route_prices_the_responses_api_whole_and_streamed(meter) -> None:
    from axor_wrap.swarm.meter import Route

    up = ResponsesProvider()
    try:
        route = Route(up.url + "/v1", "sk-openai", auth="bearer", style="responses",
                      model="gpt-6-codex", price=(1.0, 4.0, 1.25, 0.1))
        env = meter.env("answers/0#1", route)
        assert env["AXOR_METER_KEY"] == PLACEHOLDER_KEY and env["OPENAI_API_KEY"] is None
        for stream in (False, True):
            req = urllib.request.Request(
                env["AXOR_METER_URL"] + "/responses", method="POST",
                data=json.dumps({"model": "gpt-6-codex", "stream": stream,
                                 "input": "hi"}).encode(),
                headers={"content-type": "application/json",
                         "authorization": f"Bearer {env['AXOR_METER_KEY']}"})
            with urllib.request.urlopen(req) as resp:   # noqa: S310 - localhost
                resp.read()
        assert [s["path"] for s in up.seen] == ["/v1/responses"] * 2
        assert all(s["auth"] == "Bearer sk-openai" for s in up.seen)
        assert "stream_options" not in up.seen[1]["body"]       # not the Responses API's
        # each: 600k input at $1 + 400k cached at $0.10 + 100k output at $4 = $1.04
        assert meter.usd_cents("answers/0#1") == 208
        assert meter.tokens("answers/0#1") == 2 * 1_100_000
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(urllib.request.Request(  # noqa: S310 - localhost
                env["AXOR_METER_URL"] + "/responses", method="POST",
                data=json.dumps({"model": "gpt-6-pro", "input": "hi"}).encode(),
                headers={"content-type": "application/json"}))
        assert err.value.code == 403 and len(up.seen) == 2
    finally:
        up.server.shutdown()
