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
import json
import logging
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private

log = logging.getLogger(__name__)
POLL_S = 2.0


def make_gateway(swarm: str, body: dict) -> Any:  # noqa: ANN401
    """``body``: the swarm's spec as OrgTrust.spec verified it: it says who the peers are."""
    from axor_core.federation.swarm_gateway import SwarmGateway
    from axor_core.kernel import swarm as sw

    from axor_wrap.agents.swarm_run import federation_key

    spec = sw.parse_signed_spec(body)
    if isinstance(spec, sw.Refusal):
        raise ValueError(f"the swarm's spec does not hold: {spec.reason}")
    if spec.swarm != swarm:
        raise ValueError(f"the spec is for swarm {spec.swarm!r}")
    return SwarmGateway(spec, federation_key(swarm))


# ── the inbox: tasks from peers, shared by the gateway and the hosts here ────

class Inbox:
    """``{key: {peer, lane, text, status, slot, result}}`` in one file, under
    a lock: pending → taken (a slot's agent works on it) → done → reported."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a+") as lock:
            try:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            except ImportError:      # Windows: one gateway and one host, best effort
                pass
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

    def add(self, key: str, peer: str, lane: str, text: str,
            envelope: dict | None = None) -> None:
        with self._held() as items:
            items.setdefault(key, {"peer": peer, "lane": lane, "text": text,
                                   "envelope": envelope,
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
                 card: dict | None = None, held: Callable[[dict], str] | None = None) -> None:
        from axor_core.federation.peer_http import PeerTaskServer

        self.gateway, self.inbox = gateway, inbox
        self.held, self._waits = held, {}        # why a result stays here (held_back), as said last
        self.tasks: dict[str, Any] = {}
        self.server = PeerTaskServer(gateway, self._take, host=host, port=port, card=card)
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
        from axor_core.federation.peer_http import PeerRefused

        try:
            self.server.finish(task, result, task.verdict.root)
        except PeerRefused as exc:
            log.warning("a result for %s could not go back: %s", key, exc)

    def _take(self, task: Any) -> None:  # noqa: ANN401
        key = task_key(task)
        self.tasks[key] = task
        self.inbox.add(key, task.peer, task.lane, str(task.text),
                       self.server.envelope(task))
        log.info("a task from %s for lane %s (%s)", task.peer, task.lane, task.verdict.level)

    def step(self) -> None:
        """Report what the agents here finished to the peers that asked."""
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
            self._answer(key, task, result)
            self.inbox.reported(key)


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

def ask(gateway: Any, peer: str, url: str, *, from_lane: str, lane: str,  # noqa: ANN401
        text: str, wait_s: float, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep, poll_s: float = POLL_S) -> dict:
    """Send ``text`` to ``peer``'s ``lane`` and wait up to ``wait_s`` for its
    result. A wait that runs out fences the task on our side."""
    from axor_core.federation.peer_http import HttpPeerTransport
    from axor_core.taint.causal_root import CausalRoot

    client = HttpPeerTransport(gateway, peer, url, clock=clock)
    grant = gateway.open(peer, client.card(), now=clock())
    task = client.submit(from_lane, lane, text, CausalRoot.constant())
    deadline = clock() + wait_s
    while True:
        got = client.result(task)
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
