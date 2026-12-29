"""A swarm's checkpoints as the operator signed them (axor_core.contracts.route).

What a lead and its keeper walk (agents/lead_run) is the route the swarm's
owner signed when it began, pinned by its hash, and the versions they signed
since: only theirs, for this run and over the one in force
(``axor_core.kernel.route.pin`` and ``revise``). A version nobody signed, or
someone else did, changes nothing, and why is kept for the page.

A gate here is ``{id, goal, world: [{kind, args}], outputs: [{name, kind:
test | file}], questions: [{id, text, schema, expected, choices?, sure?}],
attempts?, ask?}`` (agents/checkpoints.held); "$out.x" in an argument names
the output x. In the route each comes after the one before it, an argument
names the gate whose output it is, and the last gate is its owner's approval
of the whole: the pull request, or the finish they sign.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

from axor_core.contracts.route import Route
from axor_core.kernel.org import Refusal

__all__ = ["Refusal", "as_kept", "body", "gates", "mark", "pin", "pinned_of", "revise", "run_of", "sign", "version_of"]

APPROVAL = "approved"         # the last gate's id
ATTEMPTS = 2                  # times a piece goes again for a confirmed point of the task its agent had wrong
YEAR = 365 * 86400
_KINDS = {"test": "test", "file": "path"}


def body(program: str, version: int, gates: Sequence[Mapping[str, Any]], approver: str) -> dict[str, Any]:
    """The route's body for ``gates``, in order; ValueError when it does not hold."""
    declared = {o["name"]: g["id"] for g in gates for o in g.get("outputs") or []}
    last = APPROVAL if APPROVAL not in {g["id"] for g in gates} else f"{APPROVAL}-whole"

    def arg(v: str) -> str:
        return f"{{{declared[v[5:]]}.{v[5:]}}}" if v.startswith("$out.") and v[5:] in declared else v

    out = [{"id": g["id"], "after": [gates[i - 1]["id"]] if i else [], "goal": str(g.get("goal") or "")[:500],
            "world": [{"kind": w["kind"], "args": {k: arg(str(v)) for k, v in (w.get("args") or {}).items()}} for w in g["world"]],
            "outputs": [{"name": o["name"], "kind": _KINDS[o["kind"]]} for o in g.get("outputs") or []],
            "context": [] if g.get("ask") is False else [
                {"q": q["text"], "a": str(q["expected"]), "schema": q.get("schema") or "yesno",
                 **({"choices": list(q["choices"])} if q.get("choices") else {}), **({"sure": True} if q.get("sure") else {})}
                for q in g.get("questions") or []],
            "budget_calls": 0, "max_attempts": int(g.get("attempts") or ATTEMPTS)} for i, g in enumerate(gates)]
    out.append({"id": last, "after": [gates[-1]["id"]] if gates else [], "world": [{"kind": "approved_by", "args": {"operator": approver}}]})
    got = {"route_id": re.sub(r"[^A-Za-z0-9_-]", "-", program)[:64], "version": version, "gates": out}
    Route.from_body(got)                              # ValueError, as the kernel reads it
    return Route.from_body(got).body()


def gates(route: Route) -> list[dict[str, Any]]:
    """The route's gates as a keeper walks them, its owner's approval aside."""
    from axor_core.contracts.route import REF

    out = []
    for g in route.gates[:-1]:
        out.append({"id": g.id, "goal": g.goal or g.id,
                    "world": [{"kind": p.kind, "args": {k: REF.sub(lambda m: f"$out.{m.group(2)}", str(v)) for k, v in p.args.items()}}
                              for p in g.world],
                    "outputs": [{"name": o.name, "kind": "test" if o.kind == "test" else "file"} for o in g.outputs],
                    "questions": [{"id": f"q{i}", "text": c.question, "schema": c.schema or "yesno", "expected": c.answer,
                                   **({"choices": list(c.choices)} if c.choices else {}), **({"sure": True} if c.sure else {})}
                                  for i, c in enumerate(g.context)],
                    "attempts": g.max_attempts, **({} if g.context else {"ask": False})})
    return out


def sign(keys: Mapping[str, Any], program: str, gates_: Sequence[Mapping[str, Any]], *, version: int = 1,
         run: Mapping[str, str] | None = None, now: int | None = None) -> dict[str, Any]:
    """``{doc, chain}``: the route of ``program``, signed by its owner. A later
    version names the run and the hash of the one it replaces (``run``: {run_id, previous})."""
    from axor_core.federation import org as fo

    from axor_wrap.keys import namespace

    now = int(time.time()) if now is None else now
    doc = {"kind": "route", "org": keys["org"], "doc_id": f"route/{program}", "seq": version, "issued_at": now,
           "not_after": now + YEAR, "namespace": namespace(dict(keys), program), "scope": {"swarm": program},
           "route": body(program, version, gates_, keys["operator"]), **(dict(run) if run else {})}
    return {"doc": fo.sign(doc, keys["sk"]["operator"]), "chain": [keys["certs"]["admin"], keys["certs"]["operator"]]}


def _authority(signed: Mapping[str, Any], genesis: Mapping[str, Any], pinned_keys: str, now: int) -> Any:  # noqa: ANN401
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    root = ko.root_state([genesis], pinned_keys, now, fo.verify, {})
    if isinstance(root, ko.Refusal):
        return root
    doc, chain = signed.get("doc"), signed.get("chain")
    if not isinstance(doc, Mapping) or not isinstance(doc.get("body"), Mapping) or not doc.get("sigs") \
            or not isinstance(chain, list) or not chain:
        return ko.Refusal("it is not signed")
    try:
        return ko.chain_valid(root, chain, doc, now, None, fo.verify)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return ko.Refusal(f"it is not a signed document ({type(exc).__name__})")


def pin(signed: Mapping[str, Any], *, genesis: Mapping[str, Any], pinned_keys: str, run_id: str, base: str,
        now: int | None = None) -> Any:  # noqa: ANN401
    """The route a run begins under: ``Pinned``, or a ``Refusal`` that says why not."""
    from axor_core.kernel import route as rt

    now = int(time.time()) if now is None else now
    doc = signed.get("doc") if isinstance(signed, Mapping) else None
    statement = doc.get("body") if isinstance(doc, Mapping) else None
    return rt.pin(statement if isinstance(statement, Mapping) else {}, _authority(signed, genesis, pinned_keys, now), run_id, base)


def revise(pinned: Any, signed: Mapping[str, Any], *, genesis: Mapping[str, Any], pinned_keys: str,  # noqa: ANN401
           now: int | None = None) -> Any:  # noqa: ANN401
    """A version of the route over ``pinned``: ``Pinned``, or a ``Refusal``."""
    from axor_core.kernel import org as ko
    from axor_core.kernel import route as rt

    now = int(time.time()) if now is None else now
    doc = signed.get("doc") if isinstance(signed, Mapping) else None
    statement = doc.get("body") if isinstance(doc, Mapping) else None
    if not isinstance(statement, Mapping):
        return ko.Refusal("not a signed document {doc, chain}")
    return rt.revise(pinned, statement, _authority(signed, genesis, pinned_keys, now))


def pinned_of(kept: Mapping[str, Any]) -> Any:  # noqa: ANN401
    """The ``Pinned`` a keeper wrote down (``as_kept``)."""
    from axor_core.kernel import route as rt

    return rt.Pinned(Route.from_body(kept["route"]), kept["hash"], kept["namespace"], kept["signer"], kept["run_id"], kept["base_sha"])


def as_kept(p: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"route": p.route.body(), "hash": p.hash, "namespace": p.namespace, "signer": p.signer, "run_id": p.run_id,
            "base_sha": p.base_sha, "version": p.route.version}


def mark(signed: Mapping[str, Any]) -> str:
    """One signed document, told from any other."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps(signed, sort_keys=True, default=str).encode()).hexdigest()[:32]


def run_of(signed: Mapping[str, Any]) -> str:
    try:
        return str(signed["doc"]["body"].get("run_id") or "")
    except (KeyError, TypeError, AttributeError):
        return ""


def version_of(signed: Mapping[str, Any]) -> int:
    try:
        return int(signed["doc"]["body"]["route"]["version"])
    except (KeyError, TypeError, ValueError):
        return 0
