"""The files of a lead's tree (agents/lead_run), for the factory that starts it
and shows it: the job its keeper will find, the tree as the keeper wrote it
down, and what its owner asks of it on the page.
"""
from __future__ import annotations

import json
import secrets
import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import exchange, safe_git, share
from axor_wrap.windows import write_private


def folder(program: str) -> Path:
    return Path.home() / ".axor" / "leads" / f"{program}.tree"


def _json(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def prepare(keys: Mapping[str, Any], program: str, launch: Mapping[str, Any]) -> None:
    """Before an issue's program is signed: its root share, by the operator's
    key, and the job its keeper will find. ``launch["lead"]``: agent, lead,
    reviewer (each a runtime and a model), route, text, neighbours,
    and the root's agents, starts, tokens, hours."""
    from axor_core.federation import org as fo

    said, now = dict(launch["lead"]), int(time.time())
    key, public = fo.new_key()
    grant = share.root(keys, program, to=public, paths=["**"], agents=said.pop("agents"), starts=said.pop("starts"),
                       tokens=said.pop("tokens"), lasts_s=int(said.pop("hours") * 3600), now=now)
    write_private(folder(program) / "job.json", {
        **said, "id": secrets.token_hex(8), "program": program, "checkout": launch["checkout"], "check": launch["check"],
        "base": launch["base"], "namespace": grant["doc"]["body"]["namespace"], "pinned": keys["pinned"], "genesis": keys["genesis"],
        "grant": grant, "key": key})


# ── the page's side ──

def shown(program: str) -> list[dict[str, Any]]:
    """The tree for the board: who started whom, what each may and took."""
    nodes = _json(folder(program) / "state.json").get("nodes") or {}
    return [{"id": i, "parent": n["parent"], "kind": n["kind"], "name": n["name"], "state": n["state"], "does": n["does"][:200],
             "paths": n["paths"][:12], "agents": n["may"]["agents"], "starts": n["may"]["starts"], "tokens": n["may"]["tokens"],
             "used": _used(nodes, i), "at": n["at"], "ended": n["ended"], "why": n["why"][:300]} for i, n in list(nodes.items())[:100]]


def prune(program: str, node: str) -> None:
    """Its owner stops one node, and all below it: heard by the keeper."""
    if node != share.ROOT:
        write_private(folder(program) / "asked" / f"{secrets.token_hex(8)}.json", {"stop": node})


def forget(checkout: str, program: str) -> None:
    """The issue is over: its leads' branches and the kept work of their agents go."""
    nodes = _json(folder(program) / "state.json").get("nodes") or {}
    exchange.drop(checkout, *(n.get("start") for n in nodes.values()))
    for ref in safe_git.run(checkout, "for-each-ref", "--format=%(refname)", f"refs/heads/lead/{program}/",
                            f"refs/axor/{program}/lead/").stdout.split():
        safe_git.run(checkout, "update-ref", "-d", ref)
    shutil.rmtree(folder(program), ignore_errors=True)


# ── counts ──

def _kids(nodes: Mapping[str, dict], of: str) -> list[str]:
    return [i for i, n in nodes.items() if n["parent"] == of]


def _below(nodes: Mapping[str, dict], of: str) -> list[str]:
    """``of`` and all under it, the deepest last."""
    return [of, *(x for k in _kids(nodes, of) for x in _below(nodes, k))]


def _used(nodes: Mapping[str, dict], of: str) -> int:
    return sum(nodes[i]["used"] for i in _below(nodes, of))
