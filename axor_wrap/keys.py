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

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from axor_wrap.windows import protect

YEAR = 365 * 86_400
DAY = 86_400
COMMAND_TTL = 30 * DAY


def path() -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    return home / ".axor" / "keys" / "operator.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit("no keys on this machine: run `axor-wrap keys init` first") from None
    return data


def _save(data: dict) -> Path:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    protect(tmp)
    os.replace(tmp, p)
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


# ── in words ─────────────────────────────────────────────────────────────────

def _effective(body: dict | None, seq: int) -> Any:  # noqa: ANN401
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    if body is None:
        return None
    spec = sw.parse_spec({k: v for k, v in body.items() if k in sw._SPEC_KEYS}, seq)
    if isinstance(spec, ko.Refusal):
        raise SystemExit(f"the spec does not hold: {spec.reason}")
    return sw.effective(spec)


def _agents(n: int) -> str:
    return f"{n} agent" + ("" if n == 1 else "s")


def describe_spec(old: dict | None, new: dict) -> list[str]:
    """What a new spec version changes against the one in force, one line
    per change. Raises SystemExit when the new one does not hold."""
    from axor_core.kernel import swarm as sw

    after = _effective(new, 1)
    before = _effective(old, 1) if old is not None else None
    if before is None:
        lines = ["a new swarm"]
        lines += [f"lane {name}: {_agents(sum(st.replicas.values()))} "
                  f"({', '.join(f'{v} {n}' for v, n in sorted(st.replicas.items()))})"
                  for name, st in sorted(after.lanes.items())]
        return lines
    lines = []
    for name in sorted(set(before.lanes) | set(after.lanes)):
        b, a = before.lanes.get(name), after.lanes.get(name)
        if b is None:
            lines.append(f"lane {name} added: {_agents(sum(a.replicas.values()))}")
        elif a is None:
            lines.append(f"lane {name} removed: {_agents(sum(b.replicas.values()))} stop")
        else:
            for v in sorted(set(b.replicas) | set(a.replicas)):
                was, now = b.replicas.get(v, 0), a.replicas.get(v, 0)
                if was != now:
                    label = name if v == "default" else f"{name}/{v}"
                    lines.append(f"{label}: {was} → {_agents(now)}")
            for key in ("open_prs", "open_prs_per_agent"):
                if getattr(b, key, None) != getattr(a, key, None):
                    lines.append(f"{name} {key}: {getattr(b, key)} → {getattr(a, key)}")
    for key in sorted(sw._SPEC_KEYS - {"swarm", "lanes"}):
        if old.get(key) != new.get(key):
            lines.append(f"{key}: {json.dumps(old.get(key))} → {json.dumps(new.get(key))}")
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


def _plane() -> Any:  # noqa: ANN401
    from axor_wrap import connection
    from axor_wrap.worker import http_client

    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        raise SystemExit("not connected: run `axor-wrap connect <url> --key <operate key>`")
    return http_client(url, key)


def _confirm(lines: list[str], yes: bool) -> bool:
    for line in lines:
        print(f"  {line}")
    if yes:
        return True
    return input("sign? [y/N] ").strip().lower() in ("y", "yes")


def run(args: Any) -> int:  # noqa: ANN401
    from axor_wrap.worker import WorkerError

    if args.keys_command == "init":
        data = init(args.org, args.operator)
        print(f"org {data['org']}, owner {data['operator']}: keys in {path()}")
        print(f"root fingerprint: {data['pinned']}")
        print("pin it on every machine: axor-wrap connect <url> --org-root <fingerprint>")
        return 0
    keys = load()
    if args.keys_command == "show":
        print(f"org {keys['org']}, operator {keys['operator']}, root {keys['pinned']}")
        return 0
    call = _plane()
    base = f"/v1/swarms/{args.swarm}"
    try:
        try:
            held = call("GET", f"{base}/documents", None)
        except WorkerError as exc:
            if exc.status != 404:
                raise
            held = {}
        spec_env = held.get("spec")
        old = spec_env["doc"]["body"] if spec_env else None
        if args.keys_command == "spec":
            try:
                new = json.loads(args.file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SystemExit(f"{args.file}: {exc}") from None
            new = {**{k: v for k, v in new.items() if k in _spec_keys()}, "swarm": args.swarm}
            if not _confirm([f"swarm {args.swarm}:", *describe_spec(old, new)], args.yes):
                print("not signed")
                return 1
            # never behind what this machine signed: a plane that lost the
            # swarm, or two signatures in one second, would leave it waiting
            last = keys.setdefault("last", {"issued_at": 0, "seq": {}})
            seq = max(old["seq"] if old else 0, last["seq"].get(args.swarm, 0)) + 1
            now = max(int(time.time()), last["issued_at"] + 1)
            call("POST", f"{base}/spec", sign_spec(keys, args.swarm, new, seq, now=now))
            last["issued_at"], last["seq"][args.swarm] = now, seq
            _save(keys)
            print(f"signed and posted: spec {args.swarm} version {seq}")
            return 0
        if old is None:
            raise SystemExit(f"swarm {args.swarm} has no spec in force: nothing to command")
        selector = _pairs(args.select, "--select")
        params: dict = {k: _number(v) for k, v in _pairs(args.param, "--param").items()}
        slots = call("GET", base, None).get("slots") or []
        line = describe_command(args.action, selector, params or None, slots)
        if not _confirm([f"swarm {args.swarm}, spec version {old['seq']}:", line], args.yes):
            print("not signed")
            return 1
        call("POST", f"{base}/commands",
             sign_command(keys, args.swarm, old["seq"], args.action, selector, params or None))
        print(f"signed and posted: {args.action}")
        return 0
    except WorkerError as exc:
        print(f"error: {exc}")
        return 1


def _spec_keys() -> frozenset[str]:
    from axor_core.kernel import swarm as sw

    return sw._SPEC_KEYS
