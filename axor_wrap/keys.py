"""axor Keys, minimal (plan U0): the console composes, this signs.

``axor-wrap keys init`` makes an org on this machine: its root, the owner's
org_admin and operator certificates and the two freshness keys, kept in
``~/.axor/keys/operator.json`` (readable by this user only). It prints the
root's fingerprint, the one ``axor-wrap connect --org-root`` pins.

``axor-wrap keys spec`` and ``keys command`` show what a swarm spec or a
narrowing command changes, in words, against what is in force on the plane,
ask, sign with the operator's key and post it. A spec widens, so it goes with
the org's word that it is current (O1 freshness) and the certificates.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private

YEAR = 365 * 86_400
DAY = 86_400
COMMAND_TTL = 30 * DAY


def path() -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    return home / ".axor" / "keys" / "operator.json"


SIGNING = threading.Lock()              # the daemon signs for a phone and for the factory


def load(*, pending: bool = False) -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit("no keys on this machine: run `axor-wrap keys init` first") from None
    if data.get("pending") and not pending:
        raise SystemExit("these keys wait for the org admin's invite: "
                         "run `axor-wrap keys accept <invite>`")
    return data


def _save(data: dict) -> Path:
    p = path()
    write_private(p, data)
    os.chmod(p.parent, 0o700)
    return p


def init(org: str, operator: str, *, now: int | None = None) -> dict:
    """A new org with one owner. Refuses to overwrite keys already here."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    if path().exists():
        raise SystemExit(f"keys already exist at {path()}: not overwriting them")
    now = int(time.time()) if now is None else now
    keys = {name: fo.new_key() for name in ("root", "recovery", "admin", "operator",
                                            "org_fresh", "fresh")}
    genesis = fo.sign(fo.genesis_body(org, [keys["root"][1]], [keys["recovery"][1]],
                                      created=now), keys["root"][0])

    def cert(serial: str, subject: str, name: str, role: str, issuer: tuple[str, str],
             by: str, kind: str | None = None) -> dict:
        return fo.sign(fo.cert_body(
            org, serial, subject, keys[name][1], role, issuer_id=issuer[0],
            issuer_serial=issuer[1], not_before=now - 60, not_after=now + YEAR,
            service_kind=kind, root_version=1 if issuer[1] == "root" else None), keys[by][0])

    admin = cert("admin-1", operator, "admin", "org_admin", ("root", "root"), "root")
    op = cert("op-1", operator, "operator", "operator", (operator, "admin-1"), "admin")
    org_fresh = cert("fresh-org", f"{operator}-keys", "org_fresh", "service",
                     (operator, "admin-1"), "admin", "freshness")
    fresh = cert("fresh-1", f"{operator}-keys", "fresh", "service", (operator, "op-1"),
                 "operator", "freshness")
    data = {"org": org, "operator": operator, "pinned": ko.fingerprint(genesis),
            "sk": {k: v[0] for k, v in keys.items()}, "genesis": genesis,
            "certs": {"admin": admin, "operator": op, "org_fresh": org_fresh, "fresh": fresh}}
    _save(data)
    return data


# ── a colleague joins the org (PG11 step 3) ──────────────────────────────────
#
# 1. the colleague: ``keys request`` makes their keys here and prints the
#    public halves;
# 2. the org's admin: ``keys invite`` signs their operator certificate (and
#    the one their keys vouch the org's word with) and prints an invite;
# 3. the colleague: ``keys accept`` checks the invite is from the root they
#    were told (its fingerprint), and their keys are whole.

def request(org: str, operator: str) -> dict:
    """The colleague's side, first: keys made here, kept, waiting for the invite."""
    from axor_core.federation import org as fo

    if path().exists():
        raise SystemExit(f"keys already exist at {path()}: not overwriting them")
    keys = {name: fo.new_key() for name in ("operator", "org_fresh", "fresh")}
    _save({"org": org, "operator": operator, "pending": True,
           "sk": {k: v[0] for k, v in keys.items()}})
    return {"kind": "operator_request", "org": org, "operator": operator,
            "operator_pub": keys["operator"][1], "org_fresh_pub": keys["org_fresh"][1]}


def invite(keys: dict, req: dict, *, now: int | None = None) -> dict:
    """The admin's side: the colleague's certificates, from this org's admin."""
    from axor_core.federation import org as fo

    if "admin" not in keys.get("sk", {}):
        raise SystemExit("only the org's admin invites a colleague")
    import re

    if not isinstance(req, dict) or req.get("kind") != "operator_request" or \
            req.get("org") != keys["org"]:
        raise SystemExit(f"not a request to join org {keys['org']}")
    name = str(req.get("operator") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name) or name == keys["operator"]:
        raise SystemExit("a colleague's request names them (a plain lowercase name), not you")
    if not all(isinstance(req.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", req[k])
               for k in ("operator_pub", "org_fresh_pub")):
        raise SystemExit("a request carries its two public keys (hex)")
    now = int(time.time()) if now is None else now
    admin_serial = keys["certs"]["admin"]["body"]["serial"]

    def cert(serial: str, subject: str, pub: str, role: str, kind: str | None = None) -> dict:
        # a little before now: the colleague's clock may run behind ours
        return fo.sign(fo.cert_body(
            keys["org"], serial, subject, str(pub), role, issuer_id=keys["operator"],
            issuer_serial=admin_serial, not_before=now - 3600, not_after=now + YEAR,
            service_kind=kind), keys["sk"]["admin"])

    # serials no other certificate has: never one of ours, nor an earlier invite's
    return {"kind": "operator_invite", "org": keys["org"], "genesis": keys["genesis"],
            "admin": keys["certs"]["admin"],
            "operator": cert(f"op-{name}-{now}", name, req["operator_pub"], "operator"),
            "org_fresh": cert(f"fresh-org-{name}-{now}", f"{name}-keys", req["org_fresh_pub"],
                              "service", "freshness")}


def accept(inv: dict, pinned: str, *, now: int | None = None) -> dict:
    """The colleague's side, last: the invite holds under the root they were
    told (``pinned``) and names the keys made here; then they are whole."""

    keys = load(pending=True)
    if not keys.get("pending"):
        raise SystemExit("these keys are not waiting for an invite")
    try:
        return _accept(keys, inv, pinned, now)
    except (KeyError, TypeError, AttributeError):
        raise SystemExit("not an invite: it lacks its root or its certificates") from None


def _accept(keys: dict, inv: dict, pinned: str, now: int | None) -> dict:
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    if inv.get("kind") != "operator_invite" or inv.get("org") != (keys["org"] or inv.get("org")):
        raise SystemExit(f"not an invite to org {keys['org']}")
    keys["org"] = str(inv["org"])               # who was asked in without knowing its name learns it here
    if ko.fingerprint(inv["genesis"]) != pinned:
        raise SystemExit("the invite's org root is not the one you were told")
    now = int(time.time()) if now is None else now
    root = ko.root_state([inv["genesis"]], pinned, now, fo.verify, {})
    if isinstance(root, ko.Refusal):
        raise SystemExit(f"the org root does not hold: {root.reason}")
    for name in ("operator", "org_fresh"):
        subject = inv[name]["body"].get("subject") or {}
        if subject.get("pubkey") != fo.public_of(keys["sk"][name]) or \
                (name == "operator" and subject.get("id") != keys["operator"]):
            raise SystemExit(f"the invite's {name} certificate is not for the keys made here")
    op = inv["operator"]
    if not isinstance(ko.cert_valid(root, [inv["admin"], op], now, None, fo.verify),
                      ko.Authority):
        raise SystemExit("the invite's certificates do not hold under the org root")
    fresh = fo.sign(fo.cert_body(
        keys["org"], f"fresh-{keys['operator']}", f"{keys['operator']}-keys",
        fo.public_of(keys["sk"]["fresh"]), "service", issuer_id=keys["operator"],
        issuer_serial=op["body"]["serial"], not_before=now - 3600, not_after=now + YEAR,
        service_kind="freshness"), keys["sk"]["operator"])
    keys.pop("pending")
    keys.update({"pinned": pinned, "genesis": inv["genesis"],
                 "certs": {"admin": inv["admin"], "operator": op,
                           "org_fresh": inv["org_fresh"], "fresh": fresh}})
    _save(keys)
    return keys


# ── two operators as one federation ──────────────────────────────────────────
#
# An org admin signs that two operators of the org take each other's word as
# their own (axor_core.federation.org_peer). It holds on a machine that keeps
# it: either of the two ends it by dropping theirs.

def promote(keys: dict, one: str, other: str, *, now: int | None = None) -> dict:
    """``{doc, chain}``: signed by the org's admin."""
    if "admin" not in keys.get("sk", {}):
        raise SystemExit("only the org's admin joins two operators")
    if one == other or not all(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", x) for x in (one, other)):
        raise SystemExit("name two operators of the org")
    now, pair = int(time.time()) if now is None else now, sorted((one, other))
    return {"doc": _sign(keys, {
        "kind": "intra_promotion", "org": keys["org"], "doc_id": f"intra/{'/'.join(pair)}", "seq": 1, "issued_at": now,
        "not_after": now + YEAR, "namespace": "org", "operators": [f"operator/{x}" for x in pair]}, "admin"),
        "chain": [keys["certs"]["admin"]]}


def _promotions_path() -> Path:
    return path().with_name("promotions.json")


def promotions() -> list[dict]:
    """Those this machine keeps; whoever uses one checks it under the root."""
    from axor_wrap.windows import read_list

    return [p for p in read_list(_promotions_path()) if isinstance(p, dict) and isinstance(p.get("doc"), dict)
            and isinstance(p.get("chain"), list)]


def _joins(promotion: dict) -> set[str]:
    body = promotion["doc"].get("body")
    said = body.get("operators") if isinstance(body, dict) else None
    return {str(o).removeprefix("operator/") for o in said} if isinstance(said, list) else set()


def promotion_with(keys: dict, other: str) -> dict | None:
    """The kept one that joins this operator and ``other``, while it is in date."""
    return next((p for p in promotions() if _joins(p) == {keys["operator"], other}
                 and p["doc"]["body"].get("org") == keys["org"]
                 and int(p["doc"]["body"].get("not_after") or 0) > time.time() + 7 * DAY), None)


def keep_promotion(promotion: dict) -> None:
    write_private(_promotions_path(), [*[p for p in promotions() if _joins(p) != _joins(promotion)], promotion])


def drop_promotion(keys: dict, other: str) -> None:
    write_private(_promotions_path(), [p for p in promotions() if _joins(p) != {keys["operator"], other}])


def namespace(keys: dict, swarm: str) -> str:
    return f"operator/{keys['operator']}/swarm/{swarm}"


def _sign(keys: dict, body: dict, by: str = "operator") -> dict:
    from axor_core.federation import org as fo

    return fo.sign(body, keys["sk"][by])


def bundle(keys: dict, ns: str, heads: dict, *, now: int) -> dict:
    """The org's word, as OrgTrust takes it: the root, fresh word from the
    org (no CRL yet) and from the operator for ``ns`` naming ``heads``, the
    chains. Each swarm's namespace has its own word, so signing one swarm
    never makes another's out of date."""
    c = keys["certs"]
    org_f = _sign(keys, {"kind": "freshness", "org": keys["org"], "namespace": "org",
                         "root_version": 1, "crl_seq": 0, "heads": {}, "issued_at": now},
                  "org_fresh")
    ns_f = _sign(keys, {"kind": "freshness", "org": keys["org"],
                        "namespace": ns, "root_version": 1,
                        "crl_seq": 0, "heads": heads, "issued_at": now}, "fresh")
    return {"root": [keys["genesis"]], "crl": None, "crl_chain": [],
            "freshness": [{"statement": org_f, "chain": [c["admin"], c["org_fresh"]]},
                          {"statement": ns_f, "chain": [c["admin"], c["operator"], c["fresh"]]}],
            "certs": [[c["admin"], c["operator"]]]}


def sign_spec(keys: dict, swarm: str, spec: dict, seq: int, *, now: int | None = None) -> dict:
    """``{doc, chain, org}`` for the plane's ``POST /v1/swarms/{swarm}/spec``."""
    from axor_core.kernel import org as ko

    now = int(time.time()) if now is None else now
    body = {**spec, "kind": "spec", "org": keys["org"], "swarm": swarm,
            "doc_id": f"spec/{swarm}", "seq": seq, "issued_at": now, "not_after": now + YEAR,
            "namespace": namespace(keys, swarm)}
    doc = _sign(keys, body)
    return {"doc": doc, "chain": [keys["certs"]["admin"], keys["certs"]["operator"]],
            "org": bundle(keys, body["namespace"], {body["doc_id"]: [seq, ko.digest(body)]}, now=now)}


def sign_command(keys: dict, swarm: str, spec_seq: int, action: str, selector: dict,
                 params: dict | None = None, *, now: int | None = None) -> dict:
    """``{doc, chain}`` for ``POST /v1/swarms/{swarm}/commands``."""
    now = int(time.time()) if now is None else now
    body = {"kind": "command", "org": keys["org"], "swarm": swarm, "spec_seq": spec_seq,
            "doc_id": f"command/{swarm}/{uuid.uuid4().hex}", "seq": 1, "issued_at": now,
            "not_after": now + COMMAND_TTL, "namespace": namespace(keys, swarm),
            "action": action, "selector": selector, **({"params": params} if params else {})}
    return {"doc": _sign(keys, body),
            "chain": [keys["certs"]["admin"], keys["certs"]["operator"]]}


def sign_ceiling(keys: dict, ceiling: dict, seq: int, *, now: int | None = None) -> dict:
    """The org ceiling (O2), signed by the org's admin key: ``{doc, chain}``
    for ``POST /v1/swarms/{swarm}/ceiling``."""
    if "admin" not in keys.get("sk", {}):
        raise SystemExit("only the org's admin signs the org ceiling")
    now = int(time.time()) if now is None else now
    body = {"kind": "org_ceiling", "org": keys["org"], "doc_id": "org_ceiling", "seq": seq,
            "issued_at": now, "not_after": now + YEAR, "namespace": "org", "ceiling": ceiling}
    return {"doc": _sign(keys, body, "admin"), "chain": [keys["certs"]["admin"]]}


# ── programs (PG3, PG11) ─────────────────────────────────────────────────────

def swarm_chain(keys: dict, swarm: str, pubkey: str, *, now: int | None = None) -> list:
    """The chain that makes ``pubkey`` (the swarm's federation key) this
    operator's swarm: a ``service: swarm`` certificate from the operator."""
    from axor_core.federation import org as fo

    now = int(time.time()) if now is None else now
    cert = fo.sign(fo.cert_body(
        keys["org"], f"swarm-{swarm}-{now}", swarm, pubkey, "service",
        issuer_id=keys["operator"], issuer_serial=keys["certs"]["operator"]["body"]["serial"],
        not_before=now - 60, not_after=now + 30 * DAY, service_kind="swarm"),
        keys["sk"]["operator"])
    return [keys["certs"]["admin"], keys["certs"]["operator"], cert]


def program_owner(keys: dict, program: str, *, now: int | None = None) -> dict:
    """This operator becomes ``program``'s owner: a key of its own and a
    ``program_owner`` certificate from the org admin, constrained to the
    program. Kept with the keys; made once."""
    from axor_core.federation import org as fo

    held = keys.get("programs", {}).get(program)
    if held:
        return held
    if "admin" not in keys.get("sk", {}):
        raise SystemExit("only the org's admin issues a program-owner certificate")
    now = int(time.time()) if now is None else now
    sk, pk = fo.new_key()
    cert = fo.sign(fo.cert_body(
        keys["org"], f"po-{program}", keys["operator"], pk, "program_owner",
        issuer_id=keys["operator"], issuer_serial=keys["certs"]["admin"]["body"]["serial"],
        not_before=now - 60, not_after=now + YEAR, constraints={"program": program}),
        keys["sk"]["admin"])
    held = {"sk": sk, "cert": cert}
    keys.setdefault("programs", {})[program] = held
    _save(keys)
    return held


def sign_program(keys: dict, body: dict, seq: int, *, now: int | None = None) -> dict:
    """``{doc, chain}``: the program (PG1) as its owner signs it."""
    program = str((body.get("program") or {}).get("id") or "")
    if not program:
        raise SystemExit("a program names its id (program.id)")
    owner = program_owner(keys, program, now=now)
    now = int(time.time()) if now is None else now
    body = {**body, "kind": "program", "org": keys["org"], "doc_id": f"program/{program}",
            "seq": seq, "issued_at": now, "not_after": now + YEAR,
            "namespace": f"program/{program}", "scope": {"program": program}}
    return {"doc": _sign_with(body, owner["sk"]),
            "chain": [keys["certs"]["admin"], owner["cert"]]}


def post_program(call: Any, keys: dict, signed: dict) -> None:  # noqa: ANN401
    """The program to the plane, with the org's root: the plane checks the
    signature before it keeps a version, and a program may have no swarm
    there that brought the root already."""
    program = signed["doc"]["body"]["program"]["id"]
    call("POST", f"/v1/programs/{program}", {**signed, "org": {"root": [keys["genesis"]]}})


def _sign_with(body: dict, sk: str) -> dict:
    from axor_core.federation import org as fo

    return fo.sign(body, sk)


# ── in words ─────────────────────────────────────────────────────────────────

def describe_ceiling(old: dict | None, new: dict) -> list[str]:
    """The org ceiling in words: every cap, and what changed."""
    names = {"max_replicas_per_lane": "agents per lane", "max_replicas_total": "agents in all",
             "usd_per_hour": "$ per hour", "usd_total": "$ in all",
             "tokens_per_hour": "tokens per hour", "tokens_total": "tokens in all", "runtimes": "runtimes",
             "providers": "providers", "account_classes": "account classes"}
    out = []
    for key, name in names.items():
        was, now = (old or {}).get(key), new.get(key)
        if was == now and now is None:
            continue
        show = (lambda v: "no cap" if v is None else  # noqa: E731
                ", ".join(v) if isinstance(v, list) else str(v))
        out.append(f"  {name}: {show(now)}" + (f" (was {show(was)})" if old and was != now
                                                 else ""))
    return out or ["  no caps"]


def enforced(body: Any, what: str) -> None:  # noqa: ANN401
    """Raises SystemExit when a spec, an org ceiling, a command's params or a
    program about to be signed names a limit nothing would enforce: a
    signature would say that it holds."""
    from axor_core.kernel import program as pg
    from axor_core.kernel import swarm as sw

    # an axor-core from before it could tell signs them as it did
    ask = getattr(pg if what == "program" else sw, "not_enforced", None)
    if ask is not None and (why := ask(body)):
        raise SystemExit(f"not signed: {why}")
    if what == "spec" and isinstance(body, dict) and (body.get("template") or {}).get("id") == sw.LEAD:
        raise SystemExit("not signed: a swarm that an agent leads is said in agents, run_tokens, lead, templates and lanes")


def _limit(n: int | None) -> str:
    return "no limit" if n is None else str(n)


def _effective(body: dict | None, seq: int) -> Any:  # noqa: ANN401
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    if body is None:
        return None
    spec = sw.parse_signed_spec(body, seq)
    if isinstance(spec, ko.Refusal):
        raise SystemExit(f"the spec does not hold: {spec.reason}")
    return sw.effective(spec)


def _agents(n: int) -> str:
    return f"{n} agent" + ("" if n == 1 else "s")


def _focus(text: str) -> str:
    # whole: it is what the agents are told, and what is signed is what is shown
    return json.dumps(text)


def _composed(c: Any) -> dict[str, list[str]]:  # noqa: ANN401
    """The lanes of a swarm that an agent leads, in words: what of each may
    change stands at a place of its own."""
    from axor_core.kernel import composition as comp

    from axor_wrap.tools import engine

    def runs(name: str) -> str:
        said = " ".join(x for x in (c.templates[name].get("runtime", ""), c.templates[name].get("model", "")) if x)
        if tool := engine.of_template(name):          # outside-tools §11.1
            return f"{tool}, a tool outside axor, does each piece whole (what it says is outside text); it drives {said}"
        return said

    caps = comp.lane_caps(c)
    where = {comp.SELF: "this computer"}
    out = {"at once": [_agents(c.agents) + " with the one that leads", f"{c.spawns_total:,} starts at most", f"{c.run_tokens:,} tokens at most"],
           "the lead": [runs(c.lead)]}
    for name, r in sorted(c.lanes.items()):
        out[f"lane {name}"] = [
            runs(r.template), f"up to {caps[name]} at once ({r.share}% of {c.agents}{f', no fewer than {r.min}' if r.min else ''})",
            f"{comp.lane_tokens(c, name):,} tokens ({r.tokens}%)", "on " + ", else ".join(where.get(h, h) for h in r.hosts),
            "only reads" if name == c.review else "writes in " + ", ".join(r.paths) if not r.spawn_into else "leads others in " + ", ".join(r.paths),
            f"starts agents in {', '.join(r.spawn_into)}, {r.max_depth} below it" if r.spawn_into else "starts nobody",
            f"shares its places with the others of {r.pool}" if r.pool else "keeps to its own places"]
    if c.assign:
        out["by rule"] = [f"{', '.join(paths)} only to lane {lane}" for paths, lane in c.assign]
    return out


_USUAL = {"starts nobody", "keeps to its own places"}


def _changed(old: Any, new: Any) -> list[str]:  # noqa: ANN401
    """What one composition has that the other has not, a line for each lane."""
    was, now = _composed(old) if old else {}, _composed(new) if new else {}
    lines = []
    for key in list(dict.fromkeys([*was, *now])):
        b, a = was.get(key), now.get(key)
        if a is None:
            lines.append(f"{key} removed" + (": its agents stop" if key.startswith("lane ") else ""))
        elif b is None:
            lines.append(f"{key}{' added' if old else ''}: " + "; ".join(x for x in a if x not in _USUAL))
        elif b != a:
            lines.append(f"{key}: " + ("; ".join(f"{x} → {y}" for x, y in zip(b, a, strict=True) if x != y) if len(a) == len(b)
                                       else f"{'; '.join(b)} → {'; '.join(a)}"))
    return lines


def describe_spec(old: dict | None, new: dict, dropped: list[dict] | None = None) -> list[str]:
    """What a new spec version changes against the one in force, one line
    per change; for a new swarm, everything it signs. ``dropped``: the
    commands in force, which a new version ends. Raises SystemExit when the
    new one does not hold."""
    from axor_core.kernel import composition as comp
    from axor_core.kernel import swarm as sw

    after = _effective(new, 1)
    before = _effective(old, 1) if old is not None else None
    lines = [] if before is not None else ["a new swarm"]
    # one that an agent leads: the lanes it starts others in, and no agents of the spec's own
    has, had = {} if after.composition else after.lanes, {} if before is None or before.composition else before.lanes
    lines += _changed(before.composition if before else None, after.composition)
    for name in sorted({*had, *has}):
        b, a = had.get(name), has.get(name)
        spec_b = before.spec.lanes.get(name) if before else None
        spec_a = after.spec.lanes.get(name)
        if a is None:
            lines.append(f"lane {name} removed: {_agents(sum(b.replicas.values()))} stop")
            continue
        if b is None:
            mix = ", ".join(f"{v} {n}" for v, n in sorted(a.replicas.items()))
            lines.append(f"lane {name}{'' if before is None else ' added'}: "
                         f"{_agents(sum(a.replicas.values()))} ({mix}), open_prs {_limit(a.open_prs)}, "
                         f"open_prs_per_agent {_limit(a.open_prs_per_agent)}")
            if spec_a.focus:
                lines.append(f"lane {name} focus: {_focus(spec_a.focus)}")
            continue
        for v in sorted(set(b.replicas) | set(a.replicas)):
            was, now = b.replicas.get(v, 0), a.replicas.get(v, 0)
            if was != now:
                label = name if v == "default" else f"{name}/{v}"
                lines.append(f"{label}: {was} → {_agents(now)}")
        for key in ("open_prs", "open_prs_per_agent"):
            if getattr(b, key) != getattr(a, key):
                lines.append(f"{name} {key}: {_limit(getattr(b, key))} → {_limit(getattr(a, key))}")
        if spec_b.focus != spec_a.focus:
            lines.append(f"lane {name} focus: {_focus(spec_b.focus)} → {_focus(spec_a.focus)}")
    for key in sorted(sw._SPEC_KEYS - {"swarm"} - comp.KEYS):
        if old is None:
            if key in new:
                lines.append(f"{key}: {json.dumps(new[key])}")
        elif old.get(key) != new.get(key):
            lines.append(f"{key}: {json.dumps(old.get(key))} → {json.dumps(new.get(key))}")
    for env in dropped or []:
        body = (env.get("doc") or {}).get("body") or {}
        where = ", ".join(f"{k}={v}" for k, v in sorted((body.get("selector") or {}).items()))
        lines.append(f"ends the command in force: {body.get('action')} on "
                     f"{where or 'the whole swarm'}")
    return lines or ["no change"]


def describe_command(action: str, selector: dict, params: dict | None,
                     slots: list[dict]) -> str:
    """The command and how many of the live agents it reaches."""
    from axor_core.kernel import swarm as sw

    live = [s for s in slots if s.get("state") == "signed"]
    hit = [s for s in live if sw.matches(selector, s.get("labels") or {})]
    where = ", ".join(f"{k}={v}" for k, v in sorted(selector.items())) or "the whole swarm"
    extra = f" {json.dumps(params)}" if params else ""
    return f"{action}{extra} on {where}: reaches {len(hit)} of {_agents(len(live))} running"


_HELD = {"pause": "nothing new begins; who runs goes on", "drain": "nothing new begins; who runs goes on",
         "stop": "who runs stops, and nothing new begins", "quarantine": "who runs stops, and nothing new begins"}


def _describe_on_lanes(old: dict, commands: list[dict], action: str, selector: dict, params: dict | None) -> list[str] | None:
    """A command on a swarm that an agent leads, by what comes of it; None: it
    has no lanes of that kind, or the command is not about them. SystemExit
    when it would not hold: it raises something, or names no lane."""
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    eff = _effective(old, old["seq"])
    if eff.composition is None or action not in {*_HELD, "scale_down", "throttle"}:
        return None
    for i, env in enumerate(commands):
        got = sw.apply_command(eff, {**env["doc"]["body"], "doc_id": f"was-{i}"})
        eff = eff if isinstance(got, ko.Refusal) else got
    after = sw.apply_command(eff, {"action": action, "swarm": old["swarm"], "spec_seq": old["seq"], "doc_id": "new", "selector": selector, "params": params or {}})
    if isinstance(after, ko.Refusal):
        raise SystemExit(f"not signed: {after.reason}")
    where = f"lane {selector['lane']}" if selector.get("lane") else "the whole swarm"
    if action in _HELD:
        return [f"{action} on {where}: {_HELD[action]}"]
    return [f"{action} on {where}; nobody stops for a lower number, and nobody new starts above it:",
            *(f"  {x}" for x in _changed(eff.composition, after.composition) or ["no change"])]


# ── the command line ─────────────────────────────────────────────────────────

def _pairs(items: list[str], what: str) -> dict[str, str]:
    out = {}
    for item in items:
        k, sep, v = item.partition("=")
        if not sep or not k or not v:
            raise SystemExit(f"{what} is KEY=VALUE, not {item!r}")
        out[k] = v
    return out


def _number(v: str) -> int | float:
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            raise SystemExit(f"{v!r} is not a number") from None


def _param(key: str, v: str) -> Any:  # noqa: ANN401
    """A lane's computers and files are lists; the rest are numbers, or a share in %."""
    if key in ("hosts", "paths"):
        return [x.strip() for x in v.split(",") if x.strip()]
    return _number(v.removesuffix("%"))


def _plane() -> Any:  # noqa: ANN401
    from axor_wrap import connection
    from axor_wrap.worker import http_client

    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        raise SystemExit("not connected: run `axor-wrap connect <url> --key <operate key>`")
    return http_client(url, key)


Ask = Callable[[list[str]], bool]


def _confirm(lines: list[str], yes: bool | Ask) -> bool:
    """Ask the person, in this machine's words: here at the terminal, or
    (``yes`` a callable) through their paired phone (sign_request). What a
    terminal would act on (an escape, a line break) is shown, never sent to it."""
    lines = ["".join(c if c.isprintable() else repr(c)[1:-1] for c in line) for line in lines]
    if callable(yes):
        return yes(lines)
    for line in lines:
        print(f"  {line}")
    if yes:
        return True
    return input("sign? [y/N] ").strip().lower() in ("y", "yes")


def _in_force(call: Any, keys: dict, swarm: str) -> tuple[dict | None, list]:  # noqa: ANN401
    """The spec body in force (or None) and its commands: what this operator
    signed, by their own keys' word, not the plane's. A version the plane
    shows that does not hold is no version: then all of a new one is shown."""
    from axor_core.kernel import org as ko

    from axor_wrap.agents.signed import _fo_verify
    from axor_wrap.worker import WorkerError

    try:
        held = call("GET", f"/v1/swarms/{swarm}/documents", None)
    except WorkerError as exc:
        if exc.status != 404:
            raise
        held = {}
    now = int(time.time())
    root = ko.root_state([keys["genesis"]], keys["pinned"], now, _fo_verify, {})

    def mine(env: Any, kind: str) -> dict | None:  # noqa: ANN401
        try:
            body = env["doc"]["body"]
            holds = ko.chain_valid(root, env["chain"], env["doc"], now, None, _fo_verify,
                                   as_signed=True)
        except (TypeError, KeyError, AttributeError, ValueError):
            return None
        return body if isinstance(holds, ko.Authority) and body.get("kind") == kind and \
            body.get("swarm") == swarm and body.get("namespace") == namespace(keys, swarm) else None

    shown = mine(held.get("spec"), "spec")
    last = ((keys.get("last") or {}).get("spec") or {}).get(swarm)      # signed on this machine
    if last is not None and (shown is None or shown["seq"] < last["seq"]):
        shown = last
    return shown, [c for c in held.get("commands") or [] if mine(c, "command")]


def _post_spec(call: Any, keys: dict, swarm: str, new: dict, yes: bool | Ask) -> bool:  # noqa: ANN401
    """Show a spec version against the one in force, ask, sign, post."""
    from axor_core.kernel import swarm as sw

    enforced(new, "spec")
    old, commands = _in_force(call, keys, swarm)
    new = {**{k: v for k, v in new.items() if k in sw._SPEC_KEYS}, "swarm": swarm}
    if not _confirm([f"swarm {swarm}:", *describe_spec(old, new, commands), _mark(new)], yes):
        return False
    # never behind what this machine signed: a plane that lost the swarm, or
    # two signatures in one second, would leave it waiting
    last = keys.setdefault("last", {"issued_at": 0, "seq": {}})
    seq = max(old["seq"] if old else 0, last["seq"].get(swarm, 0)) + 1
    now = max(int(time.time()), last["issued_at"] + 1)
    if keys.get("ceiling"):            # a new swarm is under the org ceiling from its start
        call("POST", f"/v1/swarms/{swarm}/ceiling", keys["ceiling"])
    signed = sign_spec(keys, swarm, new, seq, now=now)
    call("POST", f"/v1/swarms/{swarm}/spec", signed)
    last["issued_at"], last["seq"][swarm] = now, seq
    last.setdefault("spec", {})[swarm] = signed["doc"]["body"]
    _save(keys)
    print(f"signed and posted: spec {swarm} version {seq}")
    return True


def _post_command(call: Any, keys: dict, swarm: str, action: str, selector: Any,  # noqa: ANN401
                  params: Any, yes: bool | Ask) -> bool:  # noqa: ANN401
    """Show a command and how many agents it reaches, ask, sign, post."""
    old, commands = _in_force(call, keys, swarm)
    if old is None:
        raise SystemExit(f"swarm {swarm} has no spec in force: nothing to command")
    if not isinstance(selector, dict) or not isinstance(params or {}, dict):
        raise SystemExit("a command's selector and params are maps")
    enforced(params, "command")
    lines = _describe_on_lanes(old, commands, action, selector, params)
    if lines is None:
        lines = [describe_command(action, selector, params or None, call("GET", f"/v1/swarms/{swarm}", None).get("slots") or [])]
    if not _confirm([f"swarm {swarm}, spec version {old['seq']}:", *lines], yes):
        return False
    call("POST", f"/v1/swarms/{swarm}/commands",
         sign_command(keys, swarm, old["seq"], action, selector, params or None))
    print(f"signed and posted: {action}")
    return True


def _post_ceiling(call: Any, keys: dict, new: dict, yes: bool | Ask) -> bool:  # noqa: ANN401
    """Show the org ceiling against the one in force, ask, sign, post it to
    every swarm of the org (each machine applies it over its spec)."""
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    from axor_wrap.worker import WorkerError

    if isinstance(sw.parse_ceiling(new), ko.Refusal):
        raise SystemExit(sw.parse_ceiling(new).reason)
    enforced(new, "ceiling")
    held = keys.get("ceiling")
    old = held["doc"]["body"]["ceiling"] if held else None
    if not _confirm(["org ceiling, over every swarm:", *describe_ceiling(old, new)], yes):
        return False
    last = keys.setdefault("last", {"issued_at": 0, "seq": {}})
    now = max(int(time.time()), last["issued_at"] + 1)
    env = sign_ceiling(keys, new, (held["doc"]["body"]["seq"] if held else 0) + 1, now=now)
    keys["ceiling"], last["issued_at"] = env, now
    _save(keys)
    for swarm in call("GET", "/v1/swarms", None)["swarms"]:
        try:
            call("POST", f"/v1/swarms/{swarm}/ceiling", env)
        except WorkerError as exc:
            if exc.status != 409:
                raise
            # another org's swarm in the same workspace: this ceiling is not over it
            print(f"swarm {swarm} did not take it: {exc}")
    print(f"signed and posted: org ceiling version {env['doc']['body']['seq']}")
    return True


def _post_launch(call: Any, keys: dict, swarm: str, r: dict,  # noqa: ANN401
                 yes: bool | Ask, *, led: bool = False) -> bool:
    """Start from the console: the swarm runs a program of its own on this
    machine; with a composition an agent cuts it and starts the others in its
    lanes (``led``: the factory prepared that one). Shown in this machine's words, then signed: the swarm's spec
    (shown against the one in force; its one peer the program's gateway,
    taking the program's tasks in every lane of its own), the program (this machine its
    gateway), and the run kept here for the daemon."""
    from axor_core.federation import org as fo
    from axor_core.kernel import program as pg
    from axor_core.kernel import swarm as sw

    from axor_wrap.agents import base_branch, lead_files, program_finish, program_gate, programs_here
    from axor_wrap.agents import program_run as pr
    from axor_wrap.agents.swarm_run import RUNTIMES, federation_key

    enforced(r.get("spec"), "spec")
    task = r.get("program") or {}
    spec = {k: v for k, v in (r.get("spec") or {}).items() if k in sw._SPEC_KEYS}
    work = {"feature": str(task.get("feature", "")), "repo": str(task.get("repo", "")),
            **{k: task.get(k) or {} for k in ("workstreams", "after", "checks", "asks")}}
    why = pg.single_swarm_holds(swarm, **work)
    if why:
        raise SystemExit(f"refused: {why}")
    lead, composed = None, _effective({**spec, "swarm": swarm}, 1).composition
    if composed and not led:
        if list(work["workstreams"].values()) != [["**"]] or work["asks"]:
            raise SystemExit("refused: a lead takes the whole work, and is asked no questions")
        lead, r = lead_files.alone(spec, work["feature"], work["repo"], route=_route_of(r.get("route"))), {**r, "slots": 1}
    elif r.get("route") and not lead:
        raise SystemExit("refused: checkpoints are walked by a swarm an agent leads")
    body = pg.single_swarm(keys["operator"], swarm, **work, egress=spec.get("egress") or ())
    alone = bool(composed) or (spec.get("template") or {}).get("id") in ("single", "tree")
    if alone:                                # nobody of it reviews: the factory has a swarm's whole change reviewed
        body["ceiling"] = {**body["ceiling"], "cross_member_review": False}
    body["ceiling"] = {**body["ceiling"], "protected_paths": list(program_finish.AGENT_GUARD)}
    merged = pr.merged_here(swarm, work["feature"])
    runtimes = lead_files.runtimes_here(composed) if composed else sorted({str(v.get("runtime")) for v in (spec.get("variants") or {}).values()
                       if isinstance(v, dict)} & set(RUNTIMES))
    if not runtimes:
        raise SystemExit(f"refused: no lane of {swarm} runs an agent CLI here "
                         f"({', '.join(RUNTIMES)}): give its variants a runtime")
    if not r.get("issue"):                   # started again from the page: still that issue's work
        held = next((e for e in programs_here.entries() if e["program"] == swarm), {})
        r = {**r, "issue": held.get("issue"),
             **({"base": held["base"]} if held.get("issue") and held.get("base") else {})}
    run = programs_here.entry(swarm, r, runtimes=runtimes, now=time.time())
    if (engine := r.get("engine")) is not None:      # another tool does the whole issue (outside-tools §11.1)
        from axor_wrap.tools import engine as engines

        name = str(engine.get("name") or "") if isinstance(engine, dict) else ""
        if not name or (spec.get("template") or {}).get("id") != "single":
            raise SystemExit("refused: an engine does one issue whole, in the way single")
        said = {"engines": engine.get("engines") or {}, "outside": {"level": engine.get("level")}}
        if why := engines.refusal(name, said, run["checkout"], ready=False):
            raise SystemExit(f"refused: {why}")
        run["engine"] = {"name": name, "engines": said["engines"], "level": engines.needed(said)}
    try:
        base = base_branch.look(run["checkout"], run.get("base", ""))
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    run["base"] = base.ref
    why = program_gate.cannot_start(shlex.split(run["check"]), Path(run["checkout"]))
    if why:
        raise SystemExit(f"refused: {why}")
    # the console names no peer: the swarm's one peer is this program's gateway
    spec["peers"] = {f"program-{swarm}": {
        "level": "L2", "public_key": fo.public_of(federation_key(f"program-{swarm}")),
        "receive_lanes": [sw.LEAD] if composed else sorted(spec.get("lanes") or {})}}
    old, commands = _in_force(call, keys, swarm)
    # the task line by line, each marked: none of its lines reads as this machine's own
    title, *more = str(task.get("feature") or "").splitlines() or [""]
    lines = [f"start: swarm {swarm} works on {task.get('repo')}: {title}",
             *(f"  | {line}" for line in more if line.strip()),
             *([f"  its pull request closes issue #{run['issue']}"] if run.get("issue") else []),
             *([f"  work handed over on this computer: it goes to the branch {run['into']} here, and no pull request opens"]
               if run.get("into") else []),
             *[line for ws, paths in work["workstreams"].items() for line in (
                 f"  workstream {ws}: {', '.join(paths)}"
                 + "".join(f" ({p} is not in the repository yet)" for p in paths
                           if not re.search(r"[*?\[]", p) and not (Path(run["checkout"]) / p).exists())
                 + (f" (after {', '.join(work['after'][ws])})" if work["after"].get(ws) else "")
                 + (" - already merged: nothing runs on it again" if ws in merged else ""),
                 *(f"    its gate also runs `{c}` (sandboxed)" for c in work["checks"].get(ws, [])),
                 *(f"    its author is asked: {q['q']} Expected: {q['a']}"
                   for q in work["asks"].get(ws, [])))],
             f"  in {run['checkout']}, each head checked by `{run['check']}` (sandboxed), "
             + ("the whole reviewed by another agent, " if lead else
                f"written by {run['engine']['name']}, a tool outside axor (what it says is outside text), and then "
                f"reviewed by an agent of axor's ({', '.join(runtimes)}), " if run.get("engine") else
                "NOT reviewed by another agent, " if alone else "reviewed by another agent, ")
             + f"merged into program/{swarm}; {base.name} only by "
             + ("your merge of that branch" if run.get("into") else "your PR"),
             f"  it starts at {base.ref}" + (f" ({base.note})" if base.note else ""),
             f"  agents: {', '.join(runtimes)} (these CLIs, signed in on this machine), "
             + (f"one leads: it cuts the work and says in which of the lanes below each piece is done, for {lead['hours']} hours at most; "
                "one more plans what must be true at the end" if lead else f"{run['slots']} at once"),
             *([f"  it may give pieces to {', '.join(sorted(lead['neighbours']))}"] if lead and lead["neighbours"] else []),
             *(["  its checkpoints, as you sign them now:", *(f"    {x}" for x in describe_route(lead["route"]))]
               if lead and lead.get("route") else []),
             f"swarm {swarm}:", *describe_spec(old, {**spec, "swarm": swarm}, commands),
             _mark({"spec": spec, "run": {k: v for k, v in run.items() if k != "signed_at"},
                    "program": body, **({"lead": lead} if lead else {})})]
    if not _confirm(lines, yes):
        return False
    if not _post_spec(call, keys, swarm, spec, True):
        return False
    run["seq"] = seq = max(_program_seq(call, swarm), _kept_seq(swarm)) + 1
    post_program(call, keys, pr.sign_and_keep(keys, body, seq))
    if lead:                                 # not before: what is in force goes on with its own job
        lead_files.prepare(keys, swarm, {"checkout": run["checkout"], "check": run["check"], "base": run["base"], "lead": lead})
    elif not led:
        lead_files.unled(swarm)
    programs_here.keep(run)
    print(f"started: this machine's daemon runs program {swarm} "
          "(stop it from the console)")
    return True


def _post_factory(r: dict, yes: bool | Ask) -> bool:
    """Lead a repository's labelled issues to pull requests here, or stop
    (agents/factory). This is the one signature: under it the label starts work."""
    from axor_wrap.agents import factory, factory_settings, program_gate, programs_here

    repo = str(r.get("repo") or "")
    if not r.get("on"):
        if not _confirm([f"stop taking the issues of {repo}: what was started goes on"], yes):
            return False
        if not factory.drop(repo):
            raise SystemExit(f"refused: the issues of {repo} are not taken on this computer")
        return True
    try:
        settings = factory_settings.read(r.get("settings"))
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    from axor_wrap.agents.factory import cli_of

    used = sorted({x["runtime"] for x in (cli_of(settings), settings["reviewer"], *settings["others"])})
    run = programs_here.entry("factory", r, runtimes=used, now=time.time())
    why = run["check"] and program_gate.cannot_start(shlex.split(run["check"]), Path(run["checkout"]))
    if why:
        raise SystemExit(f"refused: {why}")
    entry = {"repo": repo, "checkout": run["checkout"], "check": run["check"], "settings": settings}
    checked = f"`{run['check']}`" if run["check"] else \
        "a command this computer finds itself: the usual ones, else an agent's that it saw pass"
    if not _confirm([f"lead the labelled issues of {repo} to pull requests, in {run['checkout']}",
                     *(f"  {line}" for line in factory_settings.words(settings)),
                     f"  each change is checked by {checked} (sandboxed; only what stands before :: has a network)",
                     "  this computer looks once a minute with its gh, signs each issue's work, pushes its branch,",
                     "  opens its pull request and writes to the issue by itself; merging stays yours",
                     "  a change of what CI runs is not pushed before a person allows it on the issue",
                     _mark(entry)], yes):
        return False
    factory.keep(entry)
    return True


def _post_go(keys: dict, r: dict, yes: bool | Ask) -> bool:
    """An issue that waits for a person goes on: its plan is approved, or what
    stopped is tried again (agents/factory). The yes is for exactly the plan
    and the text shown; the factory's next look takes it."""
    from axor_wrap.agents import factory
    from axor_wrap.work import items

    repo, n = str(r.get("repo") or ""), r.get("issue")
    if r.get("item") is not None:                # work a tool on this computer handed over (axor_wrap.work)
        n = str(r["item"])
        if not items.valid(n):
            raise SystemExit("refused: a go names an item by its id, w-…")
    elif not isinstance(n, int) or isinstance(n, bool):
        raise SystemExit("refused: a go names an issue by its number")
    at = f"{repo} item {n}" if isinstance(n, str) else f"{repo}#{n}"
    try:
        e, it = factory.asked_go(repo, n)
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    wanted, most = factory.mark(it), factory._most(e, it)
    why, text = (factory.plain(x).splitlines() for x in (it.get("why"), it["body"]))
    if not _confirm([(f"approve the plan of {at}" if it["stage"] == "plan" else
                      f"let {at} begin: it came from {it.get('from')}, and its text becomes your words" if it["stage"] == "waiting"
                      else f"let {at} go on")
                     + f": {factory.plain(it['title'])}",
                     "  the plan:" if it["stage"] == "plan" else "  it had stopped:", *(f"    {line}" for line in why),
                     f"  it took {it.get('tokens', 0):,} tokens; it may take "
                     + (f"{most:,} more" if most else "as many more as it needs")
                     + f", in {e['settings']['rounds']} more rounds",
                     "  the text it works on:", *(f"    {line}" for line in text[:GO_LINES]),
                     *([f"    ... {len(text) - GO_LINES} more lines: read them on the {'item' if isinstance(n, str) else 'issue'}"] if len(text) > GO_LINES else []),
                     _mark({"repo": repo, ("item" if isinstance(n, str) else "issue"): n, "go": wanted, "tokens": most})], yes):
        return False
    factory.go(e["repo"], n, wanted, keys["operator"])
    print(f"{at} goes on within a minute")
    return True


def _route_of(gates: Any) -> list[dict]:  # noqa: ANN401
    """Checkpoints its owner wrote, as they hold; [] for none (its lead's planner writes them)."""
    from axor_wrap.agents import checkpoints

    if not gates:
        return []
    got = checkpoints.held(gates)
    if not got or len(got) != len(gates):
        raise SystemExit("refused: these checkpoints do not hold: each has an id, a goal and a check, and "
                         "names only outputs of itself or one before it")
    return got


def describe_route(gates: list[dict]) -> list[str]:
    """A swarm's checkpoints, as its owner signs them: the questions with their answers, which no agent sees."""
    kinds = {"tests_pass": "the project's check passes", "test_fails_at_base": "the test {test} fails on the code it began from",
             "file_exists": "{path} is there"}
    out = []
    for i, g in enumerate(gates, 1):
        out.append(f"{i}. {g['id']}: {g['goal']}")
        out += [f"     checked: {kinds[w['kind']].format(**{k: v.replace('$out.', 'output ') for k, v in w['args'].items()})}"
                for w in g["world"]]
        out += [f"     output {o['name']} ({o['kind']})" for o in g["outputs"]]
        out += [f"     asked of the agents, who do not see it: {q['text']} => {q['expected']}"
                + (f" (one of {', '.join(q['choices'])})" if q.get("choices") else f" ({q['schema']})")
                + (", confirmed: a wrong answer holds the work" if q.get("sure") else "") for q in g["questions"]]
        out.append(f"     a piece goes again at most {g.get('attempts') or 2} times for a point of it its agent had wrong"
                   if g["questions"] and g.get("ask") is not False else "     nobody is asked")
    return out


def _post_route(call: Any, keys: dict, swarm: str, gates: Any, yes: bool | Ask) -> bool:  # noqa: ANN401
    """A new version of the checkpoints of a swarm that runs here: shown against
    the version it walks, signed over it, posted."""
    from axor_wrap.agents import lead_files, route_doc

    if not (got := _route_of(gates)):
        raise SystemExit("refused: a route is at least one checkpoint")
    try:
        pinned = json.loads((lead_files.folder(swarm) / "state.json").read_text(encoding="utf-8"))["pinned"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(f"refused: swarm {swarm} walks no signed checkpoints on this computer") from None
    version = int(pinned["version"]) + 1
    if not _confirm([f"swarm {swarm}: checkpoints, version {version} over {version - 1}:", *describe_route(got)], yes):
        return False
    call("POST", f"/v1/swarms/{swarm}/route", route_doc.sign(
        keys, swarm, got, version=version, run={"run_id": pinned["run_id"], "previous": pinned["hash"]}))
    print(f"signed and posted: checkpoints of {swarm}, version {version}")
    return True


def _post_finish(keys: dict, program: str, yes: bool | Ask) -> bool:
    """The program's work goes to its base branch: shown here, then a process of its own
    runs every check again at exactly the head shown and opens the PR; the
    program's page says how it went."""
    import subprocess

    from axor_wrap.agents import base_branch, program_finish, programs_here
    from axor_wrap.agents import program_run as pr

    entry = next((e for e in programs_here.entries() if e["program"] == program), None)
    if entry is None:
        raise SystemExit(f"refused: program {program} does not run on this computer")
    p = pr.gateway_for(keys, program).program

    def git(*args: str) -> str:
        got = subprocess.run(["git", "-C", entry["checkout"], *args], capture_output=True, text=True,
                             timeout=60, check=False)
        if got.returncode:
            raise SystemExit(f"refused: {got.stderr.strip()[:300]}")
        return got.stdout.strip()

    head = git("rev-parse", f"refs/heads/{p.integration_branch}")
    try:
        base = base_branch.look(entry["checkout"], entry.get("base") or "")
    except ValueError as exc:
        raise SystemExit(f"refused: {exc}") from None
    guarded, _ = program_finish.guarded(Path(entry["checkout"]), base.ref, head, p.integration_branch)
    stat = git("diff", "--stat", f"{base.ref}...{head}").splitlines()
    if not _confirm([f"program {program} to {base.name}: {p.feature}",
                     f"  {p.repo}: {p.integration_branch} at {head}",
                     f"  every check runs again, then this computer pushes {p.integration_branch} "
                     "to origin and opens a pull request; merging it stays yours",
                     *(f"  it changes what CI runs, or what guards the agents: {path}" for path in guarded),
                     *(f"  {line.strip()}" for line in (stat if len(stat) <= 40 else
                                                        [*stat[:39], "...", stat[-1]])),
                     _mark({"program": program, "seq": p.seq, "head": head,
                            "check": entry["check"]})], yes):
        return False
    programs_here.finish({**entry, "base": base.ref, "allow": guarded}, head)
    print(f"checking program {program} at {head[:12]}; its page says how it went")
    return True


def _program_seq(call: Any, program: str) -> int:  # noqa: ANN401
    """The program version the plane holds (0: none)."""
    from axor_wrap.worker import WorkerError

    try:
        got = call("GET", f"/v1/programs/{program}", None).get("program") or {}
    except WorkerError:
        return 0
    return int(got.get("seq") or 0)


GO_LINES = 60                    # of an issue's text, on a phone; the fingerprint is of all of it


def _kept_seq(program: str) -> int:
    from axor_wrap.agents import program_run as pr

    try:
        return int(pr.kept_program(program)["doc"]["body"]["seq"])
    except (OSError, ValueError, KeyError):
        return 0


class Unanswered(Exception):  # noqa: N818 - not an error: the person has not said yet
    """Asked nothing yet: the request stays open."""


class Shown(Unanswered):
    def __init__(self, lines: list[str]) -> None:
        super().__init__("shown")
        self.lines = lines


def _mark(signed: Any) -> str:  # noqa: ANN401
    """The whole of what is signed, in one line: two that read alike and are
    not the same document never have the same yes."""
    text = json.dumps(signed, sort_keys=True, default=str)
    return f"fingerprint of the whole document: {hashlib.sha256(text.encode()).hexdigest()[:16]}"


def digest(lines: list[str]) -> str:
    """What a phone says yes to: exactly these words."""
    return hashlib.sha256(json.dumps(lines).encode()).hexdigest()


def sign_request(call: Any, keys: dict, swarm: str, rid: str,  # noqa: ANN401
                 yes: bool | Ask, *, closes: bool = True) -> bool:
    """Sign a request the console composed, shown in this machine's own words
    against what it fetched itself; closed done or declined (unless asking
    raised Unanswered, or not ``closes``)."""

    found = [r for r in _requests(call, swarm) if r["id"] == rid]
    if not found:
        raise SystemExit(f"no request {rid} waits in swarm {swarm}")
    r = found[0]
    ok = False
    try:
        ok = (_post_spec(call, keys, swarm, r.get("spec") or {}, yes)
              if r["kind"] == "spec" else
              _post_launch(call, keys, swarm, r, yes)
              if r["kind"] == "launch" else
              _post_factory(r, yes)
              if r["kind"] == "factory" else
              _post_finish(keys, swarm, yes)
              if r["kind"] == "finish" else
              _post_go(keys, r, yes)
              if r["kind"] == "go" else
              _post_route(call, keys, swarm, r.get("gates"), yes)
              if r["kind"] == "route" else
              _post_command(call, keys, swarm, str(r.get("action")),
                            r.get("selector"), r.get("params"), yes))
    except Unanswered:
        raise
    except BaseException:
        if closes:
            _close(call, swarm, rid, ok=False)
        raise
    if closes:
        _close(call, swarm, rid, ok=ok)
    return ok


def _close(call: Any, swarm: str, rid: str, *, ok: bool) -> None:  # noqa: ANN401
    from axor_wrap.worker import WorkerError

    try:
        call("POST", f"/v1/swarms/{swarm}/requests/{rid}/close",
             {"status": "done" if ok else "declined"})
    except WorkerError as exc:
        print(f"warning: the request was not closed: {exc}")


def show_request(call: Any, keys: dict, swarm: str, rid: str) -> list[str]:  # noqa: ANN401
    """What signing the request would say, signing nothing."""
    def ask(lines: list[str]) -> bool:
        raise Shown(lines)

    try:
        sign_request(call, keys, swarm, rid, ask, closes=False)
    except Shown as shown:
        return shown.lines
    raise SystemExit("nothing was asked")      # not reached: each kind asks or refuses


def _requests(call: Any, swarm: str) -> list[dict]:  # noqa: ANN401
    return call("GET", f"/v1/swarms/{swarm}", None).get("requests") or []


def _take_promotion(keys: dict, file: Path) -> int:
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    now = int(time.time())
    try:
        got = json.loads(file.read_text(encoding="utf-8"))
        root = ko.root_state([keys["genesis"]], keys["pinned"], now, fo.verify, {})
        holds = ko.chain_valid(root, got["chain"], got["doc"], now, None, fo.verify)
        two = _joins(got) if got["doc"]["body"]["kind"] == "intra_promotion" else set()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SystemExit(f"{file} holds no signed promotion: {exc}") from None
    if isinstance(holds, ko.Refusal):
        raise SystemExit(f"it does not hold: {holds.reason}")
    if len(two) != 2 or keys["operator"] not in two:
        raise SystemExit(f"it is not about {keys['operator']}")
    keep_promotion(got)
    print(f"{' and '.join(sorted(two))} take each other's word as their own")
    return 0


def run(args: Any) -> int:  # noqa: ANN401
    from axor_wrap.worker import WorkerError

    if args.keys_command == "init":
        data = init(args.org, args.operator)
        print(f"org {data['org']}, owner {data['operator']}: keys in {path()}")
        print(f"root fingerprint: {data['pinned']}")
        print("pin it on every machine: axor-wrap connect <url> --org-root <fingerprint>")
        return 0
    if args.keys_command == "request":
        print(json.dumps(request(args.org, args.operator), indent=2))
        print("send this to your org's admin; they answer with an invite", file=sys.stderr)
        return 0
    if args.keys_command == "accept":
        try:
            inv = json.loads(args.file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"{args.file}: {exc}") from None
        data = accept(inv, args.org_root)
        print(f"org {data['org']}, operator {data['operator']}: keys whole in {path()}")
        return 0
    keys = load()
    if args.keys_command == "invite":
        try:
            req = json.loads(args.file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"{args.file}: {exc}") from None
        print(json.dumps(invite(keys, req), indent=2))
        return 0
    if args.keys_command == "promote":
        print(json.dumps(promote(keys, args.one, args.other), indent=2))
        print("both of them take it: axor-wrap keys promoted <file>", file=sys.stderr)
        return 0
    if args.keys_command == "promoted":
        return _take_promotion(keys, args.file)
    if args.keys_command == "show":
        print(f"org {keys['org']}, operator {keys['operator']}, root {keys['pinned']}")
        return 0
    call = _plane()
    try:
        if args.keys_command == "requests":
            swarms = [args.swarm] if args.swarm else call("GET", "/v1/swarms", None)["swarms"]
            n = 0
            for swarm in swarms:
                for r in _requests(call, swarm):
                    n += 1
                    what = ("spec version" if r["kind"] == "spec" else
                            "start on this machine" if r["kind"] == "launch" else
                            "check the work, open its PR" if r["kind"] == "finish" else
                            (f"let {r.get('repo')} item {r['item']} begin" if r.get("item") else
                             f"let {r.get('repo')}#{r.get('issue')} go on") if r["kind"] == "go" else
                            f"{'take' if r.get('on') else 'stop taking'} the issues of {r.get('repo')}"
                            if r["kind"] == "factory" else
                            f"{r['action']} {json.dumps(r.get('selector'))}")
                    print(f"{swarm} {r['id']}: {what}  → axor-wrap keys sign {swarm} {r['id']}")
            if not n:
                print("nothing waits for a signature")
            return 0
        if args.keys_command == "sign":
            ok = sign_request(call, keys, args.swarm, args.id, args.yes)
            if not ok:
                print("declined")
            return 0 if ok else 1
        if args.keys_command in ("spec", "ceiling"):
            try:
                new = json.loads(args.file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SystemExit(f"{args.file}: {exc}") from None
            ok = (_post_spec(call, keys, args.swarm, new, args.yes)
                  if args.keys_command == "spec" else _post_ceiling(call, keys, new, args.yes))
        else:
            params = {k: _param(k, v) for k, v in _pairs(args.param, "--param").items()}
            ok = _post_command(call, keys, args.swarm, args.action,
                               _pairs(args.select, "--select"), params, args.yes)
        if not ok:
            print("not signed")
        return 0 if ok else 1
    except WorkerError as exc:
        print(f"error: {exc}")
        return 1
