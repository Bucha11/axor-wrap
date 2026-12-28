"""The files of a lead's tree (agents/lead_run), for the factory that starts it
and shows it: the job its keeper will find, the tree as the keeper wrote it
down, and what its owner asks of it on the page.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import secrets
import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import exchange, route_doc, safe_git, share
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
    key, and the job its keeper will find. ``launch["lead"]``: composition
    (whom its lead may start: axor_core.kernel.composition), route, text,
    neighbours (the computers its lanes name, as this one keeps them), hours."""
    from axor_core.federation import org as fo

    said, now = dict(launch["lead"]), int(time.time())
    key, public = fo.new_key()
    grant = share.root(keys, program, to=public, paths=["**"], composition=said.pop("composition"), lasts_s=int(said.pop("hours") * 3600), now=now)
    (folder(program) / SIGNED).unlink(missing_ok=True)      # of the start before this one
    # its checkpoints as its owner signs them: what its keeper walks (agents/route_doc)
    route = said.pop("route", None) or []
    write_private(folder(program) / "job.json", {
        **said, **({"route_signed": route_doc.sign(keys, program, route, now=now)} if route else {}),
        "id": secrets.token_hex(8), "program": program, "checkout": launch["checkout"], "check": launch["check"],
        "base": launch["base"], "namespace": grant["doc"]["body"]["namespace"], "pinned": keys["pinned"], "genesis": keys["genesis"],
        "owner": keys["operator"], "grant": grant, "key": key})


SIGNED = "signed.json"        # the swarm's spec, commands and ceiling, as its host was given them last
TEXT = 14_000                 # of the task, as a lead and its agents read it


def tell(program: str, docs: Mapping[str, Any]) -> None:
    """What its owner signed since, for the keeper: it checks the signatures itself."""
    path, now = folder(program) / SIGNED, {k: docs.get(k) for k in ("spec", "commands", "ceiling", "routes")}
    if path.parent.is_dir() and _json(path) != now:
        write_private(path, now)


def alone(spec: Mapping[str, Any], text: str, repo: str, *, route: list[dict] | None = None) -> dict[str, Any]:
    """``launch["lead"]`` of a swarm started without the factory: what its
    owner wrote is the whole task; its checkpoints are the ones its owner
    wrote, or none are and they are planned as it begins."""
    from axor_core.kernel import composition as comp

    if len(text) > TEXT:
        raise SystemExit(f"refused: the task is {len(text)} characters, and a lead reads {TEXT} at most: put the rest in a file of the repository")
    try:
        c = comp.parse(spec)
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    from axor_wrap.tools import engine

    if tools := sorted(k for k, r in c.lanes.items() if engine.of_template(r.template)):
        raise SystemExit(f"refused: lane {tools[0]} is run by {engine.of_template(c.lanes[tools[0]].template)}, and an engine's lane is the "
                         "factory's: its settings say how the engine runs and how much it must be guarded (outside-tools §11.1)")
    return {"alone": True, "route": list(route or []), "text": text, "composition": comp.body_of(c), "hours": 24, **placed(c, repo)}


def placed(c: Any, repo: str) -> dict[str, Any]:  # noqa: ANN401
    """The computers its lanes name, as this one keeps them; SystemExit when
    one of them, or what runs here, is not to be had."""
    from axor_core.kernel import composition as comp

    from axor_wrap import neighbours
    from axor_wrap.agents.swarm_run import RUNTIMES

    near = neighbours.near(repo)
    named = {h for r in c.lanes.values() for h in r.hosts} - {comp.SELF}
    if gone := sorted(named - set(near)):
        raise SystemExit(f"refused: {', '.join(gone)} is no neighbour of this computer for {repo}: axor-wrap neighbour list")
    for name in sorted({c.lead} | {r.template for r in c.lanes.values()}):
        if (runs := c.templates[name].get("runtime")) not in RUNTIMES:
            raise SystemExit(f"refused: template {name} runs on {' or '.join(RUNTIMES)} here, not on {runs or 'nothing'}")
    for name, r in sorted(c.lanes.items()):
        runs = c.templates[r.template]["runtime"]
        if comp.SELF not in r.hosts and not any(runs in near[h].get("runs", [runs]) for h in r.hosts):
            raise SystemExit(f"refused: lane {name}: {runs} runs on none of {', '.join(r.hosts)}")
    return {"repo": repo, "neighbours": {k: near[k] for k in sorted(named)}}


def runtimes_here(c: Any) -> list[str]:  # noqa: ANN401
    """What this computer has to run for a composition: its lead, and the lanes that may run here."""
    from axor_core.kernel import composition as comp

    return sorted({c.templates[x].get("runtime", "") for x in (c.lead, *(r.template for r in c.lanes.values() if comp.SELF in r.hosts))})


PART_S = 10 * 3600            # a lead for another computer's, at most
PART = "far-"                 # begins the program of a piece that a lead here does for another computer's
KEPT_S = 7 * 86_400           # what is left of one, for when it is asked for again; and of a swarm's that is in


def part_leads(task: Mapping[str, Any]) -> bool:
    """Whether a colleague's lead asks for a lead of our own on this piece."""
    return isinstance(task.get("lanes"), dict) and bool(task["lanes"]) and isinstance(task.get("start"), dict) and bool(task.get("workstream"))


def part(keys: Mapping[str, Any], here: Mapping[str, str], checkout: str, peer: str, task: Mapping[str, Any], free: int) -> tuple[str, int]:
    """The job of a lead here for a piece of a colleague's, and its share, by
    this computer's owner: their key, what they let run (``here``: runtime ->
    its model, "" for whatever is asked), ``free`` agents at most. The program
    it is, and how many agents it has. Asked for again, it is the same program:
    its lead goes on from what the one before left. ValueError: what is asked
    for cannot be done here."""
    from axor_core.federation import org as fo

    now, lasts = int(time.time()), task.get("lasts_s")
    program = PART + hashlib.sha256(json.dumps([peer, task.get("program"), task.get("into"), task["workstream"]]).encode()).hexdigest()[:16]
    had = _json(folder(program) / "job.json")
    if had.get("mark") == task["start"].get("made") and had["agents"] <= free and had["until"] > now + 60:
        return program, had["agents"]                 # this computer was begun again under it
    until = now + max(60, min(PART_S, int(lasts) if isinstance(lasts, int | float) and not isinstance(lasts, bool) else PART_S))
    paths = [str(p) for p in task.get("paths") or []]
    composition = part_lanes(task, here, free)
    previous = task.get("previous")
    why = [str(w) for w in (previous.get("why") if isinstance(previous, dict) else None) or []]
    key, public = fo.new_key()
    grant = share.root(keys, program, to=public, paths=paths, composition=composition, lasts_s=until - now, now=now)
    write_private(folder(program) / "job.json", {
        "id": secrets.token_hex(8), "program": program, "checkout": checkout, "check": str(task.get("check") or "true"), "base": "",
        "namespace": grant["doc"]["body"]["namespace"], "pinned": keys["pinned"], "genesis": keys["genesis"], "owner": keys["operator"],
        "grant": grant, "key": key, "route": [], "neighbours": {}, "part": {"name": str(task["workstream"])[:60], "paths": paths},
        "text": str(task.get("feature") or "") + ("\n\nIt was tried before. What was made then is in your branch, and did not go in:\n"
                                                  + "\n".join(why)[:4000] if why else ""),
        "mark": task["start"].get("made"), "agents": composition["agents"], "until": until})
    return program, composition["agents"]


_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,79}")


def runs_here(task: Mapping[str, Any], here: Mapping[str, str]) -> dict[str, str]:
    """What a colleague's piece runs on here: what their lane says, when this
    computer's owner lets that run; with the owner's model for it, where they
    named one."""
    runs, model = str(task.get("runs") or next(iter(here))), str(task.get("model") or "")
    if runs not in here:
        raise ValueError(f"this computer runs {' and '.join(here)} for others, not {runs[:40]}")
    if model and not _MODEL.fullmatch(model):
        raise ValueError("the model asked for is no name of one")
    return {"runtime": runs, "model": here[runs] or model}


def part_lanes(task: Mapping[str, Any], here: Mapping[str, str], free: int) -> dict[str, Any]:
    """Whom a lead here may start for a colleague's: the lanes they set aside
    for it, as many as are ``free`` here, on what may run here."""
    from axor_core.kernel import composition as comp

    def count(value: Any, low: int, high: int) -> int:  # noqa: ANN401
        return max(low, min(high, value)) if isinstance(value, int) and not isinstance(value, bool) else low

    lanes: dict[str, dict[str, Any]] = {}
    for name, said in list(task["lanes"].items())[:comp.MAX_LANES]:
        with contextlib.suppress(ValueError):         # what does not run here is left out
            lanes[str(name)] = {**said, "as": runs_here(said, here)}
    if not lanes:
        raise ValueError(f"nothing of what the piece needs runs on this computer: it has {' and '.join(here)}")
    wants = {k: count(v.get("agents"), 1, comp.MAX_AGENTS) for k, v in lanes.items()}
    aside = {k: count(v.get("tokens"), comp.MIN_SLICE, comp.MAX_TOKENS // 100) for k, v in lanes.items()}
    agents, own = max(2, min(free, 1 + sum(wants.values()))), count(task.get("tokens"), comp.MIN_SLICE, comp.MAX_TOKENS // 100)
    # whole percents, none of them below what was set aside, and 100 at most
    run = max(own + sum(aside.values()), -(-sum(aside.values()) * 100 // (100 - len(aside))))
    lead = runs_here(task, here)
    return {"agents": agents, "run_tokens": run, "lead": "lead@1", "templates": {
        "lead@1": _template(lead), **{f"{k}@1": _template(v["as"]) for k, v in lanes.items()}},
        **({"review": reads[0]} if (reads := [k for k, v in lanes.items() if v.get("reads") is True]) else {}),
        "lanes": {k: {"template": f"{k}@1", "share": min(100, -(-100 * min(wants[k], agents - 1) // agents)), "min": 1,
                      "tokens": -(-100 * aside[k] // run), "paths": v.get("paths") or ["**"]} for k, v in lanes.items()}}


def _template(who: Mapping[str, str]) -> dict[str, str]:
    from axor_wrap.agents.factory_settings import variant

    return variant(who)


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
    """The tree for the board: who started whom, in which lane, and what each took."""
    nodes = (_json(folder(program) / "state.json").get("nodes") or {}) if (folder(program) / "job.json").exists() else {}
    most = sorted(nodes, key=lambda i: bool(nodes[i]["ended"]))[:100]         # those that run can be stopped: they are not left out
    return [{"id": i, "parent": n["parent"], "kind": n["kind"], "name": n["name"], "state": n["state"], "does": n["does"][:200],
             "paths": [p[:100] for p in n["paths"][:12]], "lane": n["lane"], "host": n["host"], "agents": 1 + sum(a for a, _ in n["aside"].values()),
             "tokens": n["slice"], "runs": n["runs"], "used": _used(nodes, i), "at": n["at"], "ended": n["ended"], "why": n["why"][:300],
             # who did it and what held while it worked (outside-tools §11): an engine's tokens are counted where it says them
             "engine": n.get("engine") or "", "level": n.get("level") or "per_call", "counted": n.get("counted", True) is not False,
             "paid": n.get("paid") or "subscription"}
            for i, n in nodes.items() if i in most]


def route_shown(program: str) -> dict[str, Any] | None:
    """The checkpoints for its owner's page: the version signed and walked, how
    far, what copies of the agents answered at each and what that took; one
    version that did not hold, and why. The questions and their answers are
    the owner's: no agent reads the page."""
    from axor_wrap.agents import checkpoints

    if not (folder(program) / "job.json").exists():
        return None
    st = _json(folder(program) / "state.json")
    gates, pinned, refused = st.get("route") or [], st.get("pinned") or {}, st.get("route_refused")
    if not gates and not refused:
        return None
    nodes = st.get("nodes") or {}
    reached = st.get("reached") or {}
    walked = [w for w in checkpoints.walked(program).get("work", []) if isinstance(w, dict)]
    answers = [{"key": str(key)[:90], "who": str(n["name"])[:80], "said": None if a.get("said") is None else str(a["said"])[:200],
                "right": bool(a.get("right"))} for n in nodes.values() for key, a in (n.get("asked") or {}).items()]
    open_at = next((g["id"] for g in gates if g["id"] not in reached), "")
    return {"version": int(pinned.get("version") or 0), "hash": str(pinned.get("hash") or "")[:64],
            "refused": {"version": int(refused.get("version") or 0), "why": str(refused.get("why") or "")[:300]}
            if isinstance(refused, dict) else None,
            "gates": [{**{k: g[k] for k in ("id", "goal", "world", "outputs")}, "attempts": int(g.get("attempts") or 2),
                       "ask": g.get("ask") is not False,
                       "state": "reached" if g["id"] in reached else "open" if g["id"] == open_at else "ahead",
                       "saw": str((reached.get(g["id"]) or {}).get("saw") or "")[:300],
                       "questions": [{**{k: q[k] for k in ("id", "text", "schema", "expected") if k in q},
                                      **({"choices": q["choices"]} if q.get("choices") else {}), "sure": bool(q.get("sure"))}
                                     for q in g.get("questions") or []]} for g in gates],
            "answers": answers[-100:],      # by key: "<checkpoint>.<question>"
            "misled": [str(w.get("saw") or "")[:300] for w in walked if w.get("verdict") == "misread"][-12:],
            "again": sum(int(n.get("misreads") or 0) for n in nodes.values()),
            "tokens": sum(int(n.get("asked_tokens") or 0) for n in nodes.values())}


def composed(program: str) -> dict[str, Any] | None:
    """The lanes for the board, as they are now: how many run and may, what
    was taken; and what was asked of them last (lead_run.Keeper._composed)."""
    return _json(folder(program) / "state.json").get("lanes") if (folder(program) / "job.json").exists() else None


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
