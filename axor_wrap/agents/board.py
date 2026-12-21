"""The swarm's message board (plan B1): channels, threads, shared docs.

A governed shared resource kept with the client, like the code. The plane sees
aggregates only.

* **A post is an intra edge (plan T1).** It keeps the labels its own text
  carries, from the poster's taint ledger, not the poster's whole context. So an
  agent whose context holds one tainted thread still posts a clean value. A
  reader registers each post with the labels the post carries.
* **A doc paragraph is a write with its writer's labels.** The doc keeps them
  per paragraph, and a reader is tainted at that paragraph only.
* **Operator text is signed.** It is stored in its own field under its own kind
  (``operator_post``). An agent's post is always ``agent_post``, whatever it
  says.
* **Limits** come from the tree's spec (``board:``), and a command only lowers
  them (plan M5): posts per agent per minute, post length, channels, whether
  ``@all`` is allowed, and how often notifications go out. Notifications go out
  in batches, at most one digest per agent per ``notify_every`` seconds.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

POSTS_MAX = 20_000
DOCS_MAX = 200
PARAGRAPHS_MAX = 500
DIGEST_ITEMS = 20
_MENTION = re.compile(r"(?<![\w@])@([A-Za-z0-9][\w.-]{0,63})")
_NAME = re.compile(r"^[A-Za-z0-9][\w.-]{0,63}$")


@dataclass
class Limits:
    rate_per_min: int = 6
    max_len: int = 1200
    channels_max: int = 50
    at_all: bool = False
    notify_every: float = 300.0

    @classmethod
    def from_spec(cls, spec: Any) -> Limits:  # noqa: ANN401
        """A tree spec's ``board:`` map. Unknown or ill-typed keys keep the
        defaults."""
        out = cls()
        if not isinstance(spec, dict):
            return out
        for f in fields(cls):
            value = spec.get(f.name)
            if f.type == "bool" and isinstance(value, bool):
                setattr(out, f.name, value)
            elif f.type in ("int", "float") and isinstance(value, (int, float)) \
                    and not isinstance(value, bool) and value >= 0:
                setattr(out, f.name, type(getattr(out, f.name))(value))
        return out

    def lower(self, **changes: Any) -> None:  # noqa: ANN401
        """A command's change (plan M5): it only makes a limit stricter."""
        for key, value in changes.items():
            now = getattr(self, key, None)
            if key == "at_all" and value is False:
                self.at_all = False
            elif key == "notify_every" and isinstance(value, (int, float)) and value > now:
                self.notify_every = float(value)
            elif key in ("rate_per_min", "max_len", "channels_max") \
                    and isinstance(value, int) and 0 <= value < now:
                setattr(self, key, value)


class BoardError(ValueError):
    """A post or an edit the board does not take; the reason is said to the agent."""


class Board:
    def __init__(self, path: Path | None, limits: Limits | None = None) -> None:
        self.path = path
        self.limits = limits or Limits()
        self._lock = threading.RLock()
        self.posts: list[dict] = []
        self.docs: dict[str, list[dict]] = {}
        self._seq = 0
        self._recent: dict[str, list[float]] = {}     # author -> post times, last minute
        self._notified: dict[str, tuple[float, int]] = {}   # agent -> (when, seen seq)
        self._nonces: dict[str, float] = {}     # operator posts taken
        self._load()

    # ── posts ────────────────────────────────────────────────────────────────

    def post(self, author: str, channel: str, text: str, *, labels: list[str],
             sensitive: bool = False, thread: int | None = None,
             now: float | None = None) -> dict:
        """An agent's post. Its kind is always ``agent_post``."""
        now = time.time() if now is None else now
        with self._lock:
            self._check_rate(author, now)
            record = self._add(author, channel, text, "agent_post", labels, sensitive,
                               thread, now)
            self._recent[author].append(now)     # only a post taken counts
            return record

    def post_operator(self, operator: str, channel: str, text: str, *, nonce: str,
                      signed: dict, thread: int | None = None,
                      now: float | None = None) -> dict:
        """An operator's post, whose signature the caller has already verified.
        Its text lives in ``operator_text``, never in ``text``. Its signature
        is kept, so every read checks it again. A nonce is taken once."""
        now = time.time() if now is None else now
        with self._lock:
            if nonce in self._nonces:
                raise BoardError("this operator post was already taken")
            record = self._add(operator, channel, text, "operator_post", [], False,
                               thread, now, extra={"signed": signed})
            self._nonces[nonce] = now
            while len(self._nonces) > POSTS_MAX:
                self._nonces.pop(next(iter(self._nonces)))
            self._save()
            return record

    def _check_rate(self, author: str, now: float) -> None:
        times = [t for t in self._recent.get(author, []) if now - t < 60.0]
        self._recent[author] = times
        if len(times) >= self.limits.rate_per_min:
            raise BoardError(f"at most {self.limits.rate_per_min} posts a minute — "
                             "wait, or say more in one post")

    def _add(self, author: str, channel: str, text: str, kind: str, labels: list[str],
             sensitive: bool, thread: int | None, now: float,
             extra: dict | None = None) -> dict:
        if not _NAME.match(channel or ""):
            raise BoardError("a channel is a name: letters, digits, '.', '_', '-'")
        if not text.strip():
            raise BoardError("an empty post")
        if len(text) > self.limits.max_len:
            raise BoardError(f"at most {self.limits.max_len} characters a post")
        if channel not in self.channels() and len(self.channels()) >= self.limits.channels_max:
            raise BoardError(f"the board has its {self.limits.channels_max} channels — "
                             "post in one of them")
        mentions = sorted({m.lower() for m in _MENTION.findall(text)})
        if "all" in mentions and kind == "agent_post" and not self.limits.at_all:
            raise BoardError("@all is off on this board — mention the agents you mean")
        if thread is not None:
            parent = next((p for p in self.posts if p["id"] == thread), None)
            if parent is None or parent["channel"] != channel:
                raise BoardError(f"no thread {thread} in #{channel}")
            thread = parent["thread"] or parent["id"]       # a reply to a reply: its root
        self._seq += 1
        record = {"id": self._seq, "ts": now, "channel": channel, "thread": thread,
                  "author": author, "kind": kind, "mentions": mentions,
                  "labels": sorted(set(labels)), "sensitive": bool(sensitive)}
        record["operator_text" if kind == "operator_post" else "text"] = text
        record.update(extra or {})
        self.posts.append(record)
        del self.posts[:-POSTS_MAX]
        self._save()
        return record

    def channels(self) -> list[str]:
        with self._lock:
            return sorted({p["channel"] for p in self.posts})

    def read(self, channel: str, thread: int | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            out = [p for p in self.posts if p["channel"] == channel
                   and (thread is None or p["id"] == thread or p["thread"] == thread)]
            return [dict(p) for p in out[-max(1, min(limit, 200)):]]

    # ── shared docs: a ledger per paragraph ──────────────────────────────────

    def doc(self, name: str) -> list[dict]:
        with self._lock:
            return [dict(p) for p in self.docs.get(name, [])]

    def edit(self, author: str, name: str, index: int | None, text: str, *,
             labels: list[str], sensitive: bool = False, now: float | None = None) -> int:
        """Replace paragraph ``index``, or append one when ``index`` is None.
        Returns its index. The paragraph takes this writer's labels."""
        now = time.time() if now is None else now
        with self._lock:
            if not _NAME.match(name or ""):
                raise BoardError("a doc is a name: letters, digits, '.', '_', '-'")
            if len(text) > self.limits.max_len * 4:
                raise BoardError(f"at most {self.limits.max_len * 4} characters a paragraph")
            if name not in self.docs and len(self.docs) >= DOCS_MAX:
                raise BoardError(f"the board has its {DOCS_MAX} docs")
            self._check_rate(author, now)
            paragraphs = self.docs.get(name, [])
            entry = {"text": text, "author": author, "ts": now,
                     "labels": sorted(set(labels)), "sensitive": bool(sensitive)}
            if index is None:
                if len(paragraphs) >= PARAGRAPHS_MAX:
                    raise BoardError(f"a doc holds at most {PARAGRAPHS_MAX} paragraphs")
                paragraphs.append(entry)
                index = len(paragraphs) - 1
            elif 0 <= index < len(paragraphs):
                paragraphs[index] = entry
            else:
                raise BoardError(f"no paragraph {index} in {name}")
            self.docs[name] = paragraphs
            self._recent[author].append(now)
            self._save()
            return index

    # ── notifications, pushed by the controller between rounds (plan M2) ─────

    def notifications(self, names: set[str], now: float | None = None) -> dict | None:
        """What is new for the agent known by ``names`` (its node id, its
        role): posts that mention it or @all, replies in threads it posted in,
        and new threads in channels it posted in. None when nothing is new,
        or when the last digest went out less than ``notify_every`` ago.

        A digest is agent text. Its ``labels`` say what the posts carried,
        and the caller registers it as tainted data, not as a C6 digest."""
        now = time.time() if now is None else now
        names = {n.lower() for n in names if n}
        if not names:
            return None
        key = sorted(names)[0]
        with self._lock:
            when, seen = self._notified.get(key, (0.0, 0))
            if now - when < self.limits.notify_every:
                return None
            mine = [p for p in self.posts if p["author"].lower() in names]
            threads = {p["thread"] or p["id"] for p in mine}
            channels = {p["channel"] for p in mine}
            new = [p for p in self.posts if p["id"] > seen and p["author"].lower() not in names
                   and (names & set(p["mentions"]) or "all" in p["mentions"]
                        or (p["thread"] is not None and p["thread"] in threads)
                        or (p["thread"] is None and p["channel"] in channels))]
            if not new:
                return None
            self._notified[key] = (now, self.posts[-1]["id"])
            items = [{"id": p["id"], "channel": p["channel"], "thread": p["thread"],
                      "author": p["author"], "kind": p["kind"],
                      "text": (p.get("text") or p.get("operator_text") or "")[:200]}
                     for p in new[-DIGEST_ITEMS:]]
            return {"count": len(new), "items": items,
                    "more": max(0, len(new) - DIGEST_ITEMS),
                    "labels": sorted({lb for p in new for lb in p["labels"]}),
                    "sensitive": any(p["sensitive"] for p in new)}

    # ── kept across restarts ─────────────────────────────────────────────────

    def save(self) -> None:
        with self._lock:
            self._save()

    def _save(self) -> None:
        if self.path is None:
            return
        body = json.dumps({"seq": self._seq, "posts": self.posts, "docs": self.docs,
                           "limits": asdict(self.limits),
                           "nonces": self._nonces,
                           "notified": {k: list(v) for k, v in self._notified.items()}})
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".board-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
            os.replace(tmp, self.path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            body = json.loads(self.path.read_text(encoding="utf-8"))
            self.posts = [p for p in body.get("posts") or [] if isinstance(p, dict)]
            self.docs = {str(k): [p for p in v if isinstance(p, dict)]
                         for k, v in dict(body.get("docs") or {}).items()
                         if isinstance(v, list)}
            self._seq = max([int(body.get("seq") or 0)] + [int(p.get("id", 0))
                                                           for p in self.posts])
            self.limits = Limits.from_spec(body.get("limits"))
            self._nonces = {str(k): float(v) for k, v in dict(body.get("nonces") or {}).items()}
            self._notified = {str(k): (float(v[0]), int(v[1]))
                              for k, v in dict(body.get("notified") or {}).items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError, IndexError):
            # kept aside, never overwritten: the history is the operator's to look at
            self.posts, self.docs, self._seq = [], {}, 0
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path.with_suffix(f".corrupt-{int(time.time())}"))
