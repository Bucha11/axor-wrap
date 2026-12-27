"""What Codex took, and how much of a subscription is left, from its own
records on this machine (``<CODEX_HOME>/sessions/**/rollout-*.jsonl``): after
each answer it writes the session's tokens so far and, on a ChatGPT plan, how
full the plan's windows are. Only those numbers and the session's folder are
read."""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from axor_wrap.remote.past import _codex_meta

FULL = 90.0                   # percent of a window: what has begun is to end within the rest
RECENT_S = 31 * 86400
TAIL = 512 * 1024


def _records() -> list[Path]:
    """The last month's, the one written last first."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    at = {}
    for f in home.glob("sessions/*/*/*/rollout-*.jsonl"):
        try:
            at[f] = f.stat().st_mtime
        except OSError:
            continue
    return sorted((f for f, t in at.items() if t > time.time() - RECENT_S), key=lambda f: -at[f])


def _counts(path: Path) -> Iterator[dict[str, Any]]:
    """What it wrote of tokens and windows, the last first."""
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL))
            lines = f.read().splitlines()
    except OSError:
        return
    for line in reversed(lines):
        if b'"token_count"' in line:
            try:
                got = json.loads(line)
                if got["payload"]["type"] == "token_count":
                    yield {**got["payload"], "at": str(got.get("timestamp") or "")}
            except (ValueError, KeyError, TypeError):
                continue


@lru_cache(8192)
def _folder(path: Path) -> str:
    """ValueError when its first line is not written yet: that is not remembered."""
    if not (meta := _codex_meta(path)):
        raise ValueError(path)
    return meta.get("cwd", "").replace("\\", "/")


def tokens(program: str) -> int:
    """Without cache reads, over every session of an issue."""
    of = re.compile(rf"/worktrees/{re.escape(program)}/local/|/axor-decide-{re.escape(program)}-[^/-]{{8}}(/|$)")
    took = 0
    for f in _records():
        try:
            if not of.search(_folder(f)):
                continue
        except (OSError, ValueError):
            continue
        use = next((s["info"].get("total_token_usage") or {} for s in _counts(f) if s.get("info")), {})
        took += int(use.get("input_tokens") or 0) - int(use.get("cached_input_tokens") or 0) + int(use.get("output_tokens") or 0)
    return took


def full() -> str:
    """Which window of the plan is nearly used up, and until when; "" for none, or with an API key."""
    said = []
    for f in _records()[:20]:                        # several run at once: the last word is not in the file written last
        counts = list(_counts(f))
        said += [s for s in counts if s.get("rate_limits")][:1] or counts[:1]
    said = [s for s in said if (s.get("rate_limits") or {}).get("limit_id") in (None, "codex")]
    got = max(said, key=lambda s: s["at"], default={}).get("rate_limits") or {}
    for w in (got.get("secondary"), got.get("primary")):
        try:
            if w and float(w["used_percent"]) >= FULL and float(w["resets_at"]) > time.time():
                hours = int(w.get("window_minutes") or 0) // 60
                return (f"{w['used_percent']:.0f}% of the Codex plan's {'week' if hours >= 168 else f'{hours} hours'} is used, "
                        f"until {time.strftime('%d %b %H:%M', time.localtime(w['resets_at']))}")
        except (KeyError, TypeError, ValueError):
            continue
    return ""
