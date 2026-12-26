"""A swarm on this machine running a program of its own, in one process.

A single swarm is a program of one member (the operator): the program's
gateway hands its workstreams to the swarm as tasks, another agent reviews
each head, the program gate trains them into ``program/<id>``, and
``program finish`` opens the PR. Here all of it runs together — the swarm's
signer, its gateway, the program's gateway and the host — talking over
loopback, the swarm joined to the program without a loop of its own. It is
what the console's Start runs on the machine (a ``program_run`` job), and
``axor-wrap program run``.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
REJOIN_S = 600.0
POLL_S = 5.0                  # its one member is in this process: asked often


class Solo:
    """The parts, built and joined; :meth:`run` runs them until stopped."""

    def __init__(self, keys: dict, program: str, swarm: str, *, call: Callable,
                 checkout: Path, check: list[str], start: Callable[[dict], Any],
                 slots: int = 4, host: str = "local",
                 branch_from: str = "") -> None:
        from axor_core.kernel import swarm as sw

        from axor_wrap.agents import base_branch, swarm_run
        from axor_wrap.agents import program_run as pr
        from axor_wrap.agents import swarm_gateway as sg
        from axor_wrap.agents.signed import OrgTrust
        from axor_wrap.agents.swarm_signer import HostInfo

        self.keys, self.program, self.swarm, self.call = keys, program, swarm, call
        docs = call("GET", f"/v1/swarms/{swarm}/documents", None)
        trust = OrgTrust(keys["pinned"])
        trust.ingest({"root": [keys["genesis"]]})
        body = trust.spec(swarm, docs, owner=keys["operator"])
        spec = sw.parse_signed_spec(body)
        if isinstance(spec, sw.Refusal):
            raise ValueError(f"swarm {swarm} has no spec in force: {spec.reason}")
        self._began = trust.in_force(swarm, docs, body, now=int(time.time()))
        if not (spec.peers.get(f"program-{program}") or {}).get("receive_lanes"):
            raise ValueError(f"swarm {swarm}'s spec does not take program {program}'s tasks: "
                             f"sign it with the peer program-{program} and its lanes")
        base = base_branch.look(checkout, branch_from).ref      # as it is now, at every start
        self.service = pr.gateway_service(keys, program, checkout, check, branch_from=base)
        self.gateway = sg.GatewayService(
            sg.make_gateway(swarm, body), sg.inbox_for(swarm), host="127.0.0.1", port=0,
            card=lambda: swarm_run.swarm_card(swarm, docs, endpoint=self.gateway.server.url),
            held=lambda item: sg.held_back(self.in_force(), item, merges=False))
        self.signer = swarm_run.make_signer(
            keys, swarm, {host: HostInfo(spec.pools[0])},
            repo=self.service.pgw.program.repo, main_sha=swarm_run.git_main(checkout, base))
        self.host = swarm_run.SwarmHost(
            trust, swarm, host, spec.pools[0], slots, call, start,
            cursor_path=swarm_run.state_dir(swarm) / f"host-{host}.json",
            inbox=sg.inbox_for(swarm), workdir=checkout, owner=keys["operator"])
        if self.host.cleared:                        # one program at a time runs here: this is all there was
            self.signer.ended(host)
        self.signer.meter = self.host.meter          # its limits hold without the plane's word too
        self.service.swarm_holds = self._holds       # the merges are made here: asked before each
        self.peer = spec.peers[f"program-{program}"]
        self.docs = docs

    def in_force(self) -> Any:  # noqa: ANN401
        """The spec with its commands, as the signer holds it; until it has
        taken one, as it was when this began."""
        return self.signer.effective or self._began

    def _holds(self, digest: str) -> tuple[str, dict]:
        """Why the swarm keeps a head out of the program now, and its agent's labels."""
        from axor_wrap.agents.swarm_gateway import held_back

        labels = self.gateway.inbox.labels(digest)
        why = held_back(self.in_force(), {"labels": labels, "peer": f"program-{self.program}"})
        return why, labels

    def own(self) -> None:
        """The program's tasks are the owner's own when nobody else ever was a
        member of this work (asked once its state is loaded), and its gateway's
        key is this machine's."""
        from axor_core.federation import org as fo

        from axor_wrap.agents.swarm_run import federation_key

        name = f"program-{self.program}"
        mine = self.peer.get("public_key") == fo.public_of(federation_key(name))
        self.host.own_peer = name if mine and len(self.service.known) == 1 else ""

    def join(self) -> None:
        """The swarm joins its own program (again after a restart: idempotent)."""
        from axor_wrap.agents import program_run as pr

        code, got = self.service.join(pr.join_request(
            self.keys, self.swarm, self.docs, endpoint=self.gateway.server.url))
        if code != 200:
            raise ValueError("the swarm could not join its program: "
                             + "; ".join(got.get("refused") or [str(got)]))

    def _keep(self, stop: threading.Event) -> None:
        from axor_wrap.agents import program_run as pr

        while not stop.wait(60.0):
            try:
                pr.pull_commands(self.keys, self.swarm, self.service.url)
            except Exception:  # noqa: BLE001 - the swarm stays in
                log.exception("the program's commands")
            if time.time() - self._joined >= REJOIN_S:
                try:
                    self.join()
                    self._joined = time.time()
                except Exception:  # noqa: BLE001
                    log.exception("joining again")

    def run(self) -> None:
        from axor_wrap.agents import program_run as pr
        from axor_wrap.agents import swarm_gateway as sg
        from axor_wrap.agents import swarm_run

        for member in self.service.load():
            log.info("%s joins again", member)
        self.own()
        if self.service.renewed:
            self.gateway.inbox.drop_waiting()
        stop = threading.Event()
        threads = [
            lambda: swarm_run.run_signer(self.signer, self.call),
            lambda: sg.run_gateway(self.gateway),
            # after the join: what it kept names this gateway's earlier address
            lambda: pr.run_program(self.service, post=lambda report: self.call(
                "POST", f"/v1/programs/{self.program}/report", report), poll_s=POLL_S),
        ]
        self.join()
        for target in threads:
            threading.Thread(target=target, daemon=True).start()
        self._joined = time.time()
        threading.Thread(target=self._keep, args=(stop,), daemon=True).start()
        log.info("program %s runs on swarm %s", self.program, self.swarm)
        try:
            swarm_run.run_host(self.host)          # until stopped (SIGTERM, Ctrl-C)
        finally:
            stop.set()
