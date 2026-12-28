"""What each node of a lead's tree may use, as signed documents (agents/lead_run).

The **root's share** is the operator's: a ``grant`` signed with the key of
Keys when the work starts. It carries the composition
(``axor_core.kernel.composition``): the lanes, their templates, computers and
ceilings. Every other share is one agent's: its lane, computer, files and the
tokens set aside for it. A share whose holder starts others names a key of its
own (``to``), and what is cut from it is signed with that key: so each names
the one above, and a chain of them reaches the operator. The keeper holds
these keys; no agent does.

:func:`cut` is the signer. It signs nothing its own call of ``admit_spawn``
does not admit, whatever was asked before it: the template, the computer and
the tokens are what comes of the lanes, and there is no argument for them.
:func:`holds` reads a chain again whenever it is used, trusts none of what
``cut`` checked, and holds it to the composition in force now.

An unknown version or field is refused, never passed over: it was meant to
bind something.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from axor_core.kernel import composition as comp
from axor_core.kernel.paths import inside

VERSION = 2
NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
ROOT = comp.ROOT
_FIELDS = frozenset({"v", "program", "node", "of", "to", "lane", "host", "paths", "tokens", "aside", "composition", "issued_at", "not_after"})
_COUNTS = ("tokens", "issued_at", "not_after")
_KEY = re.compile(r"[0-9a-f]{64}")


class Refused(Exception):
    """Why a share is not given, or does not hold. ``reason``: one of the
    kernel's (``composition.REASONS``), "" for any other."""

    def __init__(self, why: str, reason: str = "") -> None:
        super().__init__(why)
        self.reason = reason


@dataclass(frozen=True)
class Share:
    program: str
    node: str
    of: str                       # digest of the share above; "" for the root's
    to: str                       # the public key that may cut from it; "" for one that starts nobody here
    lane: str                     # "" for the root's
    host: str
    paths: tuple[str, ...]
    tokens: int                   # set aside for this agent, without cache reads; the root's is what the lanes leave
    issued_at: int
    not_after: int
    aside: Mapping[str, tuple[int, int]] = field(default_factory=dict)       # of who leads on another computer: whom it may start there
    composition: Mapping[str, Any] | None = None                            # the root's alone
    digest: str = ""


def _read(body: Any) -> Share:  # noqa: ANN401 - a document's JSON
    if not isinstance(body, Mapping):
        raise Refused("a share is a map")
    if body.get("v") != VERSION:
        raise Refused(f"a share of version {body.get('v')!r}: this axor-wrap knows {VERSION}")
    if odd := sorted(map(str, set(body) ^ _FIELDS)):
        raise Refused(f"a share with fields this axor-wrap does not know, or without some it needs: {', '.join(odd)}")
    for k in _COUNTS:
        if not _count(body[k]):
            raise Refused(f"{k} is a number, not less than 0")
    paths = body["paths"]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise Refused("paths are files or patterns, one at least")
    if not all(isinstance(body[k], str) for k in ("to", "of", "lane", "host", "node", "program")) or (body["to"] and not _KEY.fullmatch(body["to"])):
        raise Refused("a share names a key, a lane, a computer and the share above it")
    aside = body["aside"]
    if not isinstance(aside, Mapping) or not all(isinstance(v, list) and len(v) == 2 and all(map(_count, v)) for v in aside.values()):
        raise Refused("aside is lane: [agents, tokens]")
    if (body["composition"] is None) is (body["node"] == ROOT) or (body["lane"] == "") is not (body["node"] == ROOT):
        raise Refused("only the root's share has a composition, and only it has no lane")
    if aside and (body["host"] == comp.SELF or body["to"]):
        raise Refused("only who leads on another computer has others set aside")
    return Share(**{**{k: body[k] for k in _FIELDS - {"v", "paths", "aside"}}, "paths": tuple(paths),
                    "aside": {str(k): (v[0], v[1]) for k, v in aside.items()}})


def _count(value: Any) -> bool:  # noqa: ANN401
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _digest(doc: Mapping[str, Any]) -> str:
    from axor_core.kernel import org as ko

    return ko.digest(doc["body"])


def read(doc: Any) -> Share:  # noqa: ANN401
    """What a signed share says; whether it holds is for :func:`holds`."""
    body = doc.get("body") if isinstance(doc, Mapping) else None
    if not isinstance(body, Mapping):
        raise Refused("no share")
    kind = body.get("kind")
    if kind not in ("grant", "share"):
        raise Refused(f"a {kind} is no share")
    got = _read(body.get("share"))
    return Share(**{**got.__dict__, "digest": _digest(doc)})


def granted(grant: Mapping[str, Any]) -> comp.Composition:
    """The composition the operator signed with a tree's grant."""
    try:
        return comp.parse(read(grant["doc"]).composition or {})
    except ValueError as exc:
        raise Refused(f"the lanes of the grant do not hold: {exc}") from None


def root(keys: Mapping[str, Any], program: str, *, to: str, paths: Sequence[str], composition: Mapping[str, Any],
         lasts_s: int, now: int) -> dict[str, Any]:
    """The operator's grant to a tree: ``{doc, chain}``."""
    from axor_wrap import keys as kk

    share = {"v": VERSION, "program": program, "node": ROOT, "of": "", "to": to, "lane": "", "host": comp.SELF, "paths": list(paths), "tokens": 0,
             "aside": {}, "composition": comp.body_of(comp.parse(composition)), "issued_at": now, "not_after": now + lasts_s}
    _read(share)
    body = {"kind": "grant", "org": keys["org"], "doc_id": f"grant/{program}", "seq": now, "issued_at": now,
            "not_after": now + lasts_s, "namespace": kk.namespace(dict(keys), program), "share": share}
    return {"doc": kk._sign(dict(keys), body), "chain": [keys["certs"]["admin"], keys["certs"]["operator"]]}


def by_operator(root_state: Any, crl: Any, namespace: str) -> Callable[[Mapping[str, Any], int], None]:  # noqa: ANN401
    """Whether a tree's grant is signed under this machine's root by the
    operator ``namespace`` belongs to: raises :class:`Refused` when not."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    def holds_(grant: Mapping[str, Any], now: int) -> None:
        if isinstance(root_state, ko.Refusal):
            raise Refused(root_state.reason)
        try:
            got = ko.chain_valid(root_state, grant["chain"], grant["doc"], now, crl, fo.verify)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise Refused(f"the grant cannot be read ({type(exc).__name__})") from None
        if isinstance(got, ko.Refusal):
            raise Refused(f"the grant does not hold: {got.reason}")
        if got.role != "operator" or grant["doc"]["body"].get("namespace") != namespace:
            raise Refused("the grant is not this operator's for this work")
    return holds_


def holds(grant: Mapping[str, Any], cuts: Sequence[Mapping[str, Any]], *, program: str, now: int,
          operator: Callable[[Mapping[str, Any], int], None], composition: comp.Composition | None = None) -> Share:
    """The last share of a chain, when every link of it holds now.
    ``composition``: what commands and a newer spec made of the grant's."""
    from axor_core.federation import org as fo
    from axor_core.kernel.jcs import canonicalize

    operator(grant, now)
    above = read(grant["doc"])
    if grant["doc"]["body"]["kind"] != "grant" or above.node != ROOT or above.of:
        raise Refused("the chain does not begin with a root's share")
    if above.program != program:
        raise Refused(f"the share is for {above.program}")
    _in_time(above, now)
    c, line = composition or granted(grant), []
    for doc in cuts:
        if doc.get("body", {}).get("kind") != "share":
            raise Refused("a grant is only the operator's, at the root")
        got = read(doc)
        if got.of != above.digest or got.program != program:
            raise Refused(f"the share of {got.node} was not cut from that of {above.node}")
        if not above.to or not any(s.get("key") == above.to and fo.verify(above.to, canonicalize(dict(doc["body"])), str(s.get("sig")))
                                   for s in doc.get("sigs") or [] if isinstance(s, Mapping)):
            raise Refused(f"the share of {got.node} is not signed by who holds that of {above.node}")
        if why := _over(got, above, c):
            raise Refused(f"the share of {got.node} is more than that of {above.node}: {why}")
        line.append(live(got, above.node))
        if (no := comp.stands(comp.CompositionState(live=tuple(line)), c, line[-1])) is not None:
            raise Refused(f"the share of {got.node} is not within the lanes in force: {no.why}", no.reason)
        _in_time(got, now)
        above = got
    return above


def live(s: Share, parent: str, *, took: int = 0, waits: bool = False) -> comp.Live:
    """Its holder, as the kernel counts it: the numbers are the signed ones."""
    return comp.Live(id=s.node, parent=parent, lane=s.lane, host=s.host, paths=s.paths, tokens=took if waits else max(s.tokens, took),
                     aside=s.aside, waits=waits)


def _in_time(s: Share, now: int) -> None:
    if now > s.not_after:
        raise Refused(f"the share of {s.node} has ended")


def _over(s: Share, above: Share, c: comp.Composition) -> str:
    """What of ``s`` is more than ``above`` has, whatever else was cut from it."""
    if s.not_after > above.not_after:
        return "time"
    if s.tokens < 1:
        return "tokens"
    if s.to and not getattr(c.lanes.get(s.lane), "spawn_into", ()):
        return f"nobody of lane {s.lane} starts others"
    return next((p for p in s.paths if not inside(p, above.paths)), "")


def cut(above: Share, key: str, *, req: comp.SpawnRequest, state: comp.CompositionState, composition: comp.Composition, to: str,
        lasts_s: float, now: int) -> dict[str, Any]:
    """The share of the agent that ``req`` asks for, signed with the ``key``
    ``above`` names; :class:`Refused` says, for the lead, why there is none."""
    from axor_core.federation import org as fo

    if not above.to or req.parent != above.node:
        raise Refused("this share may not be passed on")
    if now >= above.not_after:
        raise Refused("your time is over")
    got = comp.admit_spawn(state, req, composition)
    if isinstance(got, comp.Refused):
        raise Refused(got.why, got.reason)
    leads = got.host == comp.SELF and bool(composition.lanes[req.lane].spawn_into)
    share = {"v": VERSION, "program": above.program, "node": req.task_id, "of": above.digest, "to": to if leads else "", "lane": req.lane,
             "host": got.host, "paths": list(req.paths), "tokens": got.tokens, "aside": {k: list(v) for k, v in got.aside.items()},
             "composition": None, "issued_at": now, "not_after": min(now + math.ceil(lasts_s), above.not_after)}
    if why := _over(_read(share), above, composition):
        raise Refused(f"more than you have: {why}")
    return fo.sign({"kind": "share", "share": share}, key)


def again(doc: Mapping[str, Any], key: str, **said: Any) -> dict[str, Any]:  # noqa: ANN401
    """The same share with other tokens, or below one that was signed anew."""
    from axor_core.federation import org as fo

    share = {**doc["body"]["share"], **said}
    _read(share)
    return fo.sign({"kind": "share", "share": share}, key)
