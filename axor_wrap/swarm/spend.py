"""What each swarm agent spent, read where axor already reads it.

A swarm agent is an ordinary axor session: started on the machine's own
sign-in (Claude, ChatGPT, Qwen) or on one of its provider accounts, with the
axor hooks, so the sidecar sees every call. Its spend comes from the same
place the sidecar's usage report does — the agent's transcript
(``axor_wrap.remote.transcript.Usage``: each assistant message's ``usage``,
per model) — and, for Codex, whose transcript is not read for it, the
``turn.completed`` usage its ``exec --json`` prints. Nothing stands between
the agent and its provider.

The agent's hook (it runs in the agent's own environment) names its
transcript in ``$AXOR_SWARM_TRANSCRIPTS`` as it first sees it. The host reads
each transcript on from where it stopped and prices the tokens from the
plane's catalog — on a subscription, the API's list price for the same
tokens: the swarm's ``usd_*`` limits are what the work would cost on the API.
A model the catalog has no row for is priced at its provider's dearest row:
guessing low would let an agent spend past the limit by naming one.
"""
from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_TRANSCRIPTS = "AXOR_SWARM_TRANSCRIPTS"
TRANSCRIPTS = "transcripts.txt"
AGENT_LOG = "agent.log"
# the provider each agent's own sign-in is billed as, for the catalog's prices
SIGN_IN = {"claude-code": "anthropic", "codex": "openai", "qwen-code": "qwen"}

Row = tuple[float, float, float, float]       # USD per 1M: input, output, cache write, read


def note_transcript(path: str, env: Mapping[str, str] | None = None) -> None:
    """The hook's side: name the session's transcript once. Never raises."""
    env = os.environ if env is None else env
    target = env.get(ENV_TRANSCRIPTS)
    if not target or not path:
        return
    try:
        known = Path(target).read_text(encoding="utf-8").splitlines() \
            if os.path.exists(target) else []
        if path not in known:
            with open(target, "a", encoding="utf-8") as f:
                f.write(path + "\n")
    except OSError:
        pass


class Prices:
    """The plane's catalog, as rows per provider."""

    def __init__(self, table: Mapping[tuple[str, str], Row]) -> None:
        self.table = dict(table)

    def has(self, provider: str) -> bool:
        return any(p == provider for p, _m in self.table)

    def row(self, provider: str, model: str) -> Row | None:
        """The model's row; else its provider's dearest; None when the
        catalog prices nothing of that provider."""
        bare = model.split("[", 1)[0].strip()
        found = self.table.get((provider, model)) or self.table.get((provider, bare))
        if found is None and bare:
            # a dated snapshot of a row ("gpt-6-codex-2026-05-01")
            found = next((r for (p, m), r in self.table.items()
                          if p == provider and m and bare.startswith(m)), None)
        if found is None:
            rows = [r for (p, _m), r in self.table.items() if p == provider]
            found = max(rows, key=lambda r: r[1]) if rows else None
        return found


def normalise(fields: Mapping[str, int]) -> dict[str, int]:
    """``{input, output, cache_read, cache_write}`` from a transcript's token
    fields in any of the APIs' names (the plane's catalog.normalise)."""
    u = dict(fields)
    if "prompt_cache_hit_tokens" in u or "prompt_cache_miss_tokens" in u:     # DeepSeek
        return {"input": u.get("prompt_cache_miss_tokens", 0),
                "output": u.get("completion_tokens", u.get("output_tokens", 0)),
                "cache_read": u.get("prompt_cache_hit_tokens", 0), "cache_write": 0}
    cached = u.get("prompt_tokens_details.cached_tokens",
                   u.get("input_tokens_details.cached_tokens", u.get("cached_input_tokens")))
    if "prompt_tokens" in u or cached is not None:                          # OpenAI
        prompt = u.get("prompt_tokens", u.get("input_tokens", 0))
        return {"input": max(0, prompt - (cached or 0)),
                "output": u.get("completion_tokens", u.get("output_tokens", 0)),
                "cache_read": cached or 0, "cache_write": 0}
    write = u.get("cache_creation_input_tokens")                            # Anthropic
    if write is None:
        write = sum(v for k, v in u.items() if k.startswith("cache_creation."))
    return {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
            "cache_read": u.get("cache_read_input_tokens", 0), "cache_write": write}


def usd(tokens: Mapping[str, int], row: Row) -> float:
    inp, out, write, read = row
    return (tokens["input"] * inp + tokens["output"] * out + tokens["cache_write"] * write
            + tokens["cache_read"] * read) / 1_000_000


@dataclass
class _Agent:
    work: Path
    kind: str                       # claude-code | codex | qwen-code
    provider: str                   # what its tokens are priced as
    model: str                      # the lane's (Codex's log names none)
    usage: dict = field(default_factory=dict)       # transcript path -> Usage
    log_pos: int = 0
    log_tokens: dict = field(default_factory=lambda: {
        "input": 0, "output": 0, "cache_read": 0, "cache_write": 0})


class SpendBook:
    """Each agent's spend so far, read from its own files on each ask."""

    def __init__(self, prices: Prices) -> None:
        self.prices = prices
        self._agents: dict[str, _Agent] = {}
        self._lock = threading.Lock()

    def track(self, agent: str, work: Path, kind: str, provider: str, model: str = "") -> None:
        with self._lock:
            self._agents[agent] = _Agent(work, kind, provider, model)

    def _by_model(self, a: _Agent) -> dict[str, dict[str, int]]:
        from axor_wrap.remote.transcript import Usage

        out: dict[str, dict[str, int]] = {}
        try:
            paths = (a.work / TRANSCRIPTS).read_text(encoding="utf-8").splitlines()
        except OSError:
            paths = []
        for path in filter(None, paths):
            usage = a.usage.setdefault(path, Usage())
            for model, fields in usage.read(path).items():
                into = out.setdefault(model, {"input": 0, "output": 0, "cache_read": 0,
                                              "cache_write": 0})
                for k, v in normalise(fields).items():
                    into[k] += v
        if a.kind == "codex":
            self._codex_log(a)
            if any(a.log_tokens.values()):
                into = out.setdefault(a.model, {"input": 0, "output": 0, "cache_read": 0,
                                                "cache_write": 0})
                for k, v in a.log_tokens.items():
                    into[k] += v
        return out

    @staticmethod
    def _codex_log(a: _Agent) -> None:
        """``codex exec --json``'s ``turn.completed`` lines, read on."""
        try:
            with open(a.work / AGENT_LOG, "rb") as f:
                f.seek(a.log_pos)
                chunk = f.read(4_000_000)
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        for raw in chunk[:end].split(b"\n"):
            if b"turn.completed" not in raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            u = event.get("usage") if isinstance(event, dict) else None
            if event.get("type") != "turn.completed" or not isinstance(u, dict):
                continue
            n = normalise({k: v for k, v in u.items()
                           if isinstance(v, int) and not isinstance(v, bool)})
            for k, v in n.items():
                a.log_tokens[k] += max(0, v)
        a.log_pos += end + 1

    def read(self, agent: str) -> tuple[float, int] | None:
        """(USD, tokens) so far; None before it spent anything."""
        with self._lock:
            a = self._agents.get(agent)
            if a is None:
                return None
            spent, tokens = 0.0, 0
            for model, n in self._by_model(a).items():
                row = self.prices.row(a.provider, model)
                if row is None:
                    # unpriced: priced at the dearest row the catalog has at all
                    rows = list(self.prices.table.values())
                    row = max(rows, key=lambda r: r[1]) if rows else (0.0, 0.0, 0.0, 0.0)
                spent += usd(n, row)
                tokens += sum(n.values())
        return (spent, tokens) if tokens else None

    def cents(self, agent: str) -> int | None:
        got = self.read(agent)
        return None if got is None else math.ceil(got[0] * 100 - 1e-9)

    def tokens(self, agent: str) -> int | None:
        got = self.read(agent)
        return None if got is None else got[1]


__all__ = ["AGENT_LOG", "ENV_TRANSCRIPTS", "SIGN_IN", "TRANSCRIPTS", "Prices", "SpendBook",
           "normalise", "note_transcript", "usd"]
