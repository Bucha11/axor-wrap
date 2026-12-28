"""A colleague's computer that does pieces for a lead here (agents/lead_run),
and this one for theirs.

Two people, one command each::

    the colleague, in their clone:   axor-wrap neighbour join --as bob
    whose lead gives the pieces:     axor-wrap neighbour add <their code>

``join`` makes what is missing (their keys, their swarm's), looks whether this
computer can do the work, and prints a code. ``add`` says in words what it
means, signs, and prints a code back. ``join`` takes that, signs a swarm of
their own with their own limits, and keeps it running (:class:`Serving`).

**Trust.** Who adds a colleague trusts them, so an org admin's ``add`` signs
that the two are one federation (``intra_promotion``, axor_core.federation.
org_peer): each takes the other's word on what is clean and what came from
outside. Nothing else is given up by it. What an agent read on the web stays
marked on both sides, the work passes the asker's gate, and either ends it
alone (``remove``). The versions of the two never decide trust.

**The codes** carry public keys and certificates, no secret. Who can change
one on its way could put a key of theirs in it: each has a number that both
people see, to compare by another way than the code came.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from axor_wrap import keys as kk
from axor_wrap import relay
from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
LANE, FROM, POOL, HOST = "pieces", "leads", "laptop", "local"
PORT = 8470
MOST = 1 << 16                # of a code, opened
PASS_S, AGAIN_S, DAEMON_S, SWEEP_S, OFFER_S = 15.0, 60.0, 40.0, 3600.0, 7 * 86_400.0
ASKS = "@neighbour"           # what the console calls a request about one, where it names a swarm
PROVIDERS = {"claude-code": "anthropic", "codex": "openai"}
_HEX = r"[0-9a-f]{64}"
AGENTS = 64                   # agents at once that one computer gives, as many as a swarm of its own may have
_OFFER = {"operator": r"[a-z0-9][a-z0-9._-]{0,63}", "swarm": r"[a-z0-9][a-z0-9-]{0,62}", "public_key": _HEX,
          "url": rf"https?://[A-Za-z0-9._:/\[\]-]{{1,200}}|{relay.ADDRESS}", "repo": r"[a-z0-9_-][a-z0-9._-]{0,99}/(?!\.\.?$)[a-z0-9._-]{1,100}",
          "root": rf"(?:sha256:{_HEX})?"}
_ASKER = {"operator": _OFFER["operator"], "swarm": _OFFER["swarm"], "public_key": _HEX}


# ── what is kept, beside the keys ──

def _path() -> Path:
    return kk.path().with_name("neighbours.json")


def _kept() -> dict[str, Any]:
    """``theirs``: whom leads here may give a piece, by name. ``mine``: the
    swarms here that do pieces for others. ``offers``: what waits for an answer, by number."""
    try:
        got = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        got = {}
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{_path()} cannot be read: {exc}") from None
    return {"theirs": {}, "mine": {}, "offers": {}, **got}


def near(repo: str) -> dict[str, dict[str, Any]]:
    """Who may be given a piece of ``repo`` (owner/name), by name."""
    try:
        return {k: v for k, v in _kept()["theirs"].items() if v["repo"] == repo.lower()}
    except SystemExit as exc:                # the work goes on without them
        log.warning("no neighbour is asked: %s", exc)
        return {}


def told(repo: str) -> list[dict[str, Any]]:
    """The same, as the console is told it. ``box``: where the plane sees
    whether that computer is connected ("": it is asked directly)."""
    return [{"name": k, "operator": v["operator"], "agents": v["agents"], "runs": v.get("runs", []),
             "box": v["url"][len(relay.SCHEME):].partition(".")[0] if relay.is_one(v["url"]) else ""} for k, v in near(repo).items()]


def told_for(repo: str) -> list[str]:
    """Whose leads this computer does pieces of ``repo`` for."""
    try:
        return sorted({a["operator"] for e in _kept()["mine"].values() if e["repo"] == repo.lower() for a in e["askers"]})
    except SystemExit:
        return []


# ── the codes ──

def pack(said: Mapping[str, Any]) -> str:
    raw = json.dumps(said, sort_keys=True, separators=(",", ":")).encode()
    return "axor." + base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode().rstrip("=")


def unpack(code: str, kind: str) -> dict[str, Any]:
    text = "".join(code.split())
    try:
        if not text.startswith("axor."):
            raise ValueError
        raw = base64.urlsafe_b64decode(text[5:] + "=" * (-len(text[5:]) % 4))
        got = json.loads(zlib.decompressobj().decompress(raw, MOST))
    except (ValueError, zlib.error, RecursionError):
        raise SystemExit("this is no code of axor-wrap neighbour, or a part of it is missing") from None
    if not isinstance(got, dict) or got.get("kind") != kind or got.get("v") != 1:
        raise SystemExit({"neighbour_offer": "this is not the code that `axor-wrap neighbour join` prints first",
                          "neighbour_answer": "this is not the code that `axor-wrap neighbour add` prints"}[kind]
                         + ", or the other axor-wrap is newer: update this one")
    return got


def number(said: Mapping[str, Any]) -> str:
    """Of a code's contents, for two people to compare: 96 bits of its digest."""
    got = hashlib.sha256(json.dumps(said, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]
    return " ".join(got[i:i + 4] for i in range(0, 24, 4))


def _shaped(said: Any, shape: Mapping[str, str]) -> bool:  # noqa: ANN401
    return isinstance(said, dict) and all(isinstance(said.get(k), str) and re.fullmatch(p, said[k]) for k, p in shape.items())


def _slug(text: str, n: int) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-") or "axor"


def _here() -> str:
    """A few letters of this computer: one person's two have a swarm each."""
    from axor_wrap.machine import machine_id

    return hashlib.sha256(machine_id().encode()).hexdigest()[:6]


# ── the colleague ──

def _address() -> str:
    """Where others on the network find this computer ("": not known)."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))              # sends nothing: only says which way it would go
        got = s.getsockname()[0]
        return "" if ipaddress.ip_address(got).is_loopback else got
    return ""


def _can_listen(host: str, port: int) -> str:
    try:
        with socket.create_server((host, port)):
            return ""
    except (OSError, OverflowError) as exc:
        return str(exc)


def _where(at: str, listen: str, sk: str) -> tuple[str, str]:
    """The address others ask, and the ``host:port`` it is taken at here ("":
    through the console, so nothing here listens to the network)."""
    if not at and not listen:
        return relay.address(sk), ""
    url = at if "://" in at else f"http://{at or _address()}"
    parts = urlsplit(url)
    if not parts.hostname:
        raise SystemExit("this computer's address on the network is not known: say it with --at HOST:PORT")
    if "://" not in at and parts.port is None:
        port = _split(listen)[1] if listen else next((p for p in range(PORT, PORT + 20) if not _can_listen(parts.hostname, p)), PORT)
        url, parts = f"{url}:{port}", urlsplit(f"{url}:{port}")
    return url.rstrip("/"), listen or f"{parts.hostname}:{parts.port or (443 if parts.scheme == 'https' else 80)}"


def _runtime(said: str) -> str:
    got = said or next((r for r, cli in (("claude-code", "claude"), ("codex", "codex")) if shutil.which(cli)), "")
    if not got:
        raise SystemExit("no agent CLI is here: install Claude Code or Codex and sign in to it first")
    return got


def _can(checkout: Path, *, name: str = "", agents: int = 2, runtime: str = "", model: str = "",
         others: Sequence[str] = ()) -> dict[str, Any]:
    """What this computer could offer, looked at and nothing made: it can run
    agents, and its git may write to the repository."""
    from axor_wrap.agents import exchange, programs_here
    from axor_wrap.agents.repo import repo_identity

    top = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode:
        raise SystemExit(f"{checkout} is not a git checkout: run this in your clone of the repository")
    checkout, runtime = Path(top.stdout.strip()), _runtime(runtime)
    others = [r for r in PROVIDERS if r in others and r != runtime]
    ident, repo = repo_identity(str(checkout))
    if not ident.startswith("r-") or not re.fullmatch(_OFFER["repo"], repo):
        raise SystemExit(f"{checkout} has no remote named origin that names a repository")
    if why := programs_here.cannot_run_here([runtime, *others]):
        raise SystemExit(why)
    if why := exchange.cannot_send(checkout):
        raise SystemExit(f"this computer may not write to {repo}, and the work goes back through it: {why}")
    try:
        keys = kk.load(pending=True)
    except SystemExit:
        if not re.fullmatch(_OFFER["operator"], name):
            raise SystemExit("say who you are, a plain lowercase name: axor-wrap neighbour join --as bob") from None
        keys = {}
    if name and name != keys.get("operator", name):
        raise SystemExit(f"the keys on this computer are {keys['operator']}'s, not {name}'s")
    return {"checkout": str(checkout), "repo": repo, "agents": agents, "runtime": runtime, "model": model, "others": others,
            "operator": keys.get("operator") or name, "keys": keys}


def offer(checkout: Path, *, name: str = "", at: str = "", listen: str = "", agents: int = 2, runtime: str = "",
          model: str = "", others: Sequence[str] = (), asked: str = "") -> dict[str, Any]:
    """What this computer offers (:func:`_can`), with its keys, made where none
    are. Kept until the answer comes. ``asked``: the request in the console."""
    from axor_core.federation import org as fo

    from axor_wrap.agents.swarm_run import federation_key

    can, kept = _can(checkout, name=name, agents=agents, runtime=runtime, model=model, others=others), _kept()
    if not (keys := can.pop("keys")):
        kk.request("", name)
        keys = kk.load(pending=True)
    repo = can["repo"]
    swarm = f"{_slug(keys['operator'], 20)}-{_slug(repo.split('/')[1], 30)}-{_here()}"
    url, listen = _where(at, listen, federation_key(swarm))
    if listen and (kept["mine"].get(swarm) or {}).get("listen") != listen and (why := _can_listen(*_split(listen))):
        raise SystemExit(f"nothing can listen at {listen} here: {why}\nsay with --at where others reach this computer, "
                         "and with --listen HOST:PORT where that arrives")
    pub = {k: fo.public_of(keys["sk"][k]) for k in ("operator", "org_fresh")} if keys.get("pending") else {}
    said = {"v": 1, "kind": "neighbour_offer", "operator": keys["operator"], "swarm": swarm, "repo": repo, "url": url,
            "public_key": fo.public_of(federation_key(swarm)), "agents": agents, "root": keys.get("pinned", ""),
            "runs": [can["runtime"], *can["others"]], "request": {f"{k}_pub": v for k, v in pub.items()} or None}
    now = time.time()
    kept["offers"] = {**{k: v for k, v in kept["offers"].items() if v["at"] > now - OFFER_S and (v["asked"] != asked or not asked)},
                      number(said): {**can, "said": said, "listen": listen, "asked": asked, "at": now}}
    write_private(_path(), kept)
    return said


def _split(listen: str) -> tuple[str, int]:
    host, _, port = listen.rpartition(":")
    if not port.isdigit() or not host:
        raise SystemExit(f"{listen!r} is not HOST:PORT")
    return host.strip("[]"), int(port)


def _promoted(statement: Any, root: Any, pair: set[str], now: float) -> bool:  # noqa: ANN401
    """Whether an org admin signed that these two are one federation."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    try:
        got = ko.chain_valid(root, statement["chain"], statement["doc"], int(now), None, fo.verify)
        body = statement["doc"]["body"]
        return isinstance(got, ko.Authority) and body["kind"] == "intra_promotion" and set(body["operators"]) == pair
    except (TypeError, KeyError, ValueError, AttributeError):
        return False


def _proved(said: Mapping[str, Any], keys: Mapping[str, Any], swarm: str, promotion: Mapping[str, Any]) -> bool:
    """Whether who asks showed whose swarm theirs is, and that is who an admin
    of the organization here joined to us: no yes would say more."""
    from axor_core.federation import org_peer

    from axor_wrap.agents.signed import OrgTrust

    trust = OrgTrust(keys["pinned"])
    trust.ingest({"root": [keys["genesis"]]})
    org = trust.org({"namespace": kk.namespace(keys, swarm)})
    try:
        return org is not None and org_peer.standing(
            dataclasses.replace(org, promotions=((promotion["doc"], promotion["chain"]),)), said["chain"],
            said["asker"]["public_key"], int(time.time())) == org_peer.INTRA
    except (TypeError, KeyError, ValueError, AttributeError):
        return False


class Again(SystemExit):
    """What was said yes to does not cover this answer: its owner is asked once more."""


def join(code: str, call: Callable, *, ask: Callable[[list[str]], bool] | None) -> dict[str, Any] | None:
    """The answer to what this computer offered: its keys are whole, its swarm
    is signed. None: not wanted. Nothing is changed before the yes. ``ask``
    None: its owner said yes in the console to who asked; :class:`Again` where
    this answer needs more than that."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    kept, said = _kept(), unpack(code, "neighbour_answer")
    if not kept["offers"]:
        raise SystemExit("this computer offered nothing: run `axor-wrap neighbour join` in your clone first")
    if (mine := kept["offers"].get(str(said.get("offer")))) is None:
        raise SystemExit("this answers another code than any this computer gave")
    offered, asker, now = mine["said"], said.get("asker"), time.time()
    if not _shaped(asker, _ASKER):
        raise SystemExit("the code does not say plainly whose lead asks")
    keys, invited, promoted = kk.load(pending=True), said.get("invite"), said.get("promotion")
    if keys.get("pending") and not isinstance(invited, dict):
        raise SystemExit("the code brings no invite, and the keys here wait for one")
    genesis, trusted = (invited.get("genesis") if keys.get("pending") else keys["genesis"]), False
    try:
        pinned = ko.fingerprint(genesis)
        root = ko.root_state([genesis], pinned, int(now), fo.verify, {})
    except (TypeError, KeyError, ValueError, AttributeError):
        raise SystemExit("the code's invite names no organization that holds") from None
    if promoted is not None:
        trusted = _promoted(promoted, root, {f"operator/{offered['operator']}", f"operator/{asker['operator']}"}, now)
        if not trusted:
            raise SystemExit("the code says you two trust each other, and no admin of your organization signed that")
    swarm, runtime = offered["swarm"], mine["runtime"]
    if ask is None:
        if keys.get("pending"):
            raise Again("your keys would join their organization")
        if not trusted or not _proved(said, keys, swarm, promoted):
            raise Again("no admin of one organization joined you two, so what they send is read as text from outside")
    elif not ask([
            f"{asker['operator']}'s leads may give this computer pieces of work in {offered['repo']}",
            *_work(mine),
            f"what they made goes back through the repository's origin; it is asked for {relay.said(offered['url'])}",
            *([f"your keys join the organization {invited.get('org')}"] if keys.get("pending") else []),
            _trust(asker["operator"], trusted),
            f"the number {asker['operator']} sees beside this code: {number(said)}"]):
        return None
    if keys.get("pending"):
        keys = kk.accept(invited, pinned)
    if trusted:
        kk.keep_promotion(promoted)
    askers = {**{a["swarm"]: a for a in (kept["mine"].get(swarm) or {}).get("askers", [])}, asker["swarm"]: dict(asker)}
    _sign(call, keys, swarm, offered["agents"], runtime, mine["model"], askers.values())
    del kept["offers"][number(offered)]
    kept["mine"][swarm] = {
        "checkout": mine["checkout"], "repo": offered["repo"], "url": offered["url"], "listen": mine["listen"], "agents": offered["agents"],
        "runtime": runtime, "model": mine["model"], "others": mine["others"], "askers": list(askers.values()), "at": now}
    write_private(_path(), kept)
    return {"swarm": swarm, **kept["mine"][swarm]}


def _work(can: Mapping[str, Any]) -> list[str]:
    """What an offer costs its owner, in words."""
    agents, runs = can["agents"], " ".join(x for x in (can["runtime"], can["model"]) if x)
    return [f"up to {agents} agent{'s' if agents > 1 else ''} at once {'do' if agents > 1 else 'does'} them, in worktrees of "
            f"{can['checkout']}: {' and '.join([runs, *can['others']])}, signed in as you, on your limits",
            *(["a large piece gets a lead here that starts others, all within that number"] if agents > 1 else [])]


def _trust(who: str, trusted: bool) -> str:
    return f"you and {who} trust each other's word: what either says is their own is read so; what an agent read outside stays marked" \
        if trusted else (f"no admin of one organization joined you and {who}: what they send is read here as text from outside, "
                         "and a task that came from outside does not go between you. In one organization its admin ends that: "
                         "axor-wrap keys promote")


def _sign(call: Callable, keys: dict, swarm: str, agents: int, runtime: str, model: str, askers: Any) -> None:  # noqa: ANN401
    spec = {"template": {"id": "worker", "version": "1"}, "pools": [POOL],
            "variants": {"default": {"runtime": runtime, "provider": PROVIDERS[runtime], **({"model": model} if model else {})}},
            "lanes": {LANE: {"replicas": {"default": agents}}},
            "peers": {a["swarm"]: {"level": "L1", "public_key": a["public_key"], "receive_lanes": [LANE]} for a in askers}}
    with kk.SIGNING:
        kk._post_spec(call, keys, swarm, spec, lambda _lines: True)


# ── whose lead gives the pieces ──

def add(code: str, *, name: str = "", ask: Callable[[list[str]], bool]) -> tuple[str, dict[str, Any]] | None:
    """A colleague's computer becomes a neighbour of this one. The name and the
    code to send back; None: not wanted."""
    from axor_core.federation import org as fo

    from axor_wrap.agents.swarm_run import federation_key

    said, keys = unpack(code, "neighbour_offer"), kk.load()
    who, request, agents = said.get("operator"), said.get("request"), said.get("agents")
    if not _shaped(said, _OFFER) or not isinstance(agents, int) or isinstance(agents, bool) or not 1 <= agents <= AGENTS \
            or not isinstance(runs := said.get("runs"), list) or not runs or not all(r in PROVIDERS for r in runs) \
            or bool(said["root"]) == isinstance(request, dict):
        raise SystemExit("the code does not say plainly what is offered")
    name, kept = name or _slug(who, 30), _kept()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,29}", name):
        raise SystemExit("name it with small letters, digits and dashes: --name berlin")
    if who == keys["operator"]:
        raise SystemExit(f"{who} is your own name here: on the other computer, run join with another (--as {who}-desktop)")
    if (was := kept["theirs"].get(name)) and (was["operator"], was["repo"]) != (who, said["repo"]):
        raise SystemExit(f"{name} is {was['operator']}'s computer for {was['repo']} already: give this one another --name")
    admin, same = "admin" in keys.get("sk", {}), not said["root"] or said["root"] == keys["pinned"]
    if request and not admin:
        raise SystemExit(f"{who} has no keys in {keys['org']} yet, and only its admin invites: ask them to run `axor-wrap keys invite`")
    trusted = same and (admin or kk.promotion_with(keys, who) is not None)
    if not ask([
            f"leads on this computer may give pieces of {said['repo']} to {who}'s computer, by the name {name}",
            f"up to {agents} agents there do them ({' and '.join(runs)}), on {who}'s account and limits"
            + (", a large piece under a lead of its own" if agents > 1 else "") + f"; it is asked {relay.said(said['url'])}",
            "a lead's branch goes there through the repository's origin, before any pull request; the work passes the checks here",
            *([f"{who} becomes a member of your organization {keys['org']} for a year: they sign for their own swarms and computers"]
              if request else []),
            _trust(who, trusted),
            *(["what is asked goes over the network unencrypted, though signed: use it inside your own network or a VPN"]
              if said["url"].startswith("http:") else []),
            f"the number {who} sees beside this code: {number(said)}"]):
        return None
    promotion = None
    if trusted:
        promotion = kk.promotion_with(keys, who) or kk.promote(keys, keys["operator"], who)
        kk.keep_promotion(promotion)
    ours = f"{_slug(keys['operator'], 30)}-leads-{_here()}"
    answer = {"v": 1, "kind": "neighbour_answer", "offer": number(said), "promotion": promotion,
              "invite": kk.invite(keys, {**request, "kind": "operator_request", "org": keys["org"], "operator": who}) if request else None,
              "asker": {"operator": keys["operator"], "swarm": ours, "public_key": fo.public_of(federation_key(ours))}}
    kept["theirs"][name] = {**{k: said[k] for k in ("operator", "swarm", "public_key", "url", "repo", "agents", "runs")},
                            "ours": ours, "at": time.time()}
    write_private(_path(), kept)
    # that the swarm is ours: who joins needs no second yes for what this proves
    answer["chain"] = gateway_to(name, said["repo"])[1].get("chain")
    return name, answer


def gateway_to(name: str, repo: str) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """What asks the neighbour ``name``: the gateway, its card and the record.
    Made here, by the keys here: the plane is not needed to ask a colleague."""
    from axor_wrap.agents import swarm_gateway as sg
    from axor_wrap.agents.signed import OrgTrust

    to = near(repo).get(name)
    if to is None:
        raise ValueError(f"{name} is no neighbour of this computer any more")
    keys, ours = kk.load(), to["ours"]
    signed = kk.sign_spec(keys, ours, {
        "template": {"id": "leads", "version": "1"}, "pools": [POOL], "lanes": {FROM: {"replicas": 1}},
        "peers": {to["swarm"]: {"level": "L1", "public_key": to["public_key"], "send_lanes": [FROM]}}}, 1)
    body, trust = signed["doc"]["body"], OrgTrust(keys["pinned"])
    trust.ingest({"root": [keys["genesis"]]})
    return sg.make_gateway(ours, body, trust.org(body)), sg.card_of(ours, {"spec": signed}), to


def answers(name: str, to: Mapping[str, Any]) -> str:
    """How it is with a neighbour now, in words."""
    from axor_core.federation.peer_http import PeerRefused

    try:
        gateway, _, _ = gateway_to(name, to["repo"])
        card = relay.transport(gateway, to["swarm"], to["url"], timeout=5.0).card()
        grant = gateway.open(to["swarm"], card, now=time.time(), chain=card.get("chain") if isinstance(card, dict) else None)
    except (PeerRefused, ValueError) as exc:
        return f"does not answer: {str(exc)[:200]}"
    if gateway.entry_lanes(to["swarm"]) == ():
        return f"answers, and is not known by its key: {', '.join(grant.evidence)[:200]}"
    return "answers, trusted" if gateway.standing(to["swarm"]) == "intra" else "answers; what it says is read as text from outside"


# ── asked for in the console: it carries the codes, and each of the two says yes on their own computer ──

def _clone_of(repo: str, rid: str) -> Path:
    from axor_wrap.agents.repo import repo_identity
    from axor_wrap.daemon import known_repos

    for p in (Path.cwd(), *known_repos()):
        if repo_identity(str(p))[1].lower() == repo.lower():
            return p
    raise SystemExit(f"no clone of {repo} is known on this computer: clone it, and run in it `axor-wrap neighbour sign {rid}`")


def _asked(call: Callable, rid: str) -> dict[str, Any]:
    from axor_wrap.machine import machine_id

    got, here = call("GET", f"/v1/neighbours/{rid}", None), machine_id()
    mine = got["state"] in ("asked", "answered", "again", "ending")
    if got["state"] == "joined":
        raise SystemExit("this is done: that computer does pieces already")
    if (got["machine_id"] == here) is not mine:
        raise SystemExit(f"this waits for {got['host'] if mine else 'the computer whose leads give the pieces'}, not for this one")
    return got


def sign(call: Callable, rid: str, ask: Callable[[list[str]], bool], how: Mapping[str, Any] | None = None) -> str | None:
    """A request about a neighbour that the console carries: shown in this
    computer's words, and done with a yes. What to tell its owner then; None:
    they said no. ``how``: agents, runtimes and model its owner gives."""
    r, how = _asked(call, rid), how or {}
    who, at = str(r["who"]), f"/v1/neighbours/{rid}"
    if r["state"] == "ending":
        name = str(r["name"])
        if not ask([f"it ends between this computer and {name}: no pieces of work go either way any more",
                    "what runs there or here for the other is given up"]):
            call("POST", f"{at}/close", {})
            return None
        out = remove(name, lambda: call)
        call("POST", f"{at}/close", {})
        return "; ".join(out)
    if r["state"] == "offered":
        got = add(str(r["offer"]), ask=ask)
        if got is None:
            call("POST", f"{at}/close", {})
            return None
        call("POST", f"{at}/answer", {"code": pack(got[1]), "name": got[0]})
        return f"the number of your answer: {number(got[1])}. Should {who} be asked once more, they see the same one"
    if r["state"] != "asked":
        got = join(str(r["answer"]), call, ask=ask)
        call("POST", f"{at}/{'joined' if got else 'close'}", {})
        return "this computer does pieces for them now" if got else None
    runs = [x for x in how.get("runtimes") or [] if x in PROVIDERS]
    agents = how.get("agents")
    want = {"name": _name(str(r["name"])), "agents": agents if isinstance(agents, int) and 1 <= agents <= AGENTS else 2,
            "runtime": runs[0] if runs else "", "others": runs[1:], "model": str(how.get("model") or "")[:100]}
    checkout = _clone_of(str(r["repo"]), rid)
    can = _can(checkout, **want)
    if not ask([f"{who} (so the console says) asks this computer to do pieces of work in {can['repo']}", *_work(can),
                "what they made goes back through the repository's origin; it is asked for through the console, sealed so that "
                "it cannot be read there",
                *([] if can["keys"] else [f"keys are made on this computer, in the name {can['operator']}"]),
                "nothing runs before they say yes on their computer too"
                + ("" if can["keys"] else ", and you are asked once more then: your keys join their organization")]):
        call("POST", f"{at}/close", {})
        return None
    said = offer(checkout, **want, asked=rid)
    call("POST", f"{at}/offer", {"code": pack(said)})
    return f"the number of your offer: {number(said)}. {who} sees the same one on their computer, or it is not yours"


def _name(hint: str) -> str:
    """Whose keys are here, or the name the console has for who is asked."""
    try:
        return str(kk.load(pending=True)["operator"])
    except SystemExit:
        return hint


class Shown(Exception):
    pass


def shown(call: Callable, rid: str, how: Mapping[str, Any] | None = None) -> list[str]:
    """What :func:`sign` would ask, nothing done."""
    def ask(lines: list[str]) -> bool:
        raise Shown(lines)

    try:
        sign(call, rid, ask, how)
    except Shown as got:
        return got.args[0]
    raise SystemExit("nothing was asked")


def settle(call: Callable) -> None:
    """The answers that came to what this computer offered in the console: done
    where the yes given covers them, else their owner is asked once more."""
    from axor_wrap.worker import WorkerError

    for key, mine in _kept()["offers"].items():
        if not (rid := mine["asked"]):
            continue
        at = f"/v1/neighbours/{rid}"
        try:
            r = call("GET", at, None)
        except WorkerError as exc:
            if exc.status == 404:                # taken back
                kept = _kept()
                kept["offers"].pop(key, None)
                write_private(_path(), kept)
            continue
        if r["state"] != "answered":
            continue
        try:
            join(str(r["answer"]), call, ask=None)
            call("POST", f"{at}/joined", {})
            log.info("this computer does pieces of %s for %s now", mine["repo"], r["who"])
        except SystemExit as exc:
            call("POST", f"{at}/again", {"why": str(exc)[:300]})


# ── the end of it, by either ──

def remove(name: str, call: Callable[[], Callable]) -> list[str]:
    """``name``: a neighbour's, or the person whose pieces are done here."""
    kept, out, keys = _kept(), [], kk.load()
    gone = kept["theirs"].pop(name, None)
    if gone:
        out.append(f"no lead here gives {name} a piece any more")
    who, ended = gone["operator"] if gone else name, []
    for swarm, e in [] if gone else list(kept["mine"].items()):
        left = [a for a in e["askers"] if a["operator"] != name]
        if len(left) == len(e["askers"]):
            continue
        ended.append((swarm, e, left))
        out.append(f"this computer does no pieces of {e['repo']} for {name} any more")
        if left:
            kept["mine"][swarm] = {**e, "askers": left, "at": time.time()}
        else:
            del kept["mine"][swarm]
    if not out:
        raise SystemExit(f"{name} is no neighbour here: axor-wrap neighbour list")
    # first what holds without anyone's word: it runs no more, and is not trusted
    write_private(_path(), kept)
    if not any(v["operator"] == who for v in kept["theirs"].values()) \
            and not any(a["operator"] == who for e in kept["mine"].values() for a in e["askers"]):
        kk.drop_promotion(keys, who)
    for swarm, e, left in ended:
        if left:
            _sign(call(), keys, swarm, e["agents"], e["runtime"], e["model"], left)
        else:
            kk._post_command(call(), keys, swarm, "stop", {}, {}, lambda _lines: True)
    return out


# ── the colleague's computer at work ──

def serve(swarm: str) -> int:
    """The swarm's signer, its gateway and its host, in one process: what is
    asked here, done here. Until its keeper (:class:`Serving`) ends it."""
    from axor_wrap.agents import lead_files, swarm_run
    from axor_wrap.agents import swarm_gateway as sg
    from axor_wrap.agents.signed import OrgTrust
    from axor_wrap.agents.swarm_signer import HostInfo

    swarm_run.with_keeper()
    e = _kept()["mine"].get(swarm)
    if e is None:
        raise SystemExit(f"{swarm} does no pieces here")
    if (only := swarm_run.only_one(f"neighbour-{swarm}")) is None:
        raise SystemExit(f"{swarm} runs on this computer already")
    call, keys, through = kk._plane(), kk.load(), relay.is_one(e["url"])
    host, port = ("127.0.0.1", 0) if through else _split(e["listen"])
    docs, trust = call("GET", f"/v1/swarms/{swarm}/documents", None), OrgTrust(keys["pinned"])
    trust.ingest({"root": [keys["genesis"]]})
    body, limits = trust.spec(swarm, docs, owner=keys["operator"]), sg.InForce(trust, swarm, call)
    service = sg.GatewayService(
        sg.make_gateway(swarm, body, trust.org(body)), sg.inbox_for(swarm), host=host, port=port,
        card=lambda: sg.card_of(swarm, docs, endpoint=e["url"]),
        held=lambda item: sg.held_back(limits(), item), org=lambda: trust.org(body))
    signer = swarm_run.make_signer(keys, swarm, {HOST: HostInfo(POOL)}, repo=e["repo"], main_sha=lambda: "")
    here = {e["runtime"]: e["model"], **dict.fromkeys(e.get("others", []), "")}       # the usual first
    works = swarm_run.SwarmHost(trust, swarm, HOST, POOL, e["agents"], call,
                                swarm_run.variant_agent(tuple(here), Path(e["checkout"])),
                                cursor_path=swarm_run.state_dir(swarm) / f"host-{HOST}.json", inbox=sg.inbox_for(swarm),
                                workdir=Path(e["checkout"]), owner=keys["operator"],
                                here=here, led=lambda peer, task, free: lead_files.part(keys, here, e["checkout"], peer, task, free))
    if works.cleared:
        signer.ended(HOST)
    signer.meter = works.meter
    parts = [lambda: swarm_run.run_signer(signer, call), lambda: sg.run_gateway(service)]
    if through:
        parts.append(relay.Box(swarm_run.federation_key(swarm), service.server.url, call).run)
    for part in parts:
        threading.Thread(target=part, daemon=True).start()
    log.info("%s does pieces of %s, asked %s", swarm, e["repo"], relay.said(e["url"]))
    try:
        swarm_run.run_host(works)
    finally:
        only.close()
    return 0


class Serving:
    """Keeps this computer's swarms for others running, one process each: by
    the daemon, or by who joined where none runs."""

    def __init__(self, *, spawn: Callable[[str], Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 call: Callable | None = None) -> None:
        self.spawn, self.clock, self.call = spawn or _spawn, clock, call
        self.running: dict[str, tuple[Any, dict]] = {}
        self.started: dict[str, float] = {}
        self.swept = float("-inf")

    def step(self) -> None:
        from axor_wrap.agents import lead_files

        if self.clock() - self.swept >= SWEEP_S:
            self.swept = self.clock()
            lead_files.sweep()
        if any(o["asked"] for o in _kept()["offers"].values()):
            settle(self.call or kk._plane())
        wanted = _kept()["mine"]
        for swarm, (proc, was) in list(self.running.items()):
            if wanted.get(swarm) != was:
                log.info("%s ends: %s", swarm, "it was signed anew" if swarm in wanted else "it does no more pieces")
                self._end([self.running.pop(swarm)[0]])
                self.started.pop(swarm, None)
            elif proc.poll() is not None:
                log.warning("%s ended (%s)", swarm, proc.poll())
                del self.running[swarm]
        for swarm, e in wanted.items():
            if swarm not in self.running and self.clock() - self.started.get(swarm, -AGAIN_S) >= AGAIN_S:
                self.started[swarm] = self.clock()
                self.running[swarm] = self.spawn(swarm), e

    def _end(self, procs: list[Any]) -> None:
        for p in procs:
            p.terminate()
        until = time.monotonic() + 30
        for p in procs:
            try:
                p.wait(timeout=max(0.1, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()

    def run(self, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                try:
                    self.step()
                except (Exception, SystemExit):  # noqa: BLE001 - one bad pass does not end them
                    log.exception("a pass over the pieces for others failed")
                stop.wait(PASS_S)
        finally:
            self._end([p for p, _ in self.running.values()])
            self.running.clear()


def _log(swarm: str) -> Path:
    return Path.home() / ".axor" / f"neighbour-{swarm}.log"


def _spawn(swarm: str) -> Any:  # noqa: ANN401
    from axor_wrap.agents.programs_here import _CLI

    with open(_log(swarm), "a", encoding="utf-8") as out:
        # a session of its own: its keeper gone, it ends itself and all it started
        return subprocess.Popen([*_CLI, "neighbour", "serve", swarm], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                env={**os.environ, "AXOR_KEEPER": str(os.getpid())}, start_new_session=True)


def _runs(swarm: str, since: float) -> bool:
    """Whether a process here took it up after ``since``."""
    from axor_wrap.agents.swarm_run import state_dir

    f = state_dir(f"program-neighbour-{swarm}") / "run.pid"
    try:
        os.kill(int(json.loads(f.read_text())["pid"]), 0)
        return f.stat().st_mtime >= since
    except (OSError, ValueError, KeyError, TypeError):
        return False


# ── the command ──

def _ask(question: str, *, yes: bool = False) -> Callable[[list[str]], bool]:
    def ask(lines: list[str]) -> bool:
        for line in lines:
            print("  " + "".join(c if c.isprintable() else repr(c)[1:-1] for c in line))
        return yes or input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    return ask


def _line(prompt: str) -> str:
    """A line longer than a terminal gives by itself (macOS: 1024)."""
    with contextlib.suppress(ImportError):
        import readline  # noqa: F401 - input() reads through it then
    return input(prompt)


def run(args: Any) -> int:  # noqa: ANN401
    from axor_wrap.worker import WorkerError

    try:
        return {"join": _run_join, "add": _run_add, "list": _run_list, "remove": _run_remove, "sign": _run_sign,
                "serve": lambda a: serve(a.swarm)}[args.neighbour_command](args)
    except (WorkerError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _run_join(args: Any) -> int:  # noqa: ANN401
    call, code = kk._plane(), args.code
    if not code:
        said = offer(args.checkout, name=args.name, at=args.at, listen=args.listen, agents=args.agents, runtime=args.runtime, model=args.model)
        print(f"send this to whose lead gives you pieces; they run `axor-wrap neighbour add` with it:\n\n{pack(said)}\n\n"
              f"its number, which they see too: {number(said)}\n")
        if not sys.stdin.isatty():
            print("then run `axor-wrap neighbour join` with the code they send back")
            return 0
        code = _line("the code they send back: ")
    began = time.time()
    got = join(code, call, ask=_ask("take pieces?", yes=args.yes))
    if got is None:
        print("not joined")
        return 1
    print(f"this computer does pieces of {got['repo']} for {', '.join(a['operator'] for a in got['askers'])}; log: {_log(got['swarm'])}")
    from axor_wrap import service

    found = service.manager()
    if found is not None and found.status()[0]:
        while time.time() < began + DAEMON_S:
            if _runs(got["swarm"], began):
                print("the background service keeps it running, after a restart too")
                return 0
            time.sleep(1.0)
    print("it runs as long as this command does: Ctrl-C ends it")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        Serving().run(stop)
    except KeyboardInterrupt:
        pass
    return 0


def _run_add(args: Any) -> int:  # noqa: ANN401
    got = add(args.code or _line("the code they sent: "), name=args.name, ask=_ask("add this computer?", yes=args.yes))
    if got is None:
        print("not added")
        return 1
    name, answer = got
    print(f"\nsend this back to them; they give it to `axor-wrap neighbour join`:\n\n{pack(answer)}\n\n"
          f"its number, which they see too: {number(answer)}\n\nwhen they took it, `axor-wrap neighbour list` says that {name} answers")
    return 0


def _run_sign(args: Any) -> int:  # noqa: ANN401
    got = sign(kk._plane(), args.id, _ask("yes?", yes=args.yes), {
        "agents": args.agents, "runtimes": args.runtime.split(",") if args.runtime else [], "model": args.model})
    print(got or "declined")
    return 0 if got else 1


def _run_list(_args: Any) -> int:  # noqa: ANN401
    kept = _kept()
    for name, to in kept["theirs"].items():
        print(f"{name}: {to['operator']}'s computer does pieces of {to['repo']}, up to {to['agents']} at once; {answers(name, to)}")
    for swarm, e in kept["mine"].items():
        print(f"this computer does pieces of {e['repo']} for {', '.join(a['operator'] for a in e['askers'])}, up to {e['agents']} at once; "
              + ("it runs" if _runs(swarm, 0.0) else f"it does not run now: {_log(swarm)}"))
    if not kept["theirs"] and not kept["mine"]:
        print("no neighbours")
    return 0


def _run_remove(args: Any) -> int:  # noqa: ANN401
    for line in remove(args.name, kk._plane):
        print(line)
    return 0
