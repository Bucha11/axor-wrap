"""What a swarm's agents take in tokens, so that its signed limits hold them.

The numbers are the agents' own CLIs': Claude Code's transcripts and Codex's
rollouts on this machine, each read on from where it was read last. Tokens are
counted without cache reads (as a factory's issue is), a turn is one answer of
the model. An agent in a worktree of its own is known by that folder; one that
works in the host's checkout tells its host which session it is
(``AXOR_USAGE``), for its owner may be working there too.
"""
from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.agents import codex_use

HOUR_S = 3600.0
SLICE_S = 300                  # the last hour is kept in pieces this long
COUNT_S = 20.0                 # between two looks at an agent's records


@dataclass
class _File:
    """One record, read as far as its last whole line."""
    at: int = 0
    tokens: dict[str, int] = field(default_factory=dict)      # by answer: one is written in several lines
    answers: int = 0

    def lines(self, path: Path) -> list[bytes]:
        with path.open("rb") as f:
            if f.seek(0, os.SEEK_END) < self.at:              # another file under its name
                self.at, self.tokens, self.answers = 0, {}, 0
            f.seek(self.at)
            whole = f.read().rpartition(b"\n")[0]
        self.at += len(whole) + 1 if whole else 0
        return whole.splitlines()


_files: dict[Path, _File] = {}
_lock = threading.Lock()


def _claude(got: _File, line: dict) -> None:
    m = line.get("message")
    if isinstance(m, dict) and isinstance(use := m.get("usage"), dict) and m.get("id"):
        got.tokens[str(m["id"])] = sum(int(use.get(k) or 0) for k in (
            "input_tokens", "cache_creation_input_tokens", "output_tokens"))


def _codex(got: _File, line: dict) -> None:
    said = line.get("payload")
    if not isinstance(said, dict) or said.get("type") != "token_count" or not isinstance(said.get("info"), dict):
        return
    use = said["info"].get("total_token_usage") or {}
    got.answers += 1
    got.tokens["all"] = int(use.get("input_tokens") or 0) - int(use.get("cached_input_tokens") or 0) \
        + int(use.get("output_tokens") or 0)


def _read(paths: Iterable[Path], mark: bytes, take: Callable[[_File, dict], None]) -> list[_File]:
    out = []
    for path in paths:
        got = _files.setdefault(path, _File())
        try:
            for line in got.lines(path):
                if mark in line:
                    said = json.loads(line)
                    if isinstance(said, dict):
                        take(got, said)
        except (OSError, ValueError, TypeError, AttributeError):
            pass                              # what was read of it before stands
        out.append(got)
    return out


def _sum(claude: Iterable[Path], codex: Iterable[Path]) -> tuple[int, int]:
    with _lock:
        said: dict[str, int] = {}             # over all files: a copy of a session repeats its answers
        for got in _read(claude, b'"usage"', _claude):
            said.update(got.tokens)
        rolls = _read(codex, b'"token_count"', _codex)
        return (len(said) + sum(r.answers for r in rolls),
                sum(said.values()) + sum(r.tokens.get("all", 0) for r in rolls))


def _projects() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def of_folder(folder: Path) -> tuple[int, int]:
    """(turns, tokens) of every session that ran in ``folder``, a worktree of
    the host's: ``.../worktrees/<swarm>/<host>/<tree>``, wherever its home is."""
    end = Path(*folder.parts[-4:])
    slug = _slug(f"/{end.as_posix()}")
    folders = {*_projects().glob(f"*{slug}")}
    if len(whole := _slug(str(folder))) > 200:                # Claude Code cuts a long name and marks it
        folders |= {*_projects().glob(f"{whole[:200]}-*")}

    def here(path: Path) -> bool:
        try:
            return codex_use._folder(path).endswith(f"/{end.as_posix()}")
        except (OSError, ValueError):
            return False

    return _sum((f for d in folders for f in d.glob("**/*.jsonl")), (f for f in codex_use._records() if here(f)))


def of_session(session: str) -> tuple[int, int]:
    """(turns, tokens) of one session, its helpers' too."""
    s = glob.escape(session)
    return _sum((*_projects().glob(f"*/{s}.jsonl"), *_projects().glob(f"*/{s}/**/*.jsonl")),
                (f for f in codex_use._records() if f.stem.endswith(f"-{session}")))


def told(path: Path) -> tuple[int, int]:
    """What an agent in the host's own checkout said it took so far."""
    try:
        said = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(said["turns"])), max(0, int(said["tokens"]))
    except (OSError, ValueError, KeyError, TypeError):
        return 0, 0


def tell(path: Path, sessions: Callable[[], set[str]], over: threading.Event) -> None:
    """An agent's side of :func:`told`: ``path`` kept up to date until ``over``,
    and once more then."""
    from axor_wrap.windows import write_private

    known: set[str] = set()
    while True:
        last = over.wait(COUNT_S)
        try:
            known |= sessions()
            took = [of_session(s) for s in sorted(known)]
            write_private(path, {"turns": sum(t for t, _ in took), "tokens": sum(n for _, n in took)})
        except Exception:  # noqa: BLE001 - its work goes on uncounted
            pass
        if last:
            return


class Meter:
    """Tokens in all and in the last hour, kept across a restart."""

    def __init__(self, held: Any = None) -> None:  # noqa: ANN401
        self.total, self.slices = 0, {}
        try:
            self.total = int(held["total"])
            self.slices = {int(at): int(n) for at, n in held["slices"]}
        except (KeyError, TypeError, ValueError):
            pass

    def add(self, tokens: int, now: float) -> None:
        if tokens > 0:
            at = int(now) // SLICE_S * SLICE_S
            self.total += tokens
            self.slices[at] = self.slices.get(at, 0) + tokens
        self.slices = {at: n for at, n in self.slices.items() if at > now - HOUR_S - SLICE_S}

    def hour(self, now: float) -> int:
        return sum(n for at, n in self.slices.items() if at > now - HOUR_S)

    def kept(self) -> dict:
        return {"total": self.total, "slices": sorted(self.slices.items())}


def spent(limits: Any, meter: Meter, said: Any, now: float | None = None) -> str:  # noqa: ANN401
    """Which of the swarm's token limits is reached ("": none): by what was
    counted here, or by the plane's word on all its computers, if that is
    more. ``limits``: the spec in force (``kernel.swarm.Effective``)."""
    now = time.time() if now is None else now
    said = said if isinstance(said, dict) else {}

    def most(mine: int, theirs: Any) -> int:  # noqa: ANN401
        return max(mine, theirs) if isinstance(theirs, int) and not isinstance(theirs, bool) else mine

    # an axor-core from before the limits were in tokens knows none
    for limit, took, name in (
            (getattr(limits.spec, "tokens_total", 0), most(meter.total, said.get("total")), "in all"),
            (getattr(limits, "tokens_per_hour", 0), most(meter.hour(now), said.get("hour")), "an hour")):
        if limit and took >= limit:
            return f"its limit of {limit:,} tokens {name} is reached ({took:,})"
    return ""
