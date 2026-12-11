"""The host's spend meter: a local proxy between its agents and the model
provider (plan M9/M13 — spend limits need a number the agent cannot write).

The provider key is the host's alone. Each agent gets ``ANTHROPIC_BASE_URL``
pointing at this proxy with a token of its own and a placeholder key; the
proxy adds the real key, forwards the request, reads the ``usage`` the
provider returns (whole responses and server-sent event streams) and prices
it from a table. What an agent reports about itself is never counted.

Prices are USD per million tokens (input, output, cache write, cache read).
The built-in table is the first-party API's list price; an operator whose
account pays other rates passes their own table (``--prices``). A model the
table does not know is charged at its most expensive row — guessing low would
let an agent spend past the limit by naming a model.
"""
from __future__ import annotations

import json
import math
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# (input, output, cache write, cache read) — USD per 1M tokens
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 10.0, 0.20),
    "claude-mythos-5-2": (8.0, 40.0, 10.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 12.5, 1.0),
    "claude-mythos-5-1": (10.0, 50.0, 12.5, 1.0),
    "claude-fable-5": (10.0, 50.0, 12.5, 1.0),
    "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 6.25, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 2.5, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 3.75, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 1.25, 0.10),
}
# a prompt over this many tokens is billed at a higher rate: (threshold, factor)
LONG: dict[str, tuple[int, float]] = {"claude-haiku-5-5": (100_000, 5.0)}
FAST = 2.0          # fast mode (usage.speed == "fast") is billed at twice the rate
_HOP = {"host", "content-length", "connection", "transfer-encoding", "keep-alive",
        "x-api-key", "authorization", "accept-encoding"}
PLACEHOLDER_KEY = "metered-by-axor-host"


def _say(text: str) -> None:
    print(f"[axor swarm meter] {text}", file=sys.stderr, flush=True)


def price(usage: Mapping, model: str, prices: Mapping[str, tuple] = PRICES) -> float:
    """USD for one response's ``usage``."""
    row = prices.get(model)
    if row is None:
        # a dated or unknown id: its family's row if one prefixes it, else the dearest
        row = next((r for m, r in prices.items() if model.startswith(m)), None) \
            or max(prices.values(), key=lambda r: r[1])
    inp, out, write, read = row
    prompt = sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    over, factor = next((v for m, v in LONG.items() if model.startswith(m)), (0, 1.0))
    usd = (int(usage.get("input_tokens") or 0) * inp
           + int(usage.get("output_tokens") or 0) * out
           + int(usage.get("cache_creation_input_tokens") or 0) * write
           + int(usage.get("cache_read_input_tokens") or 0) * read) / 1_000_000
    usd *= factor if over and prompt > over else 1.0
    return usd * (FAST if usage.get("speed") == "fast" else 1.0)


class Meter:
    """Tokens → agents, and what each agent's requests cost so far."""

    def __init__(self, upstream: str, api_key: str, *, ledger: Path | None = None,
                 prices: Mapping[str, tuple] | None = None, host: str = "127.0.0.1",
                 port: int = 0, timeout: float = 600.0) -> None:
        self.upstream, self.api_key = upstream.rstrip("/"), api_key
        self.prices = dict(prices or PRICES)
        self.ledger, self.timeout = ledger, timeout
        self._lock = threading.Lock()
        self._agents: dict[str, str] = {}          # token -> agent
        self._usd: dict[str, float] = {}           # agent -> USD so far
        self._tokens: dict[str, int] = {}          # agent -> tokens so far, all kinds
        # the swarm's budget is out: no call goes upstream before this time
        # (the controller renews it each tick while out, so it lapses by itself)
        self.hold_until = 0.0
        self.clock = time.time                     # the host's clock (a test's own)
        if ledger is not None and ledger.exists():
            # a restarted host keeps counting from where it stopped
            self._usd = {str(k): float(v) for k, v in json.loads(ledger.read_text()).items()}
        self.server = ThreadingHTTPServer((host, port), _handler(self))
        self.server.daemon_threads = True
        self.url = f"http://{host}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self, agent: str) -> dict[str, str | None]:
        """What the agent's process gets: the proxy, its own token, and no key
        of the host's (``None`` removes a variable)."""
        token = secrets.token_urlsafe(18)
        with self._lock:
            self._agents[token] = agent
        return {"ANTHROPIC_BASE_URL": f"{self.url}/{token}",
                "ANTHROPIC_API_KEY": PLACEHOLDER_KEY, "ANTHROPIC_AUTH_TOKEN": None}

    def agent(self, token: str) -> str | None:
        with self._lock:
            return self._agents.get(token)

    def add(self, agent: str, usd: float, tokens: int = 0) -> None:
        with self._lock:
            self._usd[agent] = self._usd.get(agent, 0.0) + usd
            self._tokens[agent] = self._tokens.get(agent, 0) + tokens
            snapshot = dict(self._usd)
        if self.ledger is not None:
            tmp = self.ledger.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot))
            tmp.replace(self.ledger)

    def usd_cents(self, agent: str) -> int | None:
        """Cents spent so far, rounded up; None when it never called the provider."""
        with self._lock:
            usd = self._usd.get(agent)
        return None if usd is None else math.ceil(usd * 100 - 1e-9)

    def tokens(self, agent: str) -> int | None:
        """Tokens its calls used so far (input, output, cache); None before any."""
        with self._lock:
            return self._tokens.get(agent)

    def hold(self, until: float) -> None:
        """Refuse every call until then: the swarm spent its budget. Agents
        stay alive and keep their work; they only cannot spend more."""
        self.hold_until = max(self.hold_until, until)

    def held(self) -> bool:
        return self.clock() < self.hold_until

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _handler(meter: Meter) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib's name
            pass

        def _forward(self) -> None:
            token, _, rest = self.path.lstrip("/").partition("/")
            agent = meter.agent(token)
            if agent is None:
                self.send_error(403, "unknown agent token")
                return
            size = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(size) if size else None
            if meter.held():
                # the provider's own shape for a limit hit, so an SDK backs off
                data = json.dumps({"type": "error", "error": {
                    "type": "rate_limit_error",
                    "message": "the swarm's budget is out: no model calls until "
                               "spend falls under its limits"}}).encode()
                self.send_response(429)
                self.send_header("content-type", "application/json")
                self.send_header("retry-after", "60")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
            headers["x-api-key"] = meter.api_key
            req = urllib.request.Request(f"{meter.upstream}/{rest}", data=body,
                                         headers=headers, method=self.command)
            try:
                resp = urllib.request.urlopen(req, timeout=meter.timeout)  # noqa: S310
            except urllib.error.HTTPError as err:
                resp = err                      # an error status: passed on, never priced
            except (urllib.error.URLError, TimeoutError) as err:
                self.send_error(502, f"provider unreachable: {err}")
                return
            with resp:
                status = resp.status if hasattr(resp, "status") else resp.code
                self.send_response(status)
                for k, v in resp.headers.items():
                    if k.lower() not in _HOP:
                        self.send_header(k, v)
                self.end_headers()
                stream = "text/event-stream" in (resp.headers.get("content-type") or "")
                usd, tokens = (_relay_stream if stream else _relay_whole)(
                    resp, self.wfile, meter)
            if 200 <= status < 300 and (usd or tokens):
                meter.add(agent, usd, tokens)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _forward

    return Handler


def _count(usage: Mapping) -> int:
    return sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens"))


def _relay_whole(resp, out, meter: Meter) -> tuple[float, int]:
    data = resp.read()
    out.write(data)
    try:
        doc = json.loads(data)
    except ValueError:
        return 0.0, 0
    usage = doc.get("usage") if isinstance(doc, dict) else None
    if not isinstance(usage, dict):
        return 0.0, 0
    return price(usage, str(doc.get("model", "")), meter.prices), _count(usage)


def _relay_stream(resp, out, meter: Meter) -> tuple[float, int]:
    """Pass the events on as they come; message_start carries the input side
    of ``usage``, each message_delta the output tokens so far."""
    model, usage = "", {}
    for line in resp:
        out.write(line)
        out.flush()
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:])
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "message_start":
            msg = event.get("message") or {}
            model = str(msg.get("model", ""))
            usage.update(msg.get("usage") or {})
        elif event.get("type") == "message_delta":
            usage.update({k: v for k, v in (event.get("usage") or {}).items()
                          if v is not None})
    return (price(usage, model, meter.prices), _count(usage)) if usage else (0.0, 0)


def load_prices(path: Path) -> dict[str, tuple[float, float, float, float]]:
    """An operator's table: {"model": [input, output, cache_write, cache_read]}."""
    raw = json.loads(path.read_text())
    return {str(m): tuple(float(x) for x in row) for m, row in raw.items()}  # type: ignore[misc]


__all__ = ["FAST", "LONG", "PLACEHOLDER_KEY", "PRICES", "Meter", "load_prices", "price"]
