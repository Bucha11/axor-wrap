"""What a swarm agent read — for tracing a wrong answer agents share.

The agent's hook (it runs in the agent's own environment) appends each tool
call that came back to ``$AXOR_SWARM_READS``: the tool and only the argument
that names what was read — a path, a URL, a provider object id. The host turns
those into axor-sentinel resource ids (``graph.derive.derive_identity``: one id
per resource whatever tool touched it) and sends the gate only keyed hashes of
them. The plane carries hashes; the gate compares them; a resource is named
only when the gate asks the agent's host to reveal one it suspects.

Files inside the agent's own working directory are left out: no other agent
can read them, so they never explain what two agents share.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

ENV_READS = "AXOR_SWARM_READS"
ENV_SALT = "AXOR_SWARM_SALT"          # shared by the client's hosts; never on the plane
ENV_REPUTATION = "AXOR_SWARM_REPUTATION"   # the snapshot dir the host keeps for its agent
# the argument names axor-sentinel derives an identity from
LOCATOR_KEYS = ("path", "file_path", "file", "url", "uri", "provider_id", "item_id",
                "drive_item_id", "object_id", "filename", "size", "last_modified")
READS_MAX = 2000                      # resources remembered per agent, most recent kept
SENT_MAX = 500                        # hashes sent with one answer


def record(tool: str, args: Mapping, response: object, env: Mapping | None = None) -> None:
    """The hook's side: one line per tool call that came back. Never raises."""
    env = os.environ if env is None else env
    target = env.get(ENV_READS)
    if not target or not isinstance(args, Mapping):
        return
    if isinstance(response, Mapping) and (response.get("is_error") or response.get("error")):
        return
    named = {k: args[k] for k in LOCATOR_KEYS if isinstance(args.get(k), (str, int))}
    if not named:
        return
    try:
        with open(target, "a", encoding="utf-8") as out:
            out.write(json.dumps({"tool": tool, "args": named, "ts": int(time.time())}) + "\n")
    except OSError:
        pass


def warning(tool: str, args: Mapping, env: Mapping | None = None) -> str | None:
    """The hook's side, after a call came back: if what it read is a traced
    source of a wrong picture (axor-sentinel rule P5, levels the gate signed
    and the host wrote as a sentinel snapshot), say so beside the result. It
    tightens nothing by itself and refuses nothing. Never raises."""
    env = os.environ if env is None else env
    folder = env.get(ENV_REPUTATION)
    if not folder or not isinstance(args, Mapping):
        return None
    try:
        import warnings

        from axor_sentinel.sentinel.snapshot import load_snapshot

        with warnings.catch_warnings():
            # unsigned without AXOR_SNAPSHOT_KEY: it sits in the agent's own
            # directory, and only words come of it here — the review its PR
            # needs comes from the host's memory, not from this file
            warnings.simplefilter("ignore")
            snap = load_snapshot(Path(folder))
        rid = _identity(tool, {k: args[k] for k in LOCATOR_KEYS if k in args}) \
            if snap is not None else None
        level = snap.resource_level.get(rid, "CLEAN") if snap is not None and rid else "CLEAN"
    except Exception:  # noqa: BLE001 - never in the agent's way
        return None
    if level == "CLEAN":
        return None
    why = "; ".join(snap.verdict_facts.get(rid, ())[:3])
    if level == "FLAGGED":
        return (f"axor: {rid} was traced by the swarm's gate as the source of more than one "
                f"wrong picture of this code ({why}). Do not rely on it: check what it says "
                "against current main and its tests. A PR from you now needs a review.")
    return (f"axor: {rid} was traced by the swarm's gate as the source of a wrong picture "
            f"of this code ({why}). Check what it says against current main before relying "
            "on it.")


def write_snapshot(folder: Path, doc: Mapping) -> bool:
    """The host's side: the levels the gate signed, as an axor-sentinel
    snapshot its agent's hook reads (checksummed; HMAC-signed when
    AXOR_SNAPSHOT_KEY is set). False when sentinel is not installed or the
    version is not newer than the one there."""
    try:
        from axor_sentinel.sentinel.predicates import LEVEL_SUSPICION, ReputationLevel
        from axor_sentinel.sentinel.snapshot import (
            ReputationSnapshot,
            atomic_swap,
            live_snapshot_version,
        )
    except ImportError:
        return False
    version = int(doc.get("version", 0))
    folder.mkdir(parents=True, exist_ok=True)
    if version <= live_snapshot_version(folder):
        return False
    levels = {str(r): str(v) for r, v in (doc.get("levels") or {}).items()
              if v in ("WATCH", "FLAGGED")}
    facts = {str(r): [str(f) for f in fs][:10] for r, fs in (doc.get("facts") or {}).items()
             if r in levels and isinstance(fs, list)}
    atomic_swap(folder, ReputationSnapshot(
        version=version, generated_at=float(doc.get("at", 0)),
        resource_reputation={r: LEVEL_SUSPICION[ReputationLevel[v]] for r, v in levels.items()},
        resource_level=levels, verdict_facts=facts).with_checksum())
    return True


def _identity(tool: str, args: Mapping) -> str | None:
    from axor_sentinel.graph.derive import derive_identity

    found = derive_identity(tool, args)
    return found.resource_id if found is not None else None


def available() -> bool:
    try:
        import axor_sentinel.graph.derive  # noqa: F401
    except ImportError:
        return False
    return True


class ReadBook:
    """The host's side: per agent, the resources it read, newest last."""

    def __init__(self, salt: bytes) -> None:
        self.salt = salt
        self._reads: dict[str, OrderedDict[str, None]] = {}
        self._pos: dict[str, int] = {}
        self._names: dict[str, str] = {}             # hash -> resource id, this host only

    def key(self, resource_id: str) -> str:
        return hmac.new(self.salt, resource_id.encode(), hashlib.sha256).hexdigest()[:32]

    def scan(self, agent: str, path: Path, own: Path | None) -> None:
        try:
            with open(path, encoding="utf-8") as src:
                src.seek(self._pos.get(agent, 0))
                lines = src.readlines()
                self._pos[agent] = src.tell()
        except OSError:
            return
        own_prefix = f"file:{own.resolve()}" if own is not None else None
        book = self._reads.setdefault(agent, OrderedDict())
        for line in lines:
            try:
                row = json.loads(line)
                rid = _identity(str(row.get("tool", "")), row.get("args") or {})
            except (ValueError, TypeError, AttributeError):
                continue
            if not rid or (own_prefix and (rid == own_prefix or rid.startswith(own_prefix + "/"))):
                continue
            book.pop(rid, None)
            book[rid] = None
            while len(book) > READS_MAX:
                book.popitem(last=False)

    def hashes(self, agent: str) -> list[str]:
        out = []
        for rid in list(self._reads.get(agent, ()))[-SENT_MAX:]:
            h = self.key(rid)
            self._names[h] = rid
            out.append(h)
        return out

    def resources(self, agent: str) -> list[str]:
        """What the agent read, by resource id — this host only, never sent."""
        return list(self._reads.get(agent, ()))

    def reveal(self, hashes: list[str]) -> dict[str, str]:
        return {h: self._names[h] for h in hashes if h in self._names}


__all__ = ["ENV_READS", "ENV_REPUTATION", "ENV_SALT", "LOCATOR_KEYS", "ReadBook", "available",
           "record", "warning", "write_snapshot"]
