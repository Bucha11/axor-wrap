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

    def reveal(self, hashes: list[str]) -> dict[str, str]:
        return {h: self._names[h] for h in hashes if h in self._names}


__all__ = ["ENV_READS", "ENV_SALT", "LOCATOR_KEYS", "ReadBook", "available", "record"]
