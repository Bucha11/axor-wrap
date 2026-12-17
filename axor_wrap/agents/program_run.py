"""The program's gateway on the owner's laptop (plans PG2, PG8, PG11).

- **Join.** A member's gateway posts ``{card, spec, swarm_chain}`` to
  ``POST /join``; the program gateway admits it only within the program's
  ceiling, or answers every key over it.
- **Legs.** Each pass gives every workstream without a live leg to its
  first admitted member, moves lapsed legs to their fallbacks, and collects
  finished ones: a member's result names its head (``git:<sha>``), which
  goes to the program gate's train (PG4, PG5).
- **Report.** What the plane shows (PG10).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger(__name__)
JOIN_MAX_BYTES = 256_000


class ProgramService:
    def __init__(self, pgw: Any, *, host: str = "127.0.0.1", port: int = 0,  # noqa: ANN401
                 gate: Any = None, remotes: dict[str, str] | None = None,  # noqa: ANN401
                 clock: Callable[[], float] = time.time) -> None:
        self.pgw, self.gate, self.clock = pgw, gate, clock
        self.signed_program: dict | None = None      # {doc, chain}: what members verify
        self.commands_path: Any = None               # the owner's signed commands, kept here
        self.remotes = dict(remotes or {})
        self.endpoints: dict[str, str] = {}          # member -> its gateway's url
        self.merged: dict[str, str] = {}             # workstream -> integration head
        self.refused: dict[str, list[str]] = {}      # workstream -> why its head did not go in
        self.cases: list[dict] = []
        self._lock = threading.Lock()
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # noqa: ANN401
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/program":
                    return self._send(200, service.signed_program or {})
                if self.path == "/commands":
                    return self._send(200, {"commands": service.commands()})
                return self._send(404, {"error": "no such door"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/join":
                    return self._send(404, {"error": "no such door"})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 < n <= JOIN_MAX_BYTES:
                        raise ValueError("size")
                    request = json.loads(self.rfile.read(n))
                except (ValueError, OverflowError, RecursionError):
                    return self._send(400, {"error": "a join is one JSON map"})
                code, body = service.join(request)
                self._send(code, body)

            def _send(self, code: int, body: dict) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer((host, port), Handler)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def commands(self) -> list:
        if self.commands_path is None:
            return []
        try:
            got = json.loads(self.commands_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return got if isinstance(got, list) else []

    def join(self, request: Any) -> tuple[int, dict]:  # noqa: ANN401
        from axor_core.federation.program_gateway import JoinRefused

        try:
            endpoint = str(request["card"]["body"].get("endpoint") or "")
        except (TypeError, KeyError, AttributeError):
            endpoint = ""
        if not endpoint.startswith(("http://", "https://")):
            return 409, {"refused": ["the card names no gateway endpoint (http:// or https://)"]}
        with self._lock:
            got = self.pgw.join(request, now=int(self.clock()))
            if isinstance(got, JoinRefused):
                return 409, {"refused": list(got.reasons)}
            self.endpoints[got.member] = endpoint
            log.info("%s joined with swarm %s", got.member, got.swarm)
            return 200, {"member": got.member, "swarm": got.swarm, "spec_digest": got.spec_digest}

    # ── legs ─────────────────────────────────────────────────────────────────

    def _client(self, swarm: str) -> Any:  # noqa: ANN401
        from axor_core.federation.peer_http import HttpPeerTransport

        member = next(m for m, a in self.pgw.members.items() if a.swarm == swarm)
        return HttpPeerTransport(self.pgw.gateway, swarm, self.endpoints[member],
                                 clock=self.clock)

    def _submit(self, swarm: str, lane: str, text: str) -> Any:  # noqa: ANN401
        from axor_core.federation.program_gateway import PROGRAM_LANE
        from axor_core.taint.causal_root import CausalRoot

        return self._client(swarm).submit(PROGRAM_LANE, lane, text, CausalRoot.constant())

    def step(self) -> None:
        """One pass: assign, move lapsed legs, collect results, train them."""
        from axor_core.federation.peer_http import PeerRefused
        from axor_core.federation.program_gateway import LIVE, Leg

        done = []
        with self._lock:
            now = self.clock()
            for ws in sorted(self.pgw.program.workstreams):
                leg = self.pgw.legs.get(ws)
                if leg is None:
                    try:
                        got = self.pgw.assign(ws, now=now, submit=self._submit)
                    except (PeerRefused, OSError, ValueError) as exc:
                        log.warning("%s could not be assigned: %s", ws, exc)
                        continue
                    if isinstance(got, Leg):
                        log.info("%s to %s (attempt %d)", ws, got.member, got.attempt)
            self.pgw.expire(now=now, submit=self._submit)
            for leg in list(self.pgw.legs.values()):
                if leg.status != LIVE:
                    continue
                swarm = self.pgw.members[leg.member].swarm
                try:
                    got = self._client(swarm).result(leg.task)
                except (PeerRefused, OSError, ValueError) as exc:
                    log.warning("%s's result for %s: %s", leg.member, leg.workstream, exc)
                    continue
                if got is None:
                    self.pgw.renew(leg.workstream, leg.task, now=now)   # it answered
                    continue
                if self.pgw.finished(leg.workstream, leg.task):
                    done.append((leg, got[0]))
        # the gate's checks run outside the lock: a join does not wait on them
        for leg, result in done:
            why = self._train(leg, result)
            if why:
                self._back(leg, why)

    def _back(self, leg: Any, why: list[str]) -> None:  # noqa: ANN401
        """A head that did not go in goes back to its member, as its next attempt."""
        from axor_core.federation.peer_http import PeerRefused

        self.refused[leg.workstream] = why
        with self._lock:
            try:
                self.pgw.assign(leg.workstream, now=self.clock(), submit=self._submit,
                                member=leg.member)
            except (PeerRefused, OSError, ValueError) as exc:
                log.warning("%s could not go back to %s: %s", leg.workstream, leg.member, exc)

    def _train(self, leg: Any, result: Any) -> list[str]:  # noqa: ANN401
        """Train the leg's head; why it did not go in (empty: it went in)."""
        import subprocess

        from axor_wrap.agents.program_gate import Candidate

        digest = str(result.get("digest", "")) if isinstance(result, dict) else ""
        if self.gate is None:
            return []
        if not digest.startswith("git:"):
            return ["the result names no head (git:<sha>)"]
        admitted = self.pgw.members[leg.member]
        c = Candidate(leg.member, leg.workstream, digest[4:],
                      fetch=self.remotes.get(leg.member, ""),
                      spawn_digests=(admitted.spec_digest,),
                      claimed=tuple(self.pgw.program.workstreams[leg.workstream].gates)
                      if result.get("claim") == "pass" else ())
        try:
            [out] = self.gate.train([c])
        except (OSError, subprocess.SubprocessError) as exc:
            return [f"the gate failed: {exc}"]
        self.cases.extend(out.cases)
        if out.merged:
            self.merged[leg.workstream] = out.head
            self.refused.pop(leg.workstream, None)
            return []
        return out.reasons or ["the gate refused it"]

    # ── PG10 ─────────────────────────────────────────────────────────────────

    def report(self) -> dict:
        from axor_core.kernel import program_laptop as pl

        now = self.clock()
        with self._lock:
            legs = [{"workstream": leg.workstream, "member": leg.member,
                     "attempt": leg.attempt, "status": leg.status,
                     "lease_until": leg.lease_until, "history": [list(h) for h in leg.history],
                     **({"refused": self.refused[leg.workstream]}
                        if leg.workstream in self.refused else {})}
                    for leg in self.pgw.legs.values()]
            members = {}
            for m in self.pgw.program.members:
                live = [leg for leg in self.pgw.legs.values() if leg.member == m]
                lease = max((leg.lease_until for leg in live), default=None)
                members[m] = {"state": pl.member_state(None, lease, now)
                              if m in self.pgw.members else "not joined"}
            try:
                head = self.gate.head() if self.gate is not None else ""
            except Exception:  # noqa: BLE001 - no integration branch yet
                head = ""
        return {"integration_head": head, "legs": legs, "members": members,
                "reached": {}, "reviews": []}

    def start(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run_program(service: ProgramService, *, post: Callable[[dict], None],
                poll_s: float = 30.0) -> None:
    service.start()
    log.info("program gateway at %s", service.url)
    while True:
        try:
            service.step()
            post(service.report())
        except Exception:  # noqa: BLE001 - one bad pass does not stop the program
            log.exception("a program pass failed")
        time.sleep(poll_s)


# ── the owner's side (PG11) ─────────────────────────────────────────────────

def _kept(program: str) -> Any:  # noqa: ANN401
    from axor_wrap.agents.swarm_run import state_dir

    return state_dir(f"program-{program}") / "program.json"


def sign_and_keep(keys: dict, body: dict, seq: int) -> dict:
    """Sign the program, naming this machine's program gateway key in it
    (members declare it as a peer), and keep it here for the gateway."""
    from axor_core.federation import org as fo
    from axor_core.kernel import program as pg

    from axor_wrap import keys as kk
    from axor_wrap.agents.swarm_run import _write_private, federation_key

    program = str((body.get("program") or {}).get("id") or "")
    if not program:
        raise ValueError("a program names its id (program.id)")
    gw = dict(body["program"].get("gateway") or {})
    gw["key"] = fo.public_of(federation_key(f"program-{program}"))
    signed = kk.sign_program(keys, {**body, "program": {**body["program"], "gateway": gw}},
                             seq)
    got = pg.parse_program(signed["doc"]["body"])
    if isinstance(got, pg.Refusal):
        raise ValueError(f"the program does not hold: {got.reason}")
    _write_private(_kept(program), signed)
    return signed


def kept_program(program: str) -> dict:
    return json.loads(_kept(program).read_text(encoding="utf-8"))


def commands_path(program: str) -> Any:  # noqa: ANN401
    return _kept(program).with_name("commands.json")


def sign_command(keys: dict, program: str, action: str, selector: dict,
                 params: dict | None = None, *, now: int | None = None) -> dict:
    """The owner's narrowing command over program work (PG7), kept for the
    gateway to hand to members. ``selector`` may name member and workstream."""
    import uuid

    from axor_core.federation import org as fo

    from axor_wrap import keys as kk

    owner = kk.program_owner(keys, program)
    now = int(time.time()) if now is None else now
    body = {"kind": "command", "org": keys["org"], "program": program, "action": action,
            "selector": selector, **({"params": params} if params else {}),
            "doc_id": f"command/program/{program}/{uuid.uuid4().hex}", "seq": 1,
            "issued_at": now, "not_after": now + 30 * 86_400,
            "namespace": f"program/{program}", "scope": {"program": program}}
    signed = {"doc": fo.sign(body, owner["sk"]), "chain": [keys["certs"]["admin"], owner["cert"]]}
    path = commands_path(program)
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = []
    from axor_wrap.agents.swarm_run import _write_private

    _write_private(path, [*held, signed])
    return signed


def lift_commands(program: str, selector: dict, action: str) -> int:
    """The owner takes back its ``action`` over ``selector``: it is no
    longer handed to members (lifting widens: only the owner, here)."""
    from axor_wrap.agents.swarm_run import _write_private

    path = commands_path(program)
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    kept = [c for c in held if (c["doc"]["body"].get("selector"),
                                c["doc"]["body"].get("action")) != (selector, action)]
    _write_private(path, kept)
    return len(held) - len(kept)


def gateway_for(keys: dict, program: str, *, now: int | None = None) -> Any:  # noqa: ANN401
    """The program gateway over the program this machine signed and kept."""
    from axor_core.federation import org as fo
    from axor_core.federation.org_peer import OrgContext
    from axor_core.federation.program_gateway import ProgramGateway
    from axor_core.kernel import org as ko
    from axor_core.kernel import program as pg

    from axor_wrap.agents.swarm_run import federation_key

    now = int(time.time()) if now is None else now
    try:
        signed = json.loads(_kept(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(f"no program {program} signed on this machine: "
                         "run `axor-wrap program sign` first") from None
    root = ko.root_state([keys["genesis"]], keys["pinned"], now, fo.verify, {})
    if isinstance(root, ko.Refusal):
        raise ValueError(f"the org root does not hold: {root.reason}")
    auth = ko.chain_valid(root, signed["chain"], signed["doc"], now, None, fo.verify)
    got = pg.program_from(signed["doc"], auth)
    if isinstance(got, pg.Refusal):
        raise ValueError(f"the program does not hold: {got.reason}")
    org = OrgContext(root, f"program/{program}", fo.verify)
    return ProgramGateway(got, federation_key(f"program-{program}"), org)


# ── a member's side (PG11) ──────────────────────────────────────────────────

def join_request(keys: dict, swarm: str, documents: dict, *, endpoint: str) -> dict:
    """What a member's gateway presents to join: its card (attesting the
    spec in force), the spec as its operator signed it, and the chain that
    makes the swarm's key this operator's."""
    from axor_core.federation import org as fo

    from axor_wrap import keys as kk
    from axor_wrap.agents.swarm_run import federation_key, swarm_card

    spec = documents.get("spec") or {}
    if not spec.get("doc"):
        raise ValueError(f"swarm {swarm} has no spec in force")
    return {"card": swarm_card(swarm, documents, endpoint=endpoint),
            "spec": {"doc": spec["doc"], "chain": spec.get("chain") or []},
            "swarm_chain": kk.swarm_chain(keys, swarm, fo.public_of(federation_key(swarm)))}


def _get(url: str, path: str, timeout: float = 30.0) -> Any:  # noqa: ANN401
    import urllib.request

    with urllib.request.urlopen(url.rstrip("/") + path, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read() or b"{}")


def pull_commands(keys: dict, swarm: str, url: str, *, now: int | None = None) -> list[dict]:
    """The program owner's commands, each verified here (the program and the
    command under the org root this machine pinned), written for the hosts of
    ``swarm`` to apply to program work. What does not hold is dropped."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko
    from axor_core.kernel import program as pg
    from axor_core.kernel import program_control as pc

    from axor_wrap.agents.swarm_run import PROGRAM_COMMANDS, _write_private, state_dir

    now = int(time.time()) if now is None else now
    root = ko.root_state([keys["genesis"]], keys["pinned"], now, fo.verify, {})
    if isinstance(root, ko.Refusal):
        raise ValueError(f"the org root does not hold: {root.reason}")
    signed = _get(url, "/program")
    try:
        program = pg.program_from(signed["doc"], ko.chain_valid(
            root, signed["chain"], signed["doc"], now, None, fo.verify))
    except (TypeError, KeyError, AttributeError):
        raise ValueError("the program gateway sent no program") from None
    if isinstance(program, pg.Refusal):
        raise ValueError(f"the program does not hold: {program.reason}")
    got = _get(url, "/commands")
    listed = got.get("commands") if isinstance(got, dict) else None
    out = []
    for c in (listed if isinstance(listed, list) else [])[:500]:
        try:
            auth = ko.chain_valid(root, c["chain"], c["doc"], now, None, fo.verify)
            body = pc.owner_command(program, c["doc"]["body"], auth)
        except (TypeError, KeyError, AttributeError, ValueError):
            continue
        if not isinstance(body, ko.Refusal):
            out.append({"program": program.id, "action": body["action"],
                        "selector": dict(body["selector"])})
    _write_private(state_dir(swarm) / PROGRAM_COMMANDS.format(program.id), out)
    return out


def clear_commands(swarm: str) -> None:
    """Out of every program here (a join refused, a member gone): no holds stay."""
    from axor_wrap.agents.swarm_run import PROGRAM_COMMANDS, state_dir

    for path in state_dir(swarm).glob(PROGRAM_COMMANDS.format("*")):
        path.unlink(missing_ok=True)


def post_join(url: str, request: dict, *, timeout: float = 30.0) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    raw = json.dumps(request).encode()
    req = urllib.request.Request(url.rstrip("/") + "/join", data=raw, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {"error": str(exc)}
    except (OSError, ValueError) as exc:
        return 0, {"refused": [f"the program gateway did not answer: {exc}"]}
