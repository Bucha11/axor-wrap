"""What each node of a lead's tree may use, as signed documents (agents/lead_run).

The **root's share** is the operator's: a ``grant`` signed with the key of
Keys when the work starts, its numbers from the signed settings. A lead's
share names a key of its own (``to``), and a share cut from it is signed with
that key: so each names the one above, and a chain of them reaches the
operator. The keeper holds these keys; no agent does.

:func:`cut` signs what a lead asks for its child, or says why not: the
arithmetic is on the keeper's own counts, never on what a lead says it has.
:func:`holds` reads a chain again whenever it is used, and trusts none of what
``cut`` checked: a share only ever narrows the one above.

An unknown version or field is refused, never passed over: it was meant to
bind something.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from axor_wrap.agents.pieces import clash, inside

VERSION = 1
LEVELS = 2                    # that may stand below the root: parents, leaves
NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
ROOT = "root"
_FIELDS = frozenset({"v", "program", "node", "of", "to", "paths", "agents", "starts", "tokens", "levels", "neighbours", "issued_at",
                     "not_after"})
_COUNTS = ("agents", "starts", "tokens", "levels", "issued_at", "not_after")
_KEY = re.compile(r"[0-9a-f]{64}")
_NEAR = re.compile(r"[a-z][a-z0-9-]{0,29}")


class Refused(Exception):
    """Why a share is not given, or does not hold."""


@dataclass(frozen=True)
class Share:
    program: str
    node: str
    of: str                       # digest of the share above; "" for the root's
    to: str                       # the public key that may cut from it; "" for a leaf
    paths: tuple[str, ...]
    agents: int                   # at once, a lead itself counted
    starts: int                   # altogether
    tokens: int                   # altogether, without cache reads; 0: the one above has no ceiling either
    levels: int                   # that may stand below, on this computer
    neighbours: tuple[str, ...]   # the other computers a piece may go to; of a piece that goes to one, that one
    issued_at: int
    not_after: int
    digest: str = ""


@dataclass(frozen=True)
class Taken:
    """What of a share is taken already, by the keeper's count."""
    agents: int = 1               # the lead itself, and the shares of all who run
    starts: int = 0               # started before, and what those who run may still start
    tokens: int = 0               # by the lead and its ended children, and the shares of those who run


def _read(body: Any) -> Share:  # noqa: ANN401 - a document's JSON
    if not isinstance(body, Mapping):
        raise Refused("a share is a map")
    if body.get("v") != VERSION:
        raise Refused(f"a share of version {body.get('v')!r}: this axor-wrap knows {VERSION}")
    if odd := sorted(map(str, set(body) ^ _FIELDS)):
        raise Refused(f"a share with fields this axor-wrap does not know, or without some it needs: {', '.join(odd)}")
    for k in _COUNTS:
        if not isinstance(body[k], int) or isinstance(body[k], bool) or body[k] < 0:
            raise Refused(f"{k} is a number, not less than 0")
    if not body["agents"] or not body["starts"] and body["levels"]:
        raise Refused("a share is for one agent at least")
    paths = body["paths"]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise Refused("paths are files or patterns, one at least")
    near = body["neighbours"]
    if not isinstance(near, list) or not all(isinstance(x, str) and _NEAR.fullmatch(x) for x in near) or not body["levels"] and len(near) > 1:
        raise Refused("neighbours are short names, and one at most where nobody stands below")
    if not isinstance(body["to"], str) or not isinstance(body["of"], str) or (body["to"] and not _KEY.fullmatch(body["to"])):
        raise Refused("a share names a key and the share above it")
    if bool(body["to"]) != bool(body["levels"]):
        raise Refused("only a share with levels below names a key, and each of those does")
    return Share(**{**{k: body[k] for k in _FIELDS - {"v", "paths", "neighbours"}}, "paths": tuple(paths), "neighbours": tuple(near)})


def _digest(doc: Mapping[str, Any]) -> str:
    from axor_core.kernel import org as ko

    return ko.digest(doc["body"])


def _read_doc(doc: Any) -> Share:  # noqa: ANN401
    body = doc.get("body") if isinstance(doc, Mapping) else None
    if not isinstance(body, Mapping):
        raise Refused("no share")
    kind = body.get("kind")
    if kind not in ("grant", "share"):
        raise Refused(f"a {kind} is no share")
    got = _read(body.get("share"))
    return Share(**{**got.__dict__, "digest": _digest(doc)})


def root(keys: Mapping[str, Any], program: str, *, to: str, paths: Sequence[str], agents: int, starts: int, tokens: int,
         lasts_s: int, now: int, levels: int = LEVELS, neighbours: Iterable[str] = ()) -> dict[str, Any]:
    """The operator's grant to a tree: ``{doc, chain}``."""
    from axor_wrap import keys as kk

    share = {"v": VERSION, "program": program, "node": ROOT, "of": "", "to": to, "paths": list(paths), "agents": agents,
             "starts": starts, "tokens": tokens, "levels": levels, "neighbours": sorted(neighbours), "issued_at": now, "not_after": now + lasts_s}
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
          operator: Callable[[Mapping[str, Any], int], None]) -> Share:
    """The last share of a chain, when every link of it holds now."""
    from axor_core.federation import org as fo
    from axor_core.kernel.jcs import canonicalize

    operator(grant, now)
    above = _read_doc(grant["doc"])
    if grant["doc"]["body"]["kind"] != "grant" or above.node != ROOT or above.of or above.levels > LEVELS:
        raise Refused("the chain does not begin with a root's share")
    if above.program != program:
        raise Refused(f"the share is for {above.program}")
    _in_time(above, now)
    for doc in cuts:
        if doc.get("body", {}).get("kind") != "share":
            raise Refused("a grant is only the operator's, at the root")
        got = _read_doc(doc)
        if got.of != above.digest or got.program != program:
            raise Refused(f"the share of {got.node} was not cut from that of {above.node}")
        if not above.to or not any(s.get("key") == above.to and fo.verify(above.to, canonicalize(dict(doc["body"])), str(s.get("sig")))
                                   for s in doc.get("sigs") or [] if isinstance(s, Mapping)):
            raise Refused(f"the share of {got.node} is not signed by who holds that of {above.node}")
        if why := _over(got, above):
            raise Refused(f"the share of {got.node} is more than that of {above.node}: {why}")
        _in_time(got, now)
        above = got
    return above


def _in_time(s: Share, now: int) -> None:
    if now > s.not_after:
        raise Refused(f"the share of {s.node} has ended")


def _over(s: Share, above: Share) -> str:
    """What of ``s`` is more than ``above`` has, whatever else was cut from it."""
    if s.levels >= above.levels:
        return "levels below"
    if s.agents >= above.agents:                      # the lead above is one of its agents
        return "agents"
    if s.starts >= above.starts:                      # starting this one was a start
        return "starts"
    if above.tokens and not 0 < s.tokens <= above.tokens:
        return "tokens"
    if s.not_after > above.not_after:
        return "time"
    if far := sorted(set(s.neighbours) - set(above.neighbours)):
        return f"the neighbours {', '.join(far)}"
    return next((p for p in s.paths if not inside(p, above.paths)), "")


def cut(above: Share, key: str, *, node: str, to: str, paths: Sequence[str], agents: int, starts: int, tokens: int, leads: bool,
        lasts_s: int, taken: Taken, living: Mapping[str, Sequence[str]], files: Iterable[str], now: int,
        neighbours: Iterable[str] = ()) -> dict[str, Any]:
    """A share for a child of ``above``'s holder, signed with its ``key``;
    :class:`Refused` says, for the lead, what is asked too much.

    ``taken``: what is taken of ``above``. ``living``: the paths of the
    children that run. ``files``: what is on the lead's branch now."""
    from axor_core.federation import org as fo

    if not above.levels:
        raise Refused("this share may not be passed on")
    if leads and above.levels < 2:
        raise Refused("nobody below you may lead: start agents that do the work themselves")
    if out := [p for p in paths if not inside(p, above.paths)]:
        raise Refused(f"{', '.join(out[:5])}: not within your files ({', '.join(above.paths[:8])})")
    if why := clash({**living, node: list(paths)}, files):
        raise Refused(f"{why}: wait for the one that works on it, or name the files so that no two could change the same one")
    if (free := above.agents - taken.agents) < agents:
        raise Refused(f"{agents} agents at once asked, {max(0, free)} of your {above.agents} are free: collect what is done first")
    if (left := above.starts - taken.starts) < starts + 1:
        raise Refused(f"it would take {starts + 1} starts and {max(0, left)} of your {above.starts} are left")
    if above.tokens:
        if (left := above.tokens - taken.tokens) < tokens or tokens < 1:
            raise Refused(f"{tokens:,} tokens asked, {max(0, left):,} of your {above.tokens:,} are left")
    if now >= above.not_after:
        raise Refused("your time is over")
    if far := sorted(set(neighbours) - set(above.neighbours)):
        raise Refused(f"{', '.join(far)}: no neighbour that is allowed to you")
    body = {"kind": "share", "share": {
        "v": VERSION, "program": above.program, "node": node, "of": above.digest, "to": to if leads else "",
        "paths": list(paths), "agents": agents, "starts": starts, "tokens": tokens if above.tokens else 0,
        "levels": above.levels - 1 if leads else 0, "neighbours": sorted(set(neighbours)), "issued_at": now, "not_after": min(now + math.ceil(lasts_s), above.not_after)}}
    if why := _over(_read(body["share"]), above):
        raise Refused(f"more than you have: {why}")
    return fo.sign(body, key)
