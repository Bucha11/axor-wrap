"""The files of a lead's tree (agents/lead_run), for the factory that starts it
and shows it: the job its keeper will find, the tree as the keeper wrote it
down, and what its owner asks of it on the page.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import time
from collections.abc import Mapping, Sequence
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
    reviewer (each a runtime and a model), others (more of them, for a lead to
    choose from beside agent), route, text, neighbours,
    and the root's agents, starts, tokens, hours."""
    from axor_core.federation import org as fo

    said, now = dict(launch["lead"]), int(time.time())
    key, public = fo.new_key()
    grant = share.root(keys, program, to=public, paths=["**"], agents=said.pop("agents"), starts=said.pop("starts"),
                       tokens=said.pop("tokens"), lasts_s=int(said.pop("hours") * 3600), now=now, neighbours=said["neighbours"])
    write_private(folder(program) / "job.json", {
        **said, "id": secrets.token_hex(8), "program": program, "checkout": launch["checkout"], "check": launch["check"],
        "base": launch["base"], "namespace": grant["doc"]["body"]["namespace"], "pinned": keys["pinned"], "genesis": keys["genesis"],
        "grant": grant, "key": key})


TEXT = 14_000                 # of the task, as a lead and its agents read it
AGENTS = 8                    # at once, of a swarm whose owner named no number


def alone(spec: Mapping[str, Any], request: Mapping[str, Any], text: str, repo: str) -> dict[str, Any]:
    """``launch["lead"]`` of a swarm started without the factory: what its
    owner wrote is the whole task, and the checkpoints are planned as it begins."""
    from axor_wrap import neighbours
    from axor_wrap.agents.swarm_run import RUNTIMES

    if len(text) > TEXT:
        raise SystemExit(f"refused: the task is {len(text)} characters, and a lead reads {TEXT} at most: put the rest in a file of the repository")
    variants = spec.get("variants") or {}
    [lane] = (spec.get("lanes") or {}).values()
    replicas = lane.get("replicas")
    first = next(iter(replicas), "") if isinstance(replicas, Mapping) else "default"
    of = variants.get(first) or {}
    who, reviewer, *others = ({"runtime": str(v.get("runtime") or ""), "model": str(v.get("model") or "")} for v in (
        of, variants.get("reviewer") or of, *(variants[k] for k in sorted(variants) if k not in (first, "reviewer"))))
    if len({v["runtime"] for v in (who, *others)}) <= len(others):
        raise SystemExit("refused: its agents are named by what runs them, so each of those is there once")
    for v in (who, reviewer, *others):
        if v["runtime"] not in RUNTIMES:
            raise SystemExit(f"refused: a lead, its agents and its reviewer run on {' or '.join(RUNTIMES)} here, not on {v['runtime'] or 'nothing'}")
    near, named = neighbours.near(repo), request.get("neighbours")
    if isinstance(named, list):                   # whom the form ticked; one that names none says nothing of them
        if gone := [str(k) for k in named if k not in near]:
            raise SystemExit(f"refused: {', '.join(gone)} is no neighbour of this computer for {repo}: axor-wrap neighbour list")
        near = {k: near[k] for k in named}
    asked = int(request.get("slots") or 1)
    # not what is free now: a phone signs the words it was shown, and they are made anew then
    agents = asked if asked > 1 else max(2, min(AGENTS, os.cpu_count() or 2))
    return {"alone": True, "agent": who, "others": others, "lead": who, "reviewer": reviewer, "route": [], "text": text, "repo": repo,
            "neighbours": near, "agents": agents, "starts": max(12, 6 * agents), "tokens": 0, "hours": 24}


PART_S = 10 * 3600            # a lead for another computer's, at most
PART = "far-"                 # begins the program of a piece that a lead here does for another computer's
KEPT_S = 7 * 86_400           # what is left of one, for when it is asked for again; and of a swarm's that is in


def part_leads(task: Mapping[str, Any]) -> bool:
    """Whether a colleague's lead asks for a lead of our own on this piece."""
    return task.get("leads") is True and isinstance(task.get("start"), dict) and bool(task.get("workstream"))


def part(keys: Mapping[str, Any], who: Mapping[str, str], others: Sequence[str], checkout: str, peer: str,
         task: Mapping[str, Any], free: int) -> tuple[str, int]:
    """The job of a lead here for a piece of a colleague's, and its share, by
    this computer's owner: their key, their agents, ``free`` at most. The
    program it is, and how many agents it has. Asked for again, it is the same
    program: its lead goes on from what the one before left."""
    from axor_core.federation import org as fo

    now, asked, lasts = int(time.time()), task.get("agents"), task.get("lasts_s")
    program = PART + hashlib.sha256(json.dumps([peer, task.get("program"), task.get("into"), task["workstream"]]).encode()).hexdigest()[:16]
    had = _json(folder(program) / "job.json")
    if had.get("mark") == task["start"].get("made") and had["agents"] <= free and had["until"] > now + 60:
        return program, had["agents"]                 # this computer was begun again under it
    agents = max(2, min(free, asked if isinstance(asked, int) and not isinstance(asked, bool) else free))
    until = now + max(60, min(PART_S, int(lasts) if isinstance(lasts, int | float) and not isinstance(lasts, bool) else PART_S))
    paths = [str(p) for p in task.get("paths") or []]
    previous = task.get("previous")
    why = [str(w) for w in (previous.get("why") if isinstance(previous, dict) else None) or []]
    key, public = fo.new_key()
    grant = share.root(keys, program, to=public, paths=paths, agents=agents, starts=max(12, 6 * agents), tokens=0, lasts_s=until - now, now=now,
                       levels=1)
    write_private(folder(program) / "job.json", {
        "id": secrets.token_hex(8), "program": program, "checkout": checkout, "check": str(task.get("check") or "true"), "base": "",
        "namespace": grant["doc"]["body"]["namespace"], "pinned": keys["pinned"], "genesis": keys["genesis"], "grant": grant, "key": key,
        "agent": dict(who), "others": [{"runtime": r, "model": ""} for r in others], "lead": dict(who), "route": [], "part": {"name": str(task["workstream"])[:60], "paths": paths},
        "text": str(task.get("feature") or "") + ("\n\nIt was tried before. What was made then is in your branch, and did not go in:\n"
                                                  + "\n".join(why)[:4000] if why else ""),
        "mark": task["start"].get("made"), "agents": agents, "until": until})
    return program, agents


def sweep(now: float | None = None) -> None:
    """The pieces done for others that nobody asked for again go, and the
    trees of swarms without the factory whose work is in (it forgets its own)."""
    from axor_wrap.agents import program_run

    for f in (Path.home() / ".axor" / "leads").glob("*.tree"):
        with contextlib.suppress(OSError):
            job = _json(f / "job.json")
            if not job.get("part") and not (job.get("alone") and _json(f / "state.json").get("phase") == "handed"
                                            and program_run.merged_here(f.name[:-5], str(job.get("text")))):
                continue
            if (time.time() if now is None else now) - max(p.stat().st_mtime for p in (f, *f.glob("*.json"))) > KEPT_S:
                forget(str(_json(f / "job.json").get("checkout") or Path.home()), f.name[:-5])
                shutil.rmtree(f.parent.with_name("swarm") / f"program-{f.name[:-5]}", ignore_errors=True)      # its lock (swarm_run.only_one)


# ── the page's side ──

def shown(program: str) -> list[dict[str, Any]]:
    """The tree for the board: who started whom, what each may and took."""
    nodes = (_json(folder(program) / "state.json").get("nodes") or {}) if (folder(program) / "job.json").exists() else {}
    most = sorted(nodes, key=lambda i: bool(nodes[i]["ended"]))[:100]         # those that run can be stopped: they are not left out
    return [{"id": i, "parent": n["parent"], "kind": n["kind"], "name": n["name"], "state": n["state"], "does": n["does"][:200],
             "paths": [p[:100] for p in n["paths"][:12]], "agents": n.get("there") or n["may"]["agents"], "starts": n["may"]["starts"], "tokens": n["may"]["tokens"],
             "runs": n.get("runs", ""), "used": _used(nodes, i), "at": n["at"], "ended": n["ended"], "why": n["why"][:300]} for i, n in nodes.items() if i in most]


def unled(program: str) -> None:
    """Its name is started again without a lead: the tree of before is not this one's."""
    if _json(folder(program) / "job.json").get("alone"):
        (folder(program) / "job.json").unlink(missing_ok=True)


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
