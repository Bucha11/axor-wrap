"""What misled agents: axor-sentinel's rule P5 over the answers given at
checkpoints. When two agents or more answered a question about the task wrong
and alike, what every one of them read and nobody who had it right did is
traced as the source. One such picture puts it on WATCH, two different ones
FLAG it. Agents that come after are told, and work in a repository with a
FLAGGED source is always reviewed.

One book a repository, on this machine: agents of one issue work in worktrees
of their own, each with a sidecar of its own, and would never meet there.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import threading
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from axor_wrap.agents.signed import _locked
from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
KEPT = 400                         # answers remembered
NAMED = 5                          # of what the wrong ones share, the last read
_lock = threading.Lock()


def path(repo: str) -> Path:
    return Path.home() / ".axor" / "sources" / (re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-") + ".json")


def _book(repo: str) -> dict[str, Any]:
    try:
        got = json.loads(path(repo).read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def reads(calls: Iterable[Sequence], tree: str) -> list[str]:
    """What a run read, newest last: files of the repository by their path in
    it (one id whatever worktree), pages by their address. A shell line's words
    that are files count: agents read most files that way."""
    top, out = os.path.realpath(tree), dict[str, None]()

    def add(rid: str) -> None:
        out.pop(rid, None)
        out[rid] = None

    def file(name: str) -> None:
        full = os.path.realpath(os.path.join(top, name))
        if full.startswith(top + os.sep) and os.path.isfile(full):
            add("file:" + os.path.relpath(full, top).replace(os.sep, "/"))

    for call in calls:
        args = call[1] if len(call) > 1 and isinstance(call[1], dict) else {}
        for k in ("path", "file_path", "file"):
            if isinstance(args.get(k), str):
                file(args[k])
        if isinstance(args.get("url"), str):
            add("url:" + args["url"].split("#")[0][:300])
        if isinstance(args.get("command"), str):
            try:
                found = shlex.split(args["command"])
            except ValueError:
                found = args["command"].split()
            for w in found[:200]:
                file(w.strip("\"'();|&<>"))
    return list(out)[-500:]


def _plain(text: Any) -> str:  # noqa: ANN401
    return " ".join(str(text).split()).lower()


def answered(repo: str, who: str, read: list[str], answers: Iterable[tuple[str, Any, bool]]) -> list[str]:
    """Note what ``who`` answered (question, answer, right); the sources traced by it now."""
    from axor_sentinel.sentinel.traces import Trace, TraceStore

    now, found = time.time(), []
    # agents of several swarms, each in a process of its own, write one book
    with _lock, _locked(path(repo)):
        book = _book(repo)
        kept, store = list(book.get("answers") or []), TraceStore.from_json(book.get("traces") or {})
        for q, said, right in answers:
            key = _plain(q)
            # one agent has one answer to a question: its last
            kept = [a for a in kept if (a["who"], a["q"]) != (who, key)]
            kept.append({"q": key, "said": _plain(said), "right": right, "who": who, "reads": read, "at": now})
            if right:
                continue
            wrong = [a for a in kept if a["q"] == key and not a["right"] and a["said"] == _plain(said)]
            if len(wrong) < 2:
                continue
            shared = set(wrong[0]["reads"]).intersection(*(a["reads"] for a in wrong[1:]))
            for a in kept:
                if a["q"] == key and a["right"]:
                    shared -= set(a["reads"])
            trace = Trace(trace_id=hashlib.sha256(f"{key}|{_plain(said)}".encode()).hexdigest()[:16], origin="checkpoint",
                          observed_at=now, note=f"{len(wrong)} agents answered {said!r} to: {q}"[:300])
            for rid in [r for r in wrong[-1]["reads"] if r in shared][-NAMED:]:
                if store.add(rid, trace):
                    found.append(rid)
                    log.warning("%s misled agents of %s: %s", rid, repo, trace.note)
        store.prune(now, 30.0)
        write_private(path(repo), {"answers": kept[-KEPT:], "traces": store.to_json()})
    return found


def verdicts(repo: str) -> dict[str, tuple[Any, list[str]]]:
    """What rule P5 says of each source that is not clean: its verdict, and
    what was got wrong from it."""
    try:
        from axor_sentinel.sentinel.predicates import SentinelPolicy
        from axor_sentinel.sentinel.traces import TraceStore, evaluate_traces
    except ImportError:
        return {}
    store, now = TraceStore.from_json(_book(repo).get("traces") or {}), time.time()
    found = {rid: (evaluate_traces(store.traces_for(rid), SentinelPolicy(), now),
                   [t.note for t in store.traces_for(rid)]) for rid in store.resource_ids()}
    return {rid: got for rid, got in found.items() if got[0].level.name != "CLEAN"}


def levels(repo: str) -> list[dict[str, Any]]:
    """The sources that are not clean, the worst first: {id, level, why}."""
    return sorted(({"id": rid, "level": v.level.name, "why": "; ".join(notes)[:600]}
                   for rid, (v, notes) in verdicts(repo).items()),
                  key=lambda s: (s["level"] != "FLAGGED", s["id"]))


def words(repo: str) -> str:
    """What an agent that starts here is told of them."""
    found = levels(repo)
    if not found:
        return ""
    return ("Earlier agents got a wrong picture of this repository from these. Do not take what they say on trust, "
            "check it against the code and its tests:\n"
            + "\n".join(f"- {s['id'].partition(':')[2]}" + (" (more than once)" if s["level"] == "FLAGGED" else "")
                        for s in found[:8]))
