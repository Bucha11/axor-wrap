"""The swarm's gateway on this machine (plan F2, F3): the only way between
swarms. It holds the swarm's federation key; agents never do.

- ``axor-wrap swarm gateway`` serves peers over HTTP: it takes their tasks
  into this swarm's entry lanes, through the trust ladder, and writes them to
  the swarm's **inbox** on this machine. A host here starts an agent in that
  lane on the task, marked as from outside (``AXOR_TASK_FROM``), so its
  sidecar holds the task's text untrusted, never as the user's words. When the
  agent exits, the host writes its result (the checkout's commit) back, and
  the gateway reports it to the peer, signed.
- ``axor-wrap swarm ask`` sends a task to a peer swarm through the same key
  and waits for its result. The result is the peer's claim, held untrusted.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import http.client
import json
import logging
import time
import urllib.error
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from axor_wrap.agents import exchange
from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
POLL_S = 2.0
PUT_AGAIN_S, PUTS = 30.0, 5      # work the remote did not take is sent again so often
LOST_S = 900.0           # how long a peer that took a task may be out of reach before it is given up
RENEW_S = 60.0           # how often a sender says it still stands behind its task (a lease is 15 minutes)


def make_gateway(swarm: str, body: dict, org: Any = None) -> Any:  # noqa: ANN401
    """``body``: the swarm's spec as OrgTrust.spec verified it: it says who the
    peers are. ``org`` (OrgTrust.org): which of them are this operator's too."""
    from axor_core.federation.swarm_gateway import SwarmGateway
    from axor_core.kernel import swarm as sw

    from axor_wrap.agents.swarm_run import federation_key

    spec = sw.parse_signed_spec(body)
    if isinstance(spec, sw.Refusal):
        raise ValueError(f"the swarm's spec does not hold: {spec.reason}")
    if spec.swarm != swarm:
        raise ValueError(f"the spec is for swarm {spec.swarm!r}")
    return SwarmGateway(spec, federation_key(swarm), org=org)


def card_of(swarm: str, documents: dict, *, endpoint: str = "") -> dict:
    """The card a peer is shown, with the certificates that say whose swarm this
    is where its operator's key is on this machine (else it is any other peer)."""
    from axor_core.federation import org as fo

    from axor_wrap import keys as kk
    from axor_wrap.agents.swarm_run import federation_key, swarm_card

    card = swarm_card(swarm, documents, endpoint=endpoint)
    try:
        keys = kk.load()
        if f"operator/{keys['operator']}/swarm/{swarm}" != documents["spec"]["doc"]["body"].get("namespace"):
            return card
        return {**card, "chain": kk.swarm_chain(keys, swarm, fo.public_of(federation_key(swarm)))}
    except (SystemExit, KeyError, OSError):
        return card


# ── the inbox: tasks from peers, shared by the gateway and the hosts here ────

class Inbox:
    """``{key: {peer, lane, text, status, slot, result}}`` in one file, under
    a lock: pending → taken (a slot's agent works on it) → done → reported."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict]:
        from axor_wrap.agents.signed import _locked

        with _locked(self.path.with_suffix("")):      # inbox.lock
            try:
                items = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                items = {}
            before = json.dumps(items)
            yield items
            if json.dumps(items) != before:      # a read leaves the file alone
                write_private(self.path, items)

    def all(self) -> list[tuple[str, dict]]:
        with self._held() as items:
            return [(k, dict(v)) for k, v in items.items()]

    def lease(self, key: str) -> Path:
        """Where it stands until when the task's sender was last heard to stand
        behind it. No such file: it gave no lease."""
        return self.path.parent / "leases" / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")

    def leased(self, key: str, until: float | None) -> None:
        if until is not None:
            self.lease(key).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_private(self.lease(key), {"until": until})

    def add(self, key: str, peer: str, lane: str, text: str,
            envelope: dict | None = None, clean: bool = False) -> None:
        """``clean``: this operator's own words, by a swarm of theirs that says so."""
        with self._held() as items:
            items.setdefault(key, {"peer": peer, "lane": lane, "text": text,
                                   "envelope": envelope, "clean": clean,
                                   "status": "pending", "slot": "", "result": None})

    def take(self, lane: str, slot: str, skip: frozenset[str] = frozenset()
             ) -> tuple[str, dict] | None:
        with self._held() as items:
            # another's work that waits for a review goes before a new piece
            for key, item in sorted(items.items(), key=lambda kv: not _is_review(kv[1])):
                if item["lane"] == lane and item["status"] == "pending" and key not in skip:
                    item["status"], item["slot"] = "taken", slot
                    return key, dict(item)
        return None

    def release(self, key: str) -> None:
        """The agent on it was stopped: another may take it."""
        with self._held() as items:
            if key in items and items[key]["status"] == "taken":
                items[key]["status"], items[key]["slot"] = "pending", ""

    def release_taken(self) -> None:
        """At a host's start: what an earlier host here took and did not
        finish goes back (one host per swarm on a machine)."""
        with self._held() as items:
            for item in items.values():
                if item["status"] == "taken":
                    item["status"], item["slot"] = "pending", ""

    def finish(self, key: str, result: dict, labels: dict | None = None) -> None:
        """``labels``: of the agent whose result it is, as it was spawned."""
        with self._held() as items:
            if key in items and items[key]["status"] == "taken":
                items[key].update(status="done", result=result, labels=dict(labels or {}))

    def labels(self, digest: str) -> dict:
        """Of the agent whose result is this head; {} when it is none of here."""
        with self._held() as items:
            return next((dict(v.get("labels") or {}) for v in items.values() if not _is_review(v)
                         and digest and (v.get("result") or {}).get("digest") == digest), {})

    def done(self) -> list[tuple[str, dict]]:
        with self._held() as items:
            return [(k, dict(v)) for k, v in items.items() if v["status"] == "done"]

    def drop(self, key: str) -> None:
        """Its peer cancelled it: no agent takes it now, the one on it stops."""
        with self._held() as items:
            if key in items and items[key]["status"] in ("pending", "taken"):
                items[key]["status"] = "cancelled"

    def cancelled(self) -> set[str]:
        with self._held() as items:
            return {k for k, v in items.items() if v["status"] == "cancelled"}

    def drop_waiting(self) -> None:
        """The work asked for is another now: what no agent took goes."""
        with self._held() as items:
            for item in items.values():
                if item["status"] == "pending":
                    item["status"] = "cancelled"

    def reported(self, key: str) -> None:
        with self._held() as items:
            if key in items:
                items[key]["status"] = "reported"
        self.lease(key).unlink(missing_ok=True)


def _is_review(item: dict) -> bool:
    try:
        return isinstance(json.loads(item["text"]).get("review"), dict)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def held_back(eff: Any, item: dict, *, merges: bool = True) -> str:  # noqa: ANN401
    """Why an agent's result does not leave this swarm yet ("": it may): the
    agent is quarantined, or, with ``merges``, the swarm's merges are halted
    and it is work for a program. ``eff``: the spec in force."""
    from axor_core.kernel import swarm as sw

    if eff is None:
        return "the swarm's spec has not been read yet"
    if "quarantine" in sw.holds(eff, item.get("labels") or {}):
        return "its agent is quarantined"
    if merges and eff.merge_halted and str(item.get("peer", "")).startswith("program-") and not _is_review(item):
        return "the swarm's merges are halted"
    return ""


class InForce:
    """The spec in force with its commands, read again every ``READ_S``; the
    last one read stands while the plane is away, None before the first."""
    READ_S = 10.0

    def __init__(self, trust: Any, swarm: str, call: Callable) -> None:  # noqa: ANN401
        self.trust, self.swarm, self.call = trust, swarm, call
        self._eff: Any = None
        self._next = 0.0

    def __call__(self) -> Any:  # noqa: ANN401
        if time.monotonic() >= self._next:
            self._next = time.monotonic() + self.READ_S
            try:
                docs = self.call("GET", f"/v1/swarms/{self.swarm}/documents", None)
                if isinstance(docs.get("org"), dict):
                    self.trust.ingest(docs["org"])
                self._eff = self.trust.in_force(self.swarm, docs, self.trust.spec(self.swarm, docs),
                                                now=int(time.time()))
            except Exception as exc:  # noqa: BLE001 - the plane away, or words nobody signed
                log.warning("what is in force for %s could not be read: %s", self.swarm, exc)
        return self._eff


def inbox_for(swarm: str) -> Inbox:
    from axor_wrap.agents.swarm_run import state_dir

    return Inbox(state_dir(swarm) / "inbox.json")


def task_key(task: Any) -> str:  # noqa: ANN401
    return f"{task.peer}/{task.origin.task_id}/{task.origin.attempt}"


def checkout_result(workdir: Path, code: int | None) -> dict:
    """What an agent's run comes to: the commit its checkout is at."""
    import subprocess

    from axor_wrap.agents import safe_git

    try:
        sha = safe_git.run(workdir, "rev-parse", "HEAD", timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return {"digest": f"git:{sha}" if sha else "", "claim": "pass" if code == 0 else "fail",
            "exit": code}


# ── the gateway process ──────────────────────────────────────────────────────

class GatewayService:
    def __init__(self, gateway: Any, inbox: Inbox, *, host: str, port: int,  # noqa: ANN401
                 card: dict | None = None, held: Callable[[dict], str] | None = None,
                 org: Callable[[], Any] | None = None) -> None:
        from axor_core.federation.peer_http import PeerTaskServer

        self.gateway, self.inbox = gateway, inbox
        self.held, self._waits = held, {}        # why a result stays here (held_back), as said last
        self._puts: dict[str, tuple[int, float]] = {}      # key -> (times its work was not taken, when next)
        self.tasks: dict[str, Any] = {}
        self.org, self._org_at = org, 0.0        # what is held of the org, as the plane last carried it
        # (a core from before leases gives none and is told of none)
        leases = {"on_lease": lambda task, until: self.inbox.leased(task_key(task), until)} \
            if hasattr(gateway, "lease_until") else {}
        self.server = PeerTaskServer(gateway, self._take, host=host, port=port, card=card, **leases)
        self._resume()

    def _resume(self) -> None:
        """The tasks taken before a restart: their peers ask about them still,
        also about a result they had not read yet."""
        from axor_core.policy.gates import GateDecision

        for key, item in self.inbox.all():
            if not item.get("envelope") or item["status"] == "cancelled":
                continue
            try:
                task = self.server.resume(item["envelope"])
            except ValueError:
                continue
            if isinstance(task, GateDecision):
                log.warning("%s is not taken up again: %s", key, task.reason)
                continue
            self.tasks[key] = task
            if item["status"] == "reported" and item.get("result") is not None:
                self._answer(key, task, item["result"])

    def _answer(self, key: str, task: Any, result: dict) -> None:  # noqa: ANN401
        from axor_core.contracts.taint import TaintSource
        from axor_core.federation.peer_http import PeerRefused
        from axor_core.taint.causal_root import CausalRoot

        root = task.verdict.root
        result = {k: v for k, v in result.items() if k != exchange.PUT}      # of this computer alone
        if self._mine(task) and result.get("outside") is not False:
            # one of this operator's swarms takes our marks as they are: what an
            # agent that read outside text says, or nobody knows of, is no clean word
            root = CausalRoot.mint(root, CausalRoot.external_read(TaintSource.CHILD_AGENT))
        try:
            self.server.finish(task, result, root)
        except PeerRefused as exc:
            log.warning("a result for %s could not go back: %s", key, exc)

    def _mine(self, task: Any) -> bool:  # noqa: ANN401
        return self.gateway.standing(task.peer) == "intra"

    def _take(self, task: Any) -> None:  # noqa: ANN401
        key = task_key(task)
        self.tasks[key] = task
        if hasattr(self.gateway, "lease_until"):
            self.inbox.leased(key, self.gateway.lease_until(task))      # before a host may take it
        self.inbox.add(key, task.peer, task.lane, str(task.text), self.server.envelope(task),
                       clean=self._mine(task) and not task.verdict.root.is_tainted)
        log.info("a task from %s for lane %s (%s)", task.peer, task.lane, task.verdict.level)

    def step(self) -> None:
        """Report what the agents here finished to the peers that asked."""
        if self.org is not None and time.monotonic() >= self._org_at and hasattr(self.gateway, "hold"):
            self._org_at = time.monotonic() + InForce.READ_S
            self.gateway.hold(self.org(), now=time.time())
        for key, task in list(self.tasks.items()):
            if self.server.cancelled(task):
                self.inbox.drop(key)
        for key, item in self.inbox.done():
            task = self.tasks.get(key)
            if task is None:
                continue        # kept by a version before it kept envelopes
            if self.server.cancelled(task):
                self.inbox.reported(key)
                continue
            result = item["result"]
            if why := self.held(item) if self.held is not None else "":
                if not _is_review(item):
                    if self._waits.get(key) != why:
                        self._waits[key] = why
                        log.info("the result of %s waits: %s", key, why)
                    continue
                # nobody waits for a verdict that does not count: another gives one
                result = {"claim": "fail", "digest": "", "verdict": "", "unavailable": True, "why": why}
            self._waits.pop(key, None)
            if exchange.PUT in result and (result := self._sent(key, task, result)) is None:
                continue
            self._answer(key, task, result)
            self.inbox.reported(key)


    def _sent(self, key: str, task: Any, result: dict) -> dict | None:  # noqa: ANN401
        """``result`` once its commit is on the remote, for a lead on another
        computer; None: not yet. Nothing goes out for a task whose sender is gone."""
        tried, again = self._puts.get(key, (0, 0.0))
        until = self.gateway.lease_until(task) if hasattr(self.gateway, "lease_until") else None
        if time.monotonic() < again or until is not None and time.time() > until:
            return None
        put = result[exchange.PUT]
        try:
            exchange.put(put["repo"], put["head"], put["ref"])
        except exchange.Failed as exc:
            log.warning("the work of %s does not go out: %s", key, exc)
            self._puts[key] = tried + 1, time.monotonic() + PUT_AGAIN_S
            if tried + 1 < PUTS:
                return None
            result = {"claim": "fail", "digest": "", "why": f"it was done, but could not be handed over: {exc}"}
        self._puts.pop(key, None)
        return result


def run_gateway(service: GatewayService, *, poll_s: float = POLL_S) -> None:
    service.server.start()
    log.info("gateway at %s", service.server.url)
    try:
        while True:
            try:
                service.step()
            except Exception:  # noqa: BLE001 - one bad pass never stops the gateway
                log.exception("a gateway pass failed")
            time.sleep(poll_s)
    except KeyboardInterrupt:
        pass
    finally:
        service.server.stop()


# ── asking a peer ────────────────────────────────────────────────────────────

class Part:
    """A task taken here (its key in the inbox) that a part is given on of: as
    the gateway's own process keeps it, for this one."""

    def __init__(self, gateway: Any, inbox: Inbox, key: str) -> None:  # noqa: ANN401
        from axor_core.federation.peer_http import envelope_from_dict
        from axor_core.policy.gates import GateDecision

        if not hasattr(gateway, "stands_until"):
            raise ValueError("this axor-core cannot give on a part of a task: update it")
        self.gateway, self.inbox, self.key = gateway, inbox, key
        item = dict(inbox.all()).get(key)
        if item is None or item["status"] != "taken" or not item.get("envelope"):
            raise ValueError(f"no agent here works on a task {key!r}")
        env = envelope_from_dict(item["envelope"])
        self.task = gateway.inbound(env, now=time.time())
        if isinstance(self.task, GateDecision):
            raise ValueError(self.task.reason)
        if item.get("clean") is True and not env.root.is_tainted:
            # its peer showed the gateway whose it is; this process saw no card
            self.task = dataclasses.replace(self.task, verdict=dataclasses.replace(self.task.verdict, root=env.root))
        self.look()

    def look(self) -> bool:
        """Take over how long it stands; True: it was cancelled."""
        until = lease_until(self.inbox.lease(self.key))
        if until is not None:
            self.gateway.stands_until(self.task, until)
        return self.key in self.inbox.cancelled()


def lease_until(path: Path | str) -> float | None:
    """Until when the task whose lease is kept at ``path`` stands: None when it
    has none, 0 when that cannot be read."""
    try:
        return float(json.loads(Path(path).read_text(encoding="utf-8"))["until"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0

def _away(exc: Exception) -> bool:
    """Whether a peer was not reached, and not: it refused."""
    cause = exc.__cause__
    return bool(getattr(exc, "away", False)) or (
        isinstance(cause, OSError | http.client.HTTPException) and not isinstance(cause, urllib.error.HTTPError))


def ask(gateway: Any, peer: str, url: str, *, from_lane: str, lane: str,  # noqa: ANN401
        text: str, wait_s: float, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep, poll_s: float = POLL_S,
        card: dict | None = None, part_of: Part | None = None,
        ended: Callable[[], bool] = lambda: False, root: Any = None) -> dict:  # noqa: ANN401
    """Send ``text`` to ``peer``'s ``lane`` and wait up to ``wait_s`` for its
    result. A wait that runs out fences the task on our side. ``card``
    (:func:`card_of`) is shown to the peer, so it knows whose we are.
    ``part_of``: the task here this is a part of; it ends with that one.
    ``ended``: whether whoever asks wants it no more. ``root``: where
    ``text`` came from (a CausalRoot); None: it is this operator's own word."""
    from axor_core.federation.peer_http import PeerRefused
    from axor_core.taint.causal_root import CausalRoot

    from axor_wrap import relay

    client = relay.transport(gateway, peer, url, clock=clock)
    if relay.is_one(url):
        poll_s = max(poll_s, relay.POLL_S)
    theirs = client.card()
    grant = gateway.open(peer, theirs, now=clock(), chain=theirs.get("chain") if isinstance(theirs, dict) else None)
    if card is not None and hasattr(client, "greet"):
        client.greet({k: v for k, v in card.items() if k != "chain"}, card.get("chain"))
    if part_of is None:
        task = client.submit(from_lane, lane, text, root or CausalRoot.constant())
    else:                                # what came with the task goes on with its part
        part_of.look()
        task = client.submit(from_lane, lane, text, part_of.task.verdict.root, because=part_of.task)
    deadline = clock() + wait_s
    again, heard = clock() + RENEW_S, clock()
    while True:
        if ended() or (part_of is not None and part_of.look()):
            client.cancel(task)
            return {"peer": peer, "task_id": task.task_id, "channel": grant.level,
                    "result": None, "cancelled": True}
        if clock() >= again and hasattr(client, "renew"):
            again = clock() + RENEW_S
            client.renew(task)
        try:
            got, heard = client.result(task), clock()
        except PeerRefused as exc:
            if not _away(exc) or clock() - heard > LOST_S:
                raise
            got = None                   # a network that blinks does not undo an hour's work
        if got is not None:
            body, verdict = got
            return {"peer": peer, "task_id": task.task_id, "channel": grant.level,
                    "result": body, "untrusted": verdict.root.is_tainted,
                    "evidence": list(verdict.evidence)}
        if clock() >= deadline:
            client.cancel(task)          # fenced here, and the peer stops on it
            return {"peer": peer, "task_id": task.task_id, "channel": grant.level,
                    "result": None, "timed_out": True}
        sleep(poll_s)
