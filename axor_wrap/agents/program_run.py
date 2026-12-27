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

import functools
import json
import logging
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
JOIN_MAX_BYTES = 256_000
RETRY_S = 900.0               # an agent out of quota or signed out is tried again after
ASKS = "its agent's run failed: asks you: "
REVIEW_ASKS = 2               # times more a review is asked for when none came


class OnHold(Exception):  # noqa: N818 - no failure: the head waits
    """Merging is halted, or the agent whose head it is is quarantined."""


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
        self.reached: dict[str, str] = {}            # gate -> the head it last passed at
        if gate is not None:
            gate.reached = lambda: list(self.reached)
            gate.halted = lambda c: self._held(c.workstream, c.member, f"git:{c.sha}")
        self._book: Any = None                       # the repository's reputation (_reputation)
        self._top = ""                               # its checkout, as that book names it
        self.reviews: list[dict] = []                # who reviewed whom (PG6)
        self.pending: dict[str, dict] = {}           # workstream -> its head waiting for review
        # workstream -> its head on its way into the train (kept: a restart trains it)
        self.trains: dict[str, dict] = {}
        self.heads: dict[str, str] = {}              # workstream -> the last head delivered
        # workstream -> gate -> what the gate last saw there (the digest, C6)
        self.facts: dict[str, dict[str, dict]] = {}
        # workstream -> what sent it back carries words of a run that read outside text
        self.outside: dict[str, bool] = {}
        self.known: set[str] = set(pgw.program.members)   # who this feature's work was shared with
        self.tries: dict[str, int] = {}              # workstream -> heads refused, this version
        self.waits: dict[str, float] = {}            # workstream -> not asked again before
        # workstream -> the heads it was last tried together with, none of which went in
        self.mates: dict[str, dict[str, str]] = {}
        # what did not go in of the feature before this one: {workstream, head, why, paths, outside}
        self.left: list[dict] = []
        # workstream -> {why, left}: its agent said it is too large for one
        self.help: dict[str, dict[str, str]] = {}
        # workstream -> why its agent's run failed, though its head passed the gate and went in
        self.unfinished: dict[str, str] = {}
        self.on_hold: dict[str, str] = {}            # workstream -> why its head does not merge now
        # (head) -> why the swarm holds it back, and its agent's labels: of a swarm that runs in this process
        self.swarm_holds: Callable[[str], tuple[str, dict]] = lambda _digest: ("", {})
        self.renewed = False                         # load() found another feature's state
        self.state_path: Any = None                  # kept across a restart, when set
        self.board: Any = None                       # the program's board (PG9), when set
        self._lock = threading.Lock()
        self._over = threading.Event()
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # noqa: ANN401
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/program":
                    return self._send(200, service.signed_program or {})
                if self.path == "/commands":
                    return self._send(200, {"commands": service.commands()})
                if self.path.startswith("/board/") and service.board is not None:
                    return self._send(200, {"posts": service.board.read(self.path[7:])})
                return self._send(404, {"error": "no such door"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path not in ("/join", "/board"):
                    return self._send(404, {"error": "no such door"})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 < n <= JOIN_MAX_BYTES:
                        raise ValueError("size")
                    request = json.loads(self.rfile.read(n))
                except (ValueError, OverflowError, RecursionError):
                    return self._send(400, {"error": "a join is one JSON map"})
                code, body = (service.join(request) if self.path == "/join"
                              else service.owner_post(request))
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
        from axor_wrap.windows import read_list

        return read_list(self.commands_path) if self.commands_path is not None else []

    def use_board(self, path: Any) -> None:  # noqa: ANN401
        """The program's board (PG9), kept at ``path``: the owner's signed
        posts, checked on every read, and each member's word on its legs."""
        from axor_core.kernel import org as ko

        from axor_wrap.agents.board import Board
        from axor_wrap.agents.program_board import ProgramBoard

        org = self.pgw.org
        # a post holds as it was signed: a decision does not lapse with its not_after
        self.board = ProgramBoard(self.pgw.program, Board(path), authority=lambda doc, chain:
                                  ko.chain_valid(org.root, chain, doc, int(self.clock()),
                                                 org.crl, org.verify, as_signed=True))

    def owner_post(self, request: Any) -> tuple[int, dict]:  # noqa: ANN401
        from axor_wrap.agents.board import BoardError

        if self.board is None:
            return 404, {"error": "this program keeps no board"}
        try:
            post = self.board.owner_post(request["doc"], list(request["chain"]))
        except (BoardError, TypeError, KeyError) as exc:
            return 409, {"refused": [str(exc)]}
        return 200, {"post": post}

    def _claim(self, leg: Any, result: Any) -> None:  # noqa: ANN401
        """A member's word on its leg, in its workstream's channel: its claim."""
        from axor_wrap.agents.board import BoardError

        if self.board is None:
            return
        got = result if isinstance(result, dict) else {}
        try:
            self.board.member_post(
                leg.member, "agent", leg.workstream,
                f"attempt {leg.attempt}: {str(got.get('claim', '?'))[:40]} at "
                f"{str(got.get('digest', ''))[:80]}", labels=["status"])
        except (BoardError, OSError, ValueError) as exc:
            log.warning("board: %s", exc)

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
        self.save()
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

        from axor_wrap.agents import program_context
        from axor_wrap.agents.factory import OUTSIDE

        task = json.loads(text)
        if "review" not in task and (left := self._left(task)):
            task = {**task, **left}
            text = json.dumps(task, sort_keys=True)
        if "review" not in task and self.gate is not None \
                and (words := self._misleading(str(task.get("feature")))):
            task = {**task, "misleading": words}
            text = json.dumps(task, sort_keys=True)
        # the factory's: of a task its owner wrote, the code's words would make one from outside
        if "review" not in task and self.gate is not None and str(task.get("feature")).startswith(OUTSIDE):
            try:
                known = program_context.handed(self.gate.repo, self.gate.head(), {
                    w: list(x.paths) for w, x in self.pgw.program.workstreams.items()}, task["workstream"])
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                known = []                   # it reads the others' files itself
                log.warning("%s: its neighbours' contracts could not be read: %s", task["workstream"], exc)
            if known:
                # code of one that read a page may say what the page said
                text = json.dumps({**task, "context": known, "read_outside": bool(task.get("read_outside")) or any(
                    self.outside.get(w, True) for w in self.merged)}, sort_keys=True)
        return self._client(swarm).submit(PROGRAM_LANE, lane, text, CausalRoot.constant())

    def step(self) -> None:
        """One pass: assign, move lapsed legs, collect results, train them."""
        from axor_core.federation.peer_http import PeerRefused
        from axor_core.federation.program_gateway import DONE, LIVE, Leg

        done, asked = [], []
        with self._lock:
            now = self.clock()
            for ws in sorted(self.pgw.program.workstreams):
                leg = self.pgw.legs.get(ws)
                member = None
                if leg is None and self._early(ws):
                    continue
                if leg is not None:
                    # a head refused whose going back failed, or whose author left
                    if leg.status != DONE or ws not in self.refused or ws in self.pending \
                            or ws in self.trains or self._spent(ws) \
                            or now < self.waits.get(ws, 0.0):
                        continue
                    member = leg.member if leg.member in self.pgw.members \
                        else self.pgw.next_member(leg)
                    if member is None:
                        continue
                try:
                    got = self.pgw.assign(ws, now=now, submit=self._submit, member=member,
                                          previous=self._previous(ws) if leg else None)
                except (PeerRefused, OSError, ValueError) as exc:
                    log.warning("%s could not be assigned: %s", ws, exc)
                    continue
                if isinstance(got, Leg):
                    log.info("%s to %s (attempt %d)", ws, got.member, got.attempt)
            for leg in list(self.pgw.legs.values()):
                if leg.status != LIVE or leg.member not in self.pgw.members:
                    continue                 # not in (yet): its lease decides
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
                    self._claim(leg, got[0])
                    self._answered(leg, got[0])
                    self.facts.pop(leg.workstream, None)     # an earlier head's
                    self.mates.pop(leg.workstream, None)
                    self._helps(leg.workstream, got[0])
                    digest = str(got[0].get("digest", "")) if isinstance(got[0], dict) else ""
                    if digest.startswith("git:"):
                        self.heads[leg.workstream] = digest[4:]
                    if isinstance(got[0], dict) and got[0].get("unavailable") is True:
                        # no head to judge, no attempt spent: asked again later
                        self.refused[leg.workstream] = [str(got[0].get("why"))[:500]]
                        self.waits[leg.workstream] = now + RETRY_S
                    elif isinstance(got[0], dict) and got[0].get("claim") != "pass" \
                            and str(got[0].get("why", "")).startswith("asks you:"):
                        # half done and waiting for its owner: nothing to review or merge
                        asked.append((leg, [f"{ASKS}{str(got[0]['why'])[9:].strip()[:1300]}"]))
                    elif self._needs_review() and not (
                            self.gate is not None and self.gate.has(digest[4:])):
                        self.pending[leg.workstream] = {"result": got[0], "reviewer": None,
                                                        "task": None}
                    else:
                        done.append((leg, got[0], ()))
        asked += self._looks()               # outside the lock: the check runs
        with self._lock:
            # after the results: work finished while this gateway was down counts
            old = {ws: (leg.member, leg.task) for ws, leg in self.pgw.legs.items()
                   if leg.status == LIVE and now >= leg.lease_until}
            for leg in self.pgw.expire(now=now, submit=self._submit):
                if leg.status == LIVE:
                    log.info("%s moved to %s (attempt %d)", leg.workstream, leg.member,
                             leg.attempt)
            for member, task in old.values():
                self._cancel(member, task)   # its result would count for nothing
            back = [*asked, *self._reviews(done)]
            for leg, why in back:            # kept: a crash before it goes back retries
                self.refused[leg.workstream] = why
            for leg, result, reviewed_by in done:
                self.outside[leg.workstream] = _outside(result)
                self.trains[leg.workstream] = {"result": result,
                                               "reviewed_by": list(reviewed_by)}
        self.save()
        # the gate's checks run outside the lock: a join does not wait on them
        from axor_wrap.agents import limits

        self.on_hold = {ws: why for ws, item in sorted(self.trains.items())
                        if (why := self._held(ws, self.pgw.legs[ws].member, _digest(item["result"])))}
        todo = [(ws, item) for ws, item in sorted(self.trains.items())
                if item.get("held") != len(self.merged) and ws not in self.on_hold]
        ready = 0                            # how many of the next are checked ahead
        for i, (ws, item) in enumerate(todo):
            if ready == 0 and self.gate is not None and len(todo) - i > 1:
                self._ahead(todo[i:i + limits.CHECKS])
                ready = limits.CHECKS
            leg = self.pgw.legs[ws]
            try:
                why = self._train(leg, item["result"], tuple(item["reviewed_by"]))
            except OnHold as exc:            # it came while others were checked
                self.on_hold[ws] = str(exc)
                continue
            # one that did not go in was under all those checked ahead after it
            ready = 0 if why else max(0, ready - 1)
            with self._lock:
                if why and self._led() and item["result"].get("claim") == "pass" and why[0] != "no change was made":
                    # it may call what another piece is still making: tried again after each that goes in
                    item.update(held=len(self.merged), why=why)
                    continue
                self.trains.pop(ws)
                if why:
                    self.refused[ws] = why   # kept: a crash before it goes back retries
                    back.append((leg, why))
            self.save()                      # a merge is never forgotten by a crash
        with self._lock:
            alone = bool(self.trains) and not self._coming()       # nobody to wait for but one another
        if alone:
            back += self._together()
        for leg, why in back:
            self._back(leg, why)
        self.save()

    def _helps(self, ws: str, result: Any) -> None:  # noqa: ANN401
        said = result.get("help") if isinstance(result, dict) else None
        self.help.pop(ws, None)
        if isinstance(said, dict) and said.get("left"):
            self.help[ws] = {"why": str(said.get("why") or "not said")[:600], "left": str(said["left"])[:1500]}

    def _held(self, ws: str, member: str, digest: str) -> str:
        """Why a head may not merge now ("": it may): asked before each merge.
        By the owner's own commands kept here, and by those of the swarm it
        comes from when that one runs in this process (a member's own gateway
        keeps back what its swarm holds)."""
        from axor_core.kernel import swarm as sw

        why, labels = self.swarm_holds(digest)
        if why:
            return why
        now = self.clock()
        for c in self.commands():
            labels.update(program=self.pgw.program.id, member=member, workstream=ws)
            try:
                body = c["doc"]["body"]
                if body["not_after"] > now and body["action"] in ("halt_merge_train", "quarantine") \
                        and sw.matches(body["selector"], labels):
                    return "the program's owner halted merging" if body["action"] == "halt_merge_train" \
                        else "the program's owner quarantined its agent"
            except (KeyError, TypeError, AttributeError):
                continue
        return ""

    def _led(self) -> bool:
        """Cut by a lead, a piece may call what another is still making; a
        program its owner wrote says so in its route."""
        from axor_wrap.agents.factory import OUTSIDE

        return str(self.pgw.program.feature).startswith(OUTSIDE)

    def _looks(self) -> list:
        """The gate's own check of each head that waits for a review, before a
        reviewer is asked: what does not merge or pass goes back to its author
        at once, and no agent reads it. Returns those that go back. Not where
        a piece may wait for another: it says nothing there yet."""
        from axor_wrap.agents import limits

        with self._lock:
            todo = [(ws, p, leg) for ws, p in self.pending.items()
                    if not p.get("looked") and p["task"] is None and (leg := self.pgw.legs.get(ws)) is not None
                    and leg.status == "done" and leg.member in self.pgw.members]
        if self.gate is None or not todo:
            return []
        if self._led():
            for _, pend, _ in todo:
                pend["looked"] = True
            return []

        def one(at: tuple) -> Any:  # noqa: ANN401
            c = self._candidate(at[2], at[1]["result"])
            return [c] if isinstance(c, str) else self.gate.look(c)

        back = []
        with ThreadPoolExecutor(limits.CHECKS) as at_once:
            looks = [at_once.submit(one, at) for at in todo]
        for (ws, pend, leg), look in zip(todo, looks, strict=True):
            try:
                out = look.result()
            except Exception as exc:  # noqa: BLE001 - it is judged in its turn all the same
                log.warning("%s could not be looked at before its review: %s", ws, exc)
                pend["looked"] = True
                continue
            why = out if isinstance(out, list) else self._why(leg, pend["result"], out) if out.reasons else []
            with self._lock:
                pend["looked"] = True
                if why and self.pending.get(ws) is pend:
                    self.pending.pop(ws)
                    self.outside[ws] = _outside(pend["result"])
                    back.append((leg, why))
        return back

    def _together(self) -> list:
        """The heads that did not go in one by one, when nothing else is
        coming: each may need another of them, so they are tried as one. In
        together, or each back to its author with the others' heads. Returns
        those that go back."""
        from axor_wrap.agents.program_gate import Candidate

        with self._lock:
            items = [(self.pgw.legs[ws], item) for ws, item in sorted(self.trains.items())]
        heads = {leg.workstream: _digest(item["result"]).removeprefix("git:") for leg, item in items}
        held = {leg.workstream: why for leg, item in items
                if (why := self._held(leg.workstream, leg.member, _digest(item["result"])))}
        if held:
            self.on_hold.update(held)
            return []
        cs = [self._candidate(leg, item["result"], tuple(item["reviewed_by"])) for leg, item in items]
        tried = len(items) > 1 and self.gate is not None and all(isinstance(c, Candidate) for c in cs)
        outs: list = []
        if tried:
            try:
                outs = self.gate.group(cs)
            except Exception:  # noqa: BLE001 - they go back for what each of them failed on alone
                log.exception("the heads that wait for one another could not be tried together")
        if waits := next((o.waits for o in outs if o.waits), ""):
            self.on_hold.update(dict.fromkeys(heads, waits))
            return []
        back = []
        for (leg, item), out in zip(items, outs or [None] * len(items), strict=True):
            ws = leg.workstream
            if out is not None and out.merged:
                with self._lock:
                    self.trains.pop(ws, None)
                self._took(leg, item["result"], out)
                continue
            if any(o.merged for o in outs):
                continue                     # the others are in now: tried again on them
            why = list(item["why"])
            if out is not None:
                self.mates[ws] = {w: h for w, h in heads.items() if w != ws}
                why += [f"tried together with {', '.join(self.mates[ws])}, which wait as it does: {r}"
                        for r in out.reasons if r not in why][:3] or [
                            f"together with {', '.join(self.mates[ws])} it does not pass either"]
            with self._lock:
                self.trains.pop(ws, None)
                self.refused[ws] = why
            back.append((leg, why))
        return back

    def _coming(self) -> bool:
        """Whether a piece is still worked on or to be again, reviewed, or not yet tried on what is in now."""
        from axor_core.federation.program_gateway import FENCED, LIVE

        return bool(self.pending) or any(t.get("held") != len(self.merged) for t in self.trains.values()) or any(
            ws not in self.merged and ws not in self.trains and (
                leg.status in (LIVE, FENCED) or ws in self.refused and not self._spent(ws)
                and not any(w.startswith(ASKS) for w in self.refused[ws]))
            for ws, leg in self.pgw.legs.items())

    def _ahead(self, items: list) -> None:
        from axor_wrap.agents.program_gate import Candidate

        try:
            self.gate.ahead([Candidate(leg.member, ws, str(item["result"].get("digest", ""))[4:],
                                       fetch=self.remotes.get(leg.member, ""))
                             for ws, item in items if isinstance(item["result"], dict) and (leg := self.pgw.legs[ws])])
        except Exception:  # noqa: BLE001 - only time is lost: each is checked in its turn
            log.exception("no check could be run ahead")

    def _cancel(self, member: str, task: Any) -> None:  # noqa: ANN401
        """The member stops on a task that was taken from it; best effort."""
        try:
            self._client(self.pgw.members[member].swarm).cancel(task)
        except Exception as exc:  # noqa: BLE001 - away, or never got it
            log.warning("%s was not told its task is off: %s", member, exc)

    # ── PG6: a head is reviewed by another member (another family first) ────

    def _needs_review(self) -> bool:
        c = self.pgw.program.ceiling
        return bool(c.cross_member_review or c.cross_family_review)

    def _family(self, member: str, lane: str) -> str:
        """The runtime a member's lane runs: "" when it mixes runtimes."""
        from axor_core.kernel import swarm as sw

        try:
            spec = sw.parse_signed_spec(self.pgw.requests[member]["spec"]["doc"]["body"])
        except (KeyError, TypeError):
            return ""
        if isinstance(spec, sw.Refusal) or lane not in spec.lanes:
            return ""
        runtimes = {(spec.variants.get(v) or {}).get("runtime", "")
                    for v, n in spec.lanes[lane].replicas.items() if n > 0}
        return runtimes.pop() if len(runtimes) == 1 else ""

    def _slots(self) -> dict[str, tuple[str, str, str]]:
        """Every member's entry lane is a slot a review may go to:
        ``swarm:lane`` -> (member, swarm, lane)."""
        return {f"{a.swarm}:{lane}": (m, a.swarm, lane) for m, a in self.pgw.members.items()
                for lane in self.pgw.gateway.entry_lanes(a.swarm)}

    def _reviews(self, done: list) -> list:
        """Ask for each waiting head's review, and take the answers: an
        approval sends the head to the train, changes asked send the
        workstream back to its member. Under the lock."""
        from axor_core.federation.peer_http import PeerRefused
        from axor_core.federation.program_gateway import PROGRAM_LANE
        from axor_core.kernel import program_control as pc
        from axor_core.taint.causal_root import CausalRoot

        back = []
        for ws, pend in list(self.pending.items()):
            leg = self.pgw.legs.get(ws)
            if leg is None or leg.status != "done":
                self.pending.pop(ws)
                continue
            if leg.member not in self.pgw.members:
                self.pending.pop(ws)         # its author left: unmerged work stays unmerged
                self.refused[ws] = [f"{leg.member} left before its head was reviewed"]
                continue
            sha = str(pend["result"].get("digest", "")) if isinstance(pend["result"], dict) \
                else ""
            if pend["reviewer"] not in self.pgw.members:
                pend["reviewer"], pend["task"] = None, None
            if pend["task"] is None:
                if self.clock() < self.waits.get(ws, 0.0) or self.gate is not None and not pend.get("looked"):
                    continue
                slots = self._slots()
                live = [pc.Slot(m, k, self._family(m, lane)) for k, (m, _, lane) in slots.items()]
                swarm = self.pgw.members[leg.member].swarm
                lane = (self.pgw.gateway.entry_lanes(swarm) or ("",))[0]   # where legs go
                author = pc.Slot(leg.member, f"{swarm}:{lane}", self._family(leg.member, lane))
                who = pc.pick_reviewer(self.pgw.program, author, live, sha or ws)
                if who is None:
                    log.info("%s waits for a reviewer the program allows", ws)
                    continue
                _, to_swarm, to_lane = slots[who.slot]
                head = sha.removeprefix("git:")
                notes = self.gate.notes(head, self.remotes.get(leg.member, "")) if self.gate is not None else []
                expects = [f"{c.question} Expected: {c.answer}"
                           + (f" (the author answered: {said or 'it does not know'})"
                              if off else "")
                           for _, c, said, off in self._asked(ws, pend["result"])]
                text = json.dumps({"program": self.pgw.program.id, "member": who.member,
                                   "feature": self.pgw.program.feature,
                                   **({"check": self.pgw.check} if self.pgw.check else {}),
                                   "review": {"workstream": ws, "author": leg.member,
                                              "head": head, "notes": notes,
                                              "expects": expects,
                                              "outside": _outside(pend["result"])}},
                                  sort_keys=True)
                try:
                    task = self._client(to_swarm).submit(PROGRAM_LANE, to_lane, text,
                                                         CausalRoot.constant())
                except (PeerRefused, OSError, ValueError) as exc:
                    log.warning("review of %s by %s: %s", ws, who.member, exc)
                    continue
                pend.update(reviewer=who.member, task=task, slot=who.slot)
                log.info("%s's head %s to %s for review", ws, sha[:12], who.slot)
                continue
            try:
                got = self._client(self.pgw.members[pend["reviewer"]].swarm).result(pend["task"])
            except (PeerRefused, OSError, ValueError) as exc:
                log.warning("review of %s: %s", ws, exc)
                if "no such task" in str(exc):       # the reviewer lost it: asked anew
                    pend.update(reviewer=None, task=None)
                continue
            if got is None:
                continue
            said = got[0] if isinstance(got[0], dict) else {}
            # a reviewer that says its verdict (an agent CLI's run) is taken at it;
            # a plain command's is its exit code
            approved = said.get("verdict", "approve") == "approve" and said.get("claim") == "pass"
            if said.get("unavailable") is True:
                pend.update(reviewer=None, task=None)
                self.waits[ws] = self.clock() + RETRY_S
                log.warning("review of %s waits: %s", ws, str(said.get("why"))[:200])
                continue
            if said.get("verdict") == "" and pend.get("asked", 0) < REVIEW_ASKS:
                log.warning("%s gave no verdict on %s (%s): asked again", pend["reviewer"], ws,
                            str(said.get("why"))[:200])
                pend.update(reviewer=None, task=None, asked=pend.get("asked", 0) + 1)
                continue
            self.pending.pop(ws)
            self.reviews.append({"author": leg.member, "reviewer": pend["reviewer"],
                                 "slot": pend.get("slot", ""),
                                 "workstream": ws, "head": sha,
                                 "verdict": "approve" if approved else "changes"})
            del self.reviews[:-2000]
            if approved:
                # it speaks for the pieces it holds now, and another agent of the
                # author's own member for none
                done.append((leg, pend["result"], () if pend["reviewer"] == leg.member else tuple(
                    w for w in self.pgw.program.members[pend["reviewer"]].workstreams
                    if self.pgw.holder(w) in (pend["reviewer"], None))))
            else:
                asked = f"{pend['reviewer']} asked for changes in review" \
                    if said.get("verdict") != "" else "no reviewer gave a verdict"
                why = str(said.get("why") or "")[:4000]
                self.outside[ws] = _outside(pend["result"]) or _outside(said)
                back.append((leg, [f"{asked}: {why}" if why else asked,
                                   *self._misread(ws, pend["result"])]))
        return back

    def _asked(self, ws: str, result: Any) -> list[tuple[str, Any, str, bool]]:  # noqa: ANN401
        """The program's questions on ``ws`` against what its author, asked
        after the work, said: (gate, question, the answer, whether it differs).
        Nothing differs when the author could not be asked."""
        from axor_wrap.agents.brief import same_answer

        probe = result.get("probe") if isinstance(result, dict) else None
        said = probe.get("answers") if isinstance(probe, dict) else None
        said = said if isinstance(said, dict) else {}
        # by the question: a new Start may have changed them since
        return [(g, c, str(said.get(c.question, "")),
                 c.question in said and not same_answer(str(said[c.question]), c.answer))
                for g in self.pgw.program.workstreams[ws].gates
                for c in self.pgw.program.route.gate(g).context]

    def _misread(self, ws: str, result: Any, gate: str = "") -> list[str]:  # noqa: ANN401
        return [f"{c.question} Answered: {said or 'does not know'}. Expected: {c.answer}"
                for g, c, said, off in self._asked(ws, result) if off and gate in ("", g)]

    def _previous(self, ws: str) -> dict | None:
        """What the next attempt starts from: the head that did not go in, and why."""
        head = self.heads.get(ws, "")
        why = self.refused.get(ws) or []
        facts = self.facts.get(ws) or {}
        if any(f["verdict"] == "off_course" for f in facts.values()):
            head = ""                        # it lost its task: the next starts clean
        mates = self.mates.get(ws) or {}
        return {"head": head, "why": [str(w)[:4200] for w in why[:10]],
                "outside": self.outside.get(ws, True),
                **({"others": mates} if mates else {}),
                **({"gates": facts} if facts else {})} if head or why else None

    def _left(self, task: dict) -> dict:
        """What of the work given up before is this task's to take up. The same
        piece again starts from it; another one, whose files it changed, is told
        of it. {} when there is none."""
        from axor_core.kernel.program_gate import matches

        if not self.left or self.gate is None or task.get("previous"):
            return {}
        ws, paths, near = task["workstream"], task["paths"], []
        for x in self.left:
            try:
                files = self.gate.changed(x["head"])
            except (OSError, subprocess.SubprocessError):
                continue
            if not files:                    # gone, or all of it is in by now
                continue
            if x["workstream"] == ws and x["paths"] == paths:
                return {"previous": {"head": x["head"], "why": x["why"], "outside": x["outside"]}}
            if mine := [f for f in files if matches(f, paths)]:
                near.append({"workstream": x["workstream"], "head": x["head"], "why": x["why"][:3],
                             "files": mine[:20], "outside": x["outside"]})
        return {"left": near[:5], "read_outside": any(x["outside"] for x in near)} if near else {}

    def _early(self, ws: str) -> bool:
        """The work before it is not merged yet: each of its gates comes after
        a gate of a workstream still to merge."""
        p = self.pgw.program

        @functools.cache                     # thirty parts that wait for each other
        def waits(gate: str) -> bool:
            return any(any(a in w.gates and w.id != ws and w.id not in self.merged
                           for w in p.workstreams.values()) or waits(a)
                       for a in p.route.gate(gate).after)

        return all(waits(g) for g in p.workstreams[ws].gates)

    def _most(self, ws: str) -> int:
        route = self.pgw.program.route
        return max((route.gate(g).max_attempts for g in self.pgw.program.workstreams[ws].gates), default=1)

    def _spent(self, ws: str) -> bool:
        """As many heads refused as the route allows: it waits for its owner."""
        return self.tries.get(ws, 0) >= self._most(ws)

    def _back(self, leg: Any, why: list[str]) -> None:  # noqa: ANN401
        """A head that did not go in goes back to its member, as its next attempt."""
        from axor_core.federation.peer_http import PeerRefused

        ws = leg.workstream
        with self._lock:
            self.tries[ws] = self.tries.get(ws, 0) + 1
            self.refused[ws] = why
            if any(w.startswith(ASKS) for w in why):
                # only the owner can answer: asked again, it would ask again
                why.append(f"stopped after {self.tries[ws]} attempts: its agent asks you; answer "
                           "in the task and start it again")
                self.tries[ws] = max(self.tries[ws], self._most(ws))
                log.warning("%s: %s", ws, "; ".join(why)[:500])
                return
            if ws in self.help:
                # the same again would be too large again: whoever cuts the work gives it out anew
                why.append(f"stopped after {self.tries[ws]} attempts: its agent says it is too large for one "
                           f"({self.help[ws]['why']}). Left of it: {self.help[ws]['left']}")
                self.tries[ws] = max(self.tries[ws], self._most(ws))
                log.warning("%s: %s", ws, why[-1][:500])
                return
            if self._spent(ws):
                why.append(f"stopped after {self.tries[ws]} attempts: press Start in the console and "
                           "sign it to go on")
                log.warning("%s: %s", ws, why[-1])
                return
        log.info("%s goes back to %s: %s", ws, leg.member, "; ".join(why)[:300])
        with self._lock:
            try:
                self.pgw.assign(leg.workstream, now=self.clock(), submit=self._submit,
                                member=leg.member, previous=self._previous(leg.workstream))
            except (PeerRefused, OSError, ValueError) as exc:
                log.warning("%s could not go back to %s: %s", leg.workstream, leg.member, exc)

    def _train(self, leg: Any, result: Any, reviewed_by: tuple = ()) -> list[str]:  # noqa: ANN401
        """Train the leg's head; why it did not go in (empty: it went in)."""
        digest = _digest(result)
        if self.gate is None:
            return []
        if leg.member not in self.pgw.members:
            return [f"{leg.member} left"]
        if held := self._held(leg.workstream, leg.member, digest):
            raise OnHold(held)
        c = self._candidate(leg, result, reviewed_by)
        if isinstance(c, str):
            return [c]
        try:
            [out] = self.gate.train([c])
        except Exception as exc:  # noqa: BLE001 - one head never holds the train
            log.exception("the gate failed on %s", leg.workstream)
            return [f"the gate failed: {exc}"]
        if out.waits:
            raise OnHold(out.waits)
        self.cases.extend(out.cases)
        if out.merged:
            self._took(leg, result, out)
            return []
        return self._why(leg, result, out)

    def _candidate(self, leg: Any, result: Any, reviewed_by: tuple = ()) -> Any:  # noqa: ANN401
        """The head as the gate takes it, or why it is none."""
        from axor_wrap.agents.program_gate import Candidate

        digest = _digest(result)
        if leg.member not in self.pgw.members:
            return f"{leg.member} left"
        if not digest.startswith("git:"):
            return "the result names no head (git:<sha>)"
        admitted = self.pgw.members[leg.member]
        probe = result.get("probe")
        asked = isinstance(probe, dict) and isinstance(probe.get("workstream"), str)
        return Candidate(leg.member, leg.workstream, digest[4:],
                      fetch=self.remotes.get(leg.member, ""), reviewed_by=reviewed_by,
                      spawn_digests=(admitted.spec_digest,),
                      claimed=tuple(self.pgw.program.workstreams[leg.workstream].gates)
                      if result.get("claim") == "pass" else (),
                      believes=probe.get("passes") if asked and isinstance(
                          probe.get("passes"), bool) else None,
                      on_course=probe["workstream"] == leg.workstream if asked else None)

    def _saw(self, leg: Any, result: Any, out: Any) -> None:  # noqa: ANN401
        if out.merged or out.wrong:
            self._learn(leg, result, went_in=out.merged)
        if out.gates:
            self.facts[leg.workstream] = {
                g: {**f, "misread": self._misread(leg.workstream, result, g)}
                for g, f in out.gates.items()}

    def _took(self, leg: Any, result: Any, out: Any) -> None:  # noqa: ANN401
        """Its head went in."""
        self._saw(leg, result, out)
        self.merged[leg.workstream] = out.head
        self.unfinished.pop(leg.workstream, None)
        if result.get("claim") != "pass":
            self.unfinished[leg.workstream] = str(result.get("why") or "its run failed")[:600]
        self.refused.pop(leg.workstream, None)
        self.mates.pop(leg.workstream, None)
        for gate in self.pgw.program.workstreams[leg.workstream].gates:
            self.reached[gate] = out.head

    def _why(self, leg: Any, result: Any, out: Any) -> list[str]:  # noqa: ANN401
        """Why its head did not go in, as its author is told; [] when nothing is against it."""
        self._saw(leg, result, out)
        why = str(result.get("why") or "")
        failed = result.get("claim") != "pass"
        return [*(out.reasons or ["the gate refused it"]),
                *([f"its agent's run failed: {why[:1300]}"] if why and failed else []),
                # a run that changed nothing says why: a command refused, a question
                *([f"its agent said: {why[:1500]}"] if why and not failed
                  and out.reasons == ["no change was made"] else []),
                *self._misread(leg.workstream, result)]

    # ── what misled its authors (axor-sentinel) ──────────────────────────────

    def _reputation(self) -> Any:  # noqa: ANN401
        """The repository's reputation book, one with the agents' sidecars here."""
        if self._book is None:
            from axor_wrap.observe import ReputationBook, book_path, checkout_of, origin_id

            repo = str(self.gate.repo)
            self._book = ReputationBook(path=book_path(repo))
            if top := checkout_of(repo):
                self._book.path_roots[top] = origin_id(top)
                self._top = top
        return self._book

    def _learn(self, leg: Any, result: Any, *, went_in: bool) -> None:  # noqa: ANN401
        """The gate's word on a head, for the files its author had read."""
        read = result.get("read") if isinstance(result, dict) else None
        if self.gate is None or not isinstance(read, list):
            return
        try:
            book = self._reputation()
            book.judged(f"{self.pgw.program.id}/{leg.workstream}",
                        [f"{self._top}/{r[5:]}" for r in read[:500] if isinstance(r, str) and r.startswith("file:")
                         ] if self._top else [], went_in=went_in)
        except Exception as exc:  # noqa: BLE001 - reputation never stops a program
            log.warning("the gate's word on %s was not kept for reputation: %s", leg.workstream, exc)

    def _answered(self, leg: Any, result: Any) -> None:  # noqa: ANN401
        """What its author answered about the task, and what it had read: two
        that are wrong alike were misled by the same (agents/sources)."""
        from axor_wrap.agents import sources

        read = result.get("read") if isinstance(result, dict) else None
        if self.gate is None or not isinstance(read, list):
            return
        try:
            got = [(c.question, said, not off) for _, c, said, off in self._asked(leg.workstream, result) if said]
            if got:
                sources.answered(self._repo_name(), f"{leg.member}/{self.pgw.program.id}/{leg.workstream}",
                                 [str(r)[:400] for r in read[:500]], got)
        except Exception as exc:  # noqa: BLE001 - as above
            log.warning("what the author of %s answered was not kept: %s", leg.workstream, exc)

    def _repo_name(self) -> str:
        from axor_wrap.agents.repo import repo_identity

        return repo_identity(str(self.gate.repo))[1]

    def _misleading(self, feature: str) -> str:
        """What an agent is told of the files that misled those before it, on
        whichever machine it works; less what ``feature`` says of them already."""
        from axor_wrap.agents import sources

        try:
            told = [w for w in [sources.words(self._repo_name())] if w not in feature]
            if files := [rid.partition("/")[2] for rid in self._reputation().refused_after()]:
                told.append("Several agents whose work was refused had read these, and none whose work went in. Check "
                            "what they say against the code and its tests:\n" + "\n".join(f"- {f}" for f in files[:8]))
        except Exception as exc:  # noqa: BLE001 - as above
            log.warning("what misled earlier agents could not be read: %s", exc)
            return ""
        return "\n\n".join(told)

    # ── PG10 ─────────────────────────────────────────────────────────────────

    def report(self) -> dict:
        from axor_core.kernel import program_laptop as pl

        from axor_wrap.agents import lead_files

        now = self.clock()
        with self._lock:
            legs = [{"workstream": leg.workstream, "member": leg.member,
                     "attempt": leg.attempt, "status": leg.status,
                     "lease_until": leg.lease_until, "history": [list(h) for h in leg.history],
                     **({"refused": self.refused[leg.workstream]}
                        if leg.workstream in self.refused else {}),
                     **({"held": self.on_hold[leg.workstream]} if leg.workstream in self.on_hold else {})}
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
        return {"seq": self.pgw.program.seq, "integration_head": head, "legs": legs, "members": members,
                "reached": dict(self.reached),
                "gates": {g: dict(f) for facts in self.facts.values() for g, f in facts.items()},
                "reviews": [{"author": r["author"], "reviewer": r["reviewer"]}
                            for r in self.reviews],
                # who its lead started (agents/lead_run)
                **({"tree": tree} if (tree := lead_files.shown(self.pgw.program.id)) else {})}

    # ── a restart ────────────────────────────────────────────────────────────

    def save(self) -> None:
        if self.state_path is None:
            return
        from axor_wrap.windows import write_private

        with self._lock:
            state = {"gateway": self.pgw.snapshot(), "endpoints": dict(self.endpoints),
                     "merged": dict(self.merged), "refused": dict(self.refused),
                     "heads": dict(self.heads), "facts": dict(self.facts),
                     "outside": dict(self.outside), "known": sorted(self.known),
                     "tries": dict(self.tries), "seq": self.pgw.program.seq,
                     "feature": self.pgw.program.feature,
                     "reached": dict(self.reached), "reviews": list(self.reviews),
                     "trains": dict(self.trains), "mates": dict(self.mates), "left": list(self.left),
                     "help": dict(self.help), "unfinished": dict(self.unfinished),
                     "paths": {ws: list(w.paths) for ws, w in self.pgw.program.workstreams.items()},
                     "pending": {ws: {"result": p["result"], "reviewer": p["reviewer"],
                                      "slot": p.get("slot", ""), "asked": p.get("asked", 0),
                                      "looked": bool(p.get("looked")),
                                      "task": p["task"].as_dict() if p["task"] else None}
                                 for ws, p in self.pending.items()}}
            write_private(self.state_path, state)      # one writer at a time

    def load(self) -> list[str]:
        """Take a kept state back: members whose joins no longer hold must join again."""
        from axor_core.contracts.assignment import Assignment

        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            return []
        self.renewed = state.get("feature", "") != self.pgw.program.feature
        if self.renewed:                     # other work: only who joined, and where
            state = {"gateway": {"requests": (state.get("gateway") or {}).get("requests")},
                     "endpoints": state.get("endpoints"), "left": _not_in(state)}
        with self._lock:
            lost = self.pgw.restore(state.get("gateway") or {}, now=int(self.clock()))
            self.endpoints = {m: e for m, e in (state.get("endpoints") or {}).items()
                              if m in self.pgw.members}
            self.known |= set(state.get("known") or ())
            for key in ("merged", "refused", "reached", "heads", "facts", "tries", "outside", "mates", "help", "unfinished"):
                setattr(self, key, dict(state.get(key) or {}))
            self.left = [x for x in state.get("left") or [] if isinstance(x, dict)]
            # a workstream taken out of the program: put back, it is new work
            self.merged = {ws: h for ws, h in self.merged.items()
                           if ws in self.pgw.program.workstreams}
            if state.get("seq") != self.pgw.program.seq:
                self.tries = {}              # a new version: its owner said go on
                self.help = {}
            self.reviews = list(state.get("reviews") or [])
            self.trains = {ws: t for ws, t in (state.get("trains") or {}).items()
                           if ws in self.pgw.legs}
            for ws, p in (state.get("pending") or {}).items():
                task = Assignment(**p["task"]) if p.get("task") else None
                if task is not None and p.get("reviewer") in self.pgw.members:
                    self.pgw.gateway.adopt(task, self.pgw.members[p["reviewer"]].swarm)
                else:
                    task = None
                self.pending[ws] = {"result": p.get("result"),
                                    "reviewer": p.get("reviewer") if task else None,
                                    "task": task, "slot": p.get("slot", "") if task else "",
                                    "asked": int(p.get("asked") or 0), "looked": p.get("looked") is True}
        return lost

    def start(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        threading.Thread(target=self._stand, daemon=True).start()

    def _stand(self) -> None:
        """Beside the passes: a gate's checks may take longer than a lease."""
        from axor_wrap.agents.swarm_gateway import RENEW_S

        while not self._over.wait(RENEW_S):
            try:
                self.renew()
            except Exception:  # noqa: BLE001 - tried again in a minute
                log.exception("renewing what members work on")

    def renew(self) -> None:
        """Tell each member that its work is still wanted: past its lease its
        agents send nothing out."""
        from axor_core.federation.program_gateway import LIVE

        with self._lock:
            out = [(leg.member, leg.task) for leg in self.pgw.legs.values() if leg.status == LIVE]
            out += [(p["reviewer"], p["task"]) for p in self.pending.values() if p.get("task")]
            asked = [(self._client(self.pgw.members[m].swarm), task) for m, task in out if m in self.pgw.members]
        for client, task in asked:
            if hasattr(client, "renew"):         # not of a core from before leases
                client.renew(task)

    def stop(self) -> None:
        self._over.set()
        self.server.shutdown()
        self.server.server_close()


def _digest(result: Any) -> str:  # noqa: ANN401
    return str(result.get("digest", "")) if isinstance(result, dict) else ""


def _not_in(state: dict) -> list[dict]:
    """The work a kept state holds that was given up: its head, and why it did
    not go in. What is made next may need it."""
    out = []
    for ws, why in (state.get("refused") or {}).items():
        head = (state.get("heads") or {}).get(ws)
        lost = any(isinstance(f, dict) and f.get("verdict") == "off_course"
                   for f in ((state.get("facts") or {}).get(ws) or {}).values())
        if head and not lost and ws not in (state.get("merged") or {}):
            out.append({"workstream": ws, "head": str(head), "why": [str(w)[:1500] for w in why[:5]
                                                                     if not str(w).startswith("stopped after")],
                        "paths": (state.get("paths") or {}).get(ws) or [],
                        "outside": (state.get("outside") or {}).get(ws, True) is not False})
    return out


def _outside(result: Any) -> bool:  # noqa: ANN401
    """Whether a run's words may be somebody else's: it read outside text, or
    does not say it did not."""
    return not isinstance(result, dict) or result.get("outside") is not False


def gateway_service(keys: dict, program: str, checkout: Path, check: list[str], *,
                    host: str = "127.0.0.1", port: int = 0, remotes: dict | None = None,
                    branch_from: str = "") -> ProgramService:
    """This machine's gateway for a program it signed: its gate on
    ``checkout`` running ``check`` (sandboxed as the program says), its kept
    state and board. The integration branch must be there, or is made from
    ``branch_from`` when given."""
    import subprocess

    from axor_wrap.agents.program_gate import ProgramGateRunner, command_check

    pgw = gateway_for(keys, program)
    pgw.check = shlex.join(check)
    branch = pgw.program.integration_branch
    gate = ProgramGateRunner(pgw.program, checkout,
                             command_check(check, sandbox=pgw.program.ceiling.sandbox),
                             holder=pgw.holder,
                             admitted=lambda m: pgw.members[m].spec_digest
                             if m in pgw.members else None)
    try:
        gate.head()
    except (OSError, subprocess.SubprocessError):
        if not branch_from or subprocess.run(
                ["git", "-C", str(checkout), "branch", "--no-track", "--", branch, branch_from],
                capture_output=True, check=False).returncode:
            raise ValueError(f"{checkout} has no branch {branch}: create it (git branch "
                             f"{branch} origin/{branch}, or from the branch the work starts at) first") from None
    if branch_from and gate.behind(branch_from):
        gate.forward(branch_from)            # its earlier work is in there: go on from it
    service = ProgramService(pgw, host=host, port=port, gate=gate, remotes=remotes or {})
    service.signed_program = kept_program(program)
    service.commands_path = commands_path(program)
    service.state_path = commands_path(program).with_name("state.json")
    service.use_board(service.state_path.with_name("board.json"))
    return service


def run_program(service: ProgramService, *, post: Callable[[dict], None],
                poll_s: float = 30.0) -> None:
    from axor_wrap.agents import limits

    limits.guard()                           # its agents and their checks run under it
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
    from axor_wrap.agents.swarm_run import federation_key
    from axor_wrap.windows import write_private

    program = str((body.get("program") or {}).get("id") or "")
    if not program:
        raise ValueError("a program names its id (program.id)")
    kk.enforced(body, "program")
    gw = dict(body["program"].get("gateway") or {})
    gw["key"] = fo.public_of(federation_key(f"program-{program}"))
    signed = kk.sign_program(keys, {**body, "program": {**body["program"], "gateway": gw}},
                             seq)
    got = pg.parse_program(signed["doc"]["body"])
    if isinstance(got, pg.Refusal):
        raise ValueError(f"the program does not hold: {got.reason}")
    write_private(_kept(program), signed)
    return signed


def merged_here(program: str, feature: str) -> set[str]:
    """The workstreams a Start with this feature finds merged already."""
    try:
        state = json.loads(_kept(program).with_name("state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set(state.get("merged") or {}) if state.get("feature") == feature else set()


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
    from axor_wrap.windows import read_list, write_private

    path = commands_path(program)
    write_private(path, [*read_list(path), signed])
    return signed


def lift_commands(program: str, selector: dict, action: str) -> int:
    """The owner takes back its ``action`` over ``selector``: it is no
    longer handed to members (lifting widens: only the owner, here)."""
    from axor_wrap.windows import read_list, write_private

    path = commands_path(program)
    held = read_list(path)
    kept = [c for c in held if (c["doc"]["body"].get("selector"),
                                c["doc"]["body"].get("action")) != (selector, action)]
    write_private(path, kept)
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

    from axor_wrap.agents.swarm_run import PROGRAM_COMMANDS, state_dir
    from axor_wrap.windows import write_private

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
    write_private(state_dir(swarm) / PROGRAM_COMMANDS.format(program.id), out)
    return out


def clear_commands(swarm: str) -> None:
    """Out of every program here (a join refused, a member gone): no holds stay."""
    from axor_wrap.agents.swarm_run import PROGRAM_COMMANDS, state_dir

    for path in state_dir(swarm).glob(PROGRAM_COMMANDS.format("*")):
        path.unlink(missing_ok=True)


def sign_board_post(keys: dict, program: str, channel: str, text: str, *,
                    now: int | None = None) -> dict:
    """The owner's post on the program's board (PG9), signed: ``{doc, chain}``."""
    import uuid

    from axor_core.federation import org as fo

    from axor_wrap import keys as kk

    owner = kk.program_owner(keys, program)
    now = int(time.time()) if now is None else now
    body = {"kind": "board_post", "org": keys["org"], "channel": channel, "text": text,
            "doc_id": f"board/program/{program}/{uuid.uuid4().hex}", "seq": 1,
            "issued_at": now, "not_after": now + 86_400,
            "namespace": f"program/{program}", "scope": {"program": program}}
    return {"doc": fo.sign(body, owner["sk"]), "chain": [keys["certs"]["admin"], owner["cert"]]}


def post_join(url: str, request: dict, *, timeout: float = 30.0,
              path: str = "/join") -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    raw = json.dumps(request).encode()
    req = urllib.request.Request(url.rstrip("/") + path, data=raw, method="POST",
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
