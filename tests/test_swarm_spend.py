"""What a swarm agent spent: read from its own transcript (and Codex's
``exec --json`` log), priced from the plane's catalog — on a subscription at
the API's list price for the same tokens."""
from __future__ import annotations

import json
from pathlib import Path

from axor_wrap.swarm.spend import Prices, SpendBook, note_transcript

PRICES = Prices({("anthropic", "claude-opus-5-5"): (4.0, 20.0, 5.0, 0.2),
                 ("anthropic", "claude-haiku-5-5"): (0.1, 0.5, 0.125, 0.01),
                 ("openai", "gpt-6-codex"): (2.0, 16.0, 2.0, 0.2),
                 ("deepseek", "deepseek-flash"): (0.3, 1.2, 0.3, 0.03)})


def _line(model: str, usage: dict, mid: str) -> str:
    return json.dumps({"type": "assistant", "message": {"id": mid, "model": model,
                                                        "usage": usage}}) + "\n"


def _agent(tmp_path: Path, kind: str, provider: str, model: str = "") -> tuple[SpendBook, Path]:
    book = SpendBook(PRICES)
    work = tmp_path / "work"
    work.mkdir()
    book.track("a/0#1", work, kind, provider, model)
    return book, work


def test_a_claude_transcript_is_priced_per_model_and_read_on_as_it_grows(tmp_path: Path) -> None:
    book, work = _agent(tmp_path, "claude-code", "anthropic")
    t = tmp_path / "s.jsonl"
    # a message written a line per content block, each carrying its usage: once
    t.write_text(_line("claude-opus-5-5", {"input_tokens": 100_000, "output_tokens": 10_000,
                                           "cache_read_input_tokens": 1_000_000}, "m1") * 2)
    assert book.cents("a/0#1") is None                     # its hook has not named it yet
    note_transcript(str(t), {"AXOR_SWARM_TRANSCRIPTS": str(work / "transcripts.txt")})
    # 100k in at $4 + 10k out at $20 + 1M cache reads at $0.20 = $0.80
    assert book.cents("a/0#1") == 80
    with t.open("a") as f:
        f.write(_line("claude-haiku-5-5", {"input_tokens": 1_000_000, "output_tokens": 0}, "m2"))
    assert book.cents("a/0#1") == 90 and book.tokens("a/0#1") == 2_110_000


def test_a_model_the_catalog_does_not_price_costs_its_providers_dearest(tmp_path: Path) -> None:
    book, work = _agent(tmp_path, "claude-code", "anthropic")
    t = tmp_path / "s.jsonl"
    t.write_text(_line("claude-sonnet-9", {"input_tokens": 1_000_000}, "m1"))
    (work / "transcripts.txt").write_text(f"{t}\n")
    assert book.cents("a/0#1") == 400                      # Opus's row, not Haiku's


def test_a_provider_accounts_openai_style_usage_is_priced_as_that_provider(
        tmp_path: Path) -> None:
    book, work = _agent(tmp_path, "claude-code", "deepseek")
    t = tmp_path / "s.jsonl"
    t.write_text(_line("deepseek-flash", {"prompt_cache_hit_tokens": 1_000_000,
                                          "prompt_cache_miss_tokens": 1_000_000,
                                          "completion_tokens": 1_000_000}, "m1"))
    (work / "transcripts.txt").write_text(f"{t}\n")
    assert book.cents("a/0#1") == 153                     # 0.30 + 1.20 + 0.03


def test_codex_spend_comes_from_its_exec_json_log(tmp_path: Path) -> None:
    book, work = _agent(tmp_path, "codex", "openai", "gpt-6-codex")
    log = work / "agent.log"
    log.write_text(json.dumps({"type": "thread.started"}) + "\n"
                   + json.dumps({"type": "turn.completed", "usage": {
                       "input_tokens": 1_000_000, "cached_input_tokens": 500_000,
                       "output_tokens": 100_000}}) + "\n"
                   + '{"type": "turn.completed", "usa')            # half written: next read
    # 500k fresh in at $2 + 500k cached at $0.20 + 100k out at $16 = $2.70
    assert book.cents("a/0#1") == 270
    with log.open("a") as f:
        f.write('ge": {"input_tokens": 0, "output_tokens": 100000}}\n')
    assert book.cents("a/0#1") == 430 and book.tokens("a/0#1") == 1_200_000
