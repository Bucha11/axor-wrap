"""A swarm running on your own machines (plan U1, minimal; M13).

``axor-wrap swarm signer <swarm>`` runs the client's signer on the laptop
that holds axor Keys: its own key, generated here and certified by the
operator's key from Keys, and the pump every few seconds.

``axor-wrap swarm host <swarm>`` makes this machine a host: it reports its
free slots, takes only the orders the swarm's signer signed for it, and runs
one agent per signed spawn for as long as its lease lasts. A fence or a
lapsed lease stops the agent. The agent is either the command you give
(``--agent``), started in a shell, or (``--runtimes``, plan H1–H3) the
variant's own CLI the spec names, run governed as a one-node tree. Either
way the slot's labels and its lane's focus are in the environment:

    AXOR_SWARM, AXOR_SLOT, AXOR_LANE, AXOR_VARIANT, AXOR_ATTEMPT, AXOR_FOCUS,
    and when the spec declares the variant AXOR_RUNTIME, AXOR_PROVIDER,
    AXOR_MODEL, AXOR_ACCOUNT_CLASS

A variant runs only on the seat this machine is signed in with, through the
official CLI, inside the CLI's own sandbox; API variants wait for the host's
meter proxy (H3) and are not run here yet.

Both run until interrupted. Where they keep state: ``~/.axor/swarm/<swarm>/``.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("axor.swarm")

PASS_S = 5.0
KILL_AFTER_S = 10.0           # a stopped agent's group gets SIGKILL after this


# what a host can run itself: the CLIs with a sandbox it can turn on (K1)
RUNTIMES = ("claude-code", "codex")
_LABEL_ENV = {"runtime": "AXOR_RUNTIME", "provider": "AXOR_PROVIDER", "model": "AXOR_MODEL",
              "account_class": "AXOR_ACCOUNT_CLASS"}


class CannotRun(Exception):
    """This host does not run the variant an order names."""


def state_dir(swarm: str) -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    p = home / ".axor" / "swarm" / swarm
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def _write_private(p: Path, data: dict) -> None:
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, p)


# ── the swarm as a federation peer (F1) ─────────────────────────────────────

def federation_key(swarm: str) -> str:
    """The swarm's own federation key (its peer identity), made once on this
    machine and kept beside the signer's (0600). Its public half is what peer
    swarms declare in their spec's ``peers``."""
    from axor_core.federation import org as fo

    path = state_dir(swarm) / "federation.json"
    if path.exists():
        return str(json.loads(path.read_text(encoding="utf-8"))["sk"])
    sk, _pub = fo.new_key()
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"sk": sk}, fh)
    os.replace(tmp, path)               # whole or not at all
    return sk


def swarm_card(swarm: str, documents: dict, *, endpoint: str = "",
               now: int | None = None) -> dict:
    """The swarm's signed card: its spec in force as the attested config
    hash, its entry lanes (those some peer may send tasks into)."""
    from importlib.metadata import version

    from axor_core.federation import swarm_card as sc
    from axor_core.kernel import org as ko

    spec = (documents.get("spec") or {}).get("doc", {}).get("body")
    if not spec:
        raise ValueError(f"swarm {swarm} has no spec in force: nothing to attest")
    entry = sorted({lane for p in (spec.get("peers") or {}).values()
                    for lane in p.get("receive_lanes", [])})
    return sc.card(swarm, federation_key(swarm), kernel_version=version("axor-core"),
                   spec_digest=ko.digest(spec), now=int(time.time()) if now is None else now,
                   entry_points={lane: {"type": "string"} for lane in entry},
                   endpoint=endpoint)


# ── the signer ───────────────────────────────────────────────────────────────

def signer_identity(keys: dict, swarm: str, *, now: int | None = None) -> tuple[str, list]:
    """This machine's signer key for the swarm and its chain, made once:
    the key here, its certificate from the operator's key (axor Keys on
    this same laptop), renewed when less than a week is left."""
    from axor_core.federation import org as fo

    now = int(time.time()) if now is None else now
    p = state_dir(swarm) / "signer.json"
    try:
        held = json.loads(p.read_text(encoding="utf-8"))
        if min(c["body"]["not_after"] for c in held["chain"]) - now > 7 * 86_400 and \
                held["chain"][:2] == [keys["certs"]["admin"], keys["certs"]["operator"]]:
            return held["sk"], held["chain"]
    except (OSError, ValueError, KeyError, IndexError):
        pass
    sk, pk = fo.new_key()
    cert = fo.sign(fo.cert_body(
        keys["org"], f"signer-{swarm}-{now}", f"{swarm}-signer", pk, "service",
        issuer_id=keys["operator"], issuer_serial=keys["certs"]["operator"]["body"]["serial"],
        not_before=now - 60,
        not_after=now + 90 * 86_400, service_kind="signer"), keys["sk"]["operator"])
    chain = [keys["certs"]["admin"], keys["certs"]["operator"], cert]
    _write_private(p, {"sk": sk, "chain": chain})
    return sk, chain


def make_signer(keys: dict, swarm: str, hosts: dict, *, repo: str,
                main_sha: Callable[[], str]) -> Any:  # noqa: ANN401
    from axor_wrap.agents.signed import OrgTrust
    from axor_wrap.agents.swarm_signer import SwarmSigner
    from axor_wrap.keys import namespace

    trust = OrgTrust(keys["pinned"])
    trust.ingest({"root": [keys["genesis"]], "certs": [[keys["certs"]["admin"],
                                                         keys["certs"]["operator"]]]})
    sk, chain = signer_identity(keys, swarm)
    d = state_dir(swarm)
    return SwarmSigner(trust, swarm, namespace(keys, swarm), signer_sk=sk, signer_chain=chain,
                       repo=repo, hosts=hosts, main_sha=main_sha,
                       log_path=d / "signer.log", state_path=d / "signer-state.json")


def git_main(checkout: Path | None) -> Callable[[], str]:
    def main_sha() -> str:
        if checkout is None:
            return ""
        out = subprocess.run(["git", "-C", str(checkout), "rev-parse", "refs/heads/main"],
                             capture_output=True, text=True, check=False)
        return out.stdout.strip()
    return main_sha


def run_signer(signer: Any, call: Callable, *, once: bool = False) -> None:  # noqa: ANN401
    from axor_wrap.agents.swarm_pump import pump

    def get(p: str) -> Any:  # noqa: ANN401
        return call("GET", p, None)

    def post(p: str, body: dict) -> Any:  # noqa: ANN401
        return call("POST", p, body)

    while True:
        try:
            n = pump(signer, get, post)
            if n:
                log.info("answered %d orders", n)
        except Exception as exc:  # noqa: BLE001 - the plane away is not the end
            log.warning("pass failed: %s", exc)
        if once:
            return
        time.sleep(PASS_S)


# ── a host ───────────────────────────────────────────────────────────────────

PROGRAM_COMMANDS = "program-commands-{}.json"       # one per program, by its id
_NOT_TAKEN = frozenset({"stop", "pause", "drain", "quarantine"})   # no new program work
_STOPS = frozenset({"stop", "pause", "quarantine"})                 # running work stops


def _program_labels(peer: Any) -> dict:  # noqa: ANN401
    """A program gateway's task names its program, member and workstream (PG8)."""
    name = str(peer[1].get("peer", "")) if peer is not None else ""
    if not name.startswith("program-"):
        return {}
    try:
        task = json.loads(peer[1]["text"])
    except (ValueError, TypeError, KeyError):
        return {}
    if not isinstance(task, dict):
        return {}
    if task.get("program") != name[len("program-"):]:
        return {}                        # a program's gateway speaks for its own program only
    return {k: str(task[k]) for k in ("program", "member", "workstream")
            if isinstance(task.get(k), str) and task[k]}


@dataclass
class _Agent:
    attempt: int
    until: float
    proc: Any
    labels: dict = field(default_factory=dict)
    peer_task: str = ""          # the inbox key of a peer's task it works on (F2)


class SwarmHost:
    """One pass at a time (:meth:`step`): verify, start, renew, stop, report.

    ``start(env)`` starts an agent and returns a handle with ``poll()`` and
    ``terminate()`` (a Popen in real use)."""

    def __init__(self, trust: Any, swarm: str, name: str, pool: str, slots: int,  # noqa: ANN401
                 call: Callable, start: Callable[[dict], Any],
                 clock: Callable[[], float] = time.time,
                 cursor_path: Path | None = None, inbox: Any = None,  # noqa: ANN401
                 workdir: Path | None = None) -> None:
        self.trust, self.swarm, self.name, self.pool, self.slots = trust, swarm, name, pool, slots
        # peers' tasks the gateway here took into this swarm's lanes (F2)
        self.inbox, self.workdir = inbox, workdir
        if inbox is not None:
            inbox.release_taken()     # what a host before this one left half done
        self.call, self.start, self.clock = call, start, clock
        self.cursor_path = cursor_path
        self.cursor = 0
        self.agents: dict[str, _Agent] = {}
        self.focus: dict[str, str] = {}
        self._dying: list[tuple[Any, float]] = []
        if cursor_path is not None:
            try:
                held = json.loads(cursor_path.read_text())
                self.cursor = int(held["after"])
                # agents a host that died left behind: their leases are not
                # kept by anyone, and the plane will respawn their slots
                for pgid in held.get("groups", []):
                    if _ours(int(pgid)):
                        _killpg(int(pgid), signal.SIGKILL)
            except (OSError, ValueError, KeyError, TypeError):
                pass

    def _verify(self, env: Any) -> dict | None:  # noqa: ANN401
        """The order's body, when the swarm's signer signed it for this host."""
        from axor_core.kernel import org as ko

        from axor_wrap.agents.signed import _fo_verify

        try:
            doc, chain = env["doc"], env["chain"]
            body = doc["body"]
        except (TypeError, KeyError):
            return None
        now = int(self.clock())
        root = self.trust.root(now)
        if isinstance(root, ko.Refusal):
            log.warning("no org root: %s", root.reason)
            return None
        got = ko.chain_valid(root, chain, doc, now, self.trust.state["crl"], _fo_verify)
        if isinstance(got, ko.Refusal):
            log.warning("an order does not hold: %s", got.reason)
            return None
        if got.role != "service:signer" or body.get("swarm") != self.swarm or \
                body.get("host") != self.name:
            log.warning("an order not from this swarm's signer, or not for this host")
            return None
        return body

    # ── program work (PG7): the owner's commands, verified by `swarm join` ──

    def _program_commands(self) -> list[dict]:
        out: list[dict] = []
        for path in state_dir(self.swarm).glob(PROGRAM_COMMANDS.format("*")):
            try:
                got = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(got, list):
                out += [c for c in got if isinstance(c, dict)]
        return out

    def _program_held(self, labels: dict) -> set[str]:
        """The owner's commands holding this program agent: only program work."""
        from axor_core.kernel import swarm as sw

        if not labels.get("program"):
            return set()
        return {str(c.get("action")) for c in self._program_commands()
                if c.get("program") == labels["program"] and
                isinstance(c.get("selector"), dict) and sw.matches(c["selector"], labels)}

    def _stop(self, slot: str, why: str) -> None:
        a = self.agents.pop(slot, None)
        if a is not None:
            log.info("stopping %s (attempt %d): %s", slot, a.attempt, why)
            self._end(a.proc)
            if a.peer_task and self.inbox is not None:
                self.inbox.release(a.peer_task)     # another slot may take it

    def _end(self, proc: Any) -> None:  # noqa: ANN401
        """The whole group, whatever its leader did: SIGTERM now, SIGKILL soon."""
        proc.terminate()
        self._dying.append((proc, self.clock() + KILL_AFTER_S))

    def reap(self) -> None:
        now = self.clock()
        for proc, at in list(self._dying):
            if now >= at:
                proc.kill()
                self._dying.remove((proc, at))

    def _save(self) -> None:
        if self.cursor_path is not None:
            groups = [a.proc.pid for a in self.agents.values() if getattr(a.proc, "pid", None)]
            _write_private(self.cursor_path, {"after": self.cursor, "groups": groups})

    def _documents(self) -> None:
        docs = self.call("GET", f"/v1/swarms/{self.swarm}/documents", None)
        if isinstance(docs.get("org"), dict):
            try:
                self.trust.ingest(docs["org"])
            except Exception:  # noqa: BLE001 - the plane's input never stops a pass
                log.exception("the org's word from the plane could not be taken")
        try:
            lanes = docs["spec"]["doc"]["body"]["lanes"]
            self.focus = {k: str(v.get("focus", "")) for k, v in lanes.items()}
        except (TypeError, KeyError, AttributeError):
            pass

    def step(self) -> None:
        base = f"/v1/swarms/{self.swarm}"
        self._documents()
        got = self.call("GET", f"{base}/hosts/{self.name}/orders?after={self.cursor}", None)
        for item in got.get("orders") or []:
            self.cursor = max(self.cursor, int(item.get("pub", 0)))
            if item.get("kind") == "fence":
                f = item.get("fence") or {}
                a = self.agents.get(str(f.get("slot")))
                if a is not None and a.attempt == f.get("attempt"):
                    self._stop(str(f.get("slot")), "fenced")
                continue
            body = self._verify(item.get("signed"))
            if body is None:
                continue
            slot, attempt = str(body.get("slot")), body.get("attempt")
            if body["kind"] == "spawn_order":
                held = self.agents.get(slot)
                if held is not None and held.attempt >= attempt:
                    continue
                if held is not None:
                    self._stop(slot, "a newer attempt")
                if len(self.agents) >= self.slots:
                    log.warning("no free slot for %s", slot)
                    continue
                labels = body.get("labels") or {}
                env = {"AXOR_SWARM": self.swarm, "AXOR_SLOT": slot,
                       "AXOR_LANE": str(body.get("lane")), "AXOR_VARIANT": str(body.get("variant")),
                       "AXOR_ATTEMPT": str(attempt),
                       "AXOR_FOCUS": self.focus.get(str(body.get("lane")), ""),
                       **{v: str(labels[k]) for k, v in _LABEL_ENV.items() if labels.get(k)}}
                egress = body.get("egress")
                if isinstance(egress, list) and egress:
                    env["AXOR_EGRESS"] = ",".join(str(h) for h in egress)
                peer, skipped = None, frozenset()
                while self.inbox is not None:
                    peer = self.inbox.take(env["AXOR_LANE"], slot, skipped)
                    held = self._program_held({**labels, **_program_labels(peer)}) & _NOT_TAKEN
                    if peer is None or not held:
                        break
                    # the program's owner holds this work: it waits, the next is taken
                    log.info("program work %s held (%s)", peer[0], ", ".join(sorted(held)))
                    self.inbox.release(peer[0])
                    skipped, peer = skipped | {peer[0]}, None
                labels = {**labels, **_program_labels(peer)}
                if peer is not None:
                    # a peer's task: its text is the focus, and it is from outside
                    env.update({"AXOR_FOCUS": peer[1]["text"],
                                "AXOR_TASK_FROM": f"peer:{peer[1]['peer']}"})
                try:
                    until = float(body["not_after"])
                    proc = self.start(env)
                except CannotRun as exc:
                    log.warning("not starting %s: %s", slot, exc)
                    if peer is not None:
                        self.inbox.release(peer[0])
                    continue
                except BaseException:
                    if peer is not None:
                        self.inbox.release(peer[0])
                    raise
                self.agents[slot] = _Agent(attempt, until, proc, labels,
                                           peer[0] if peer is not None else "")
                self._save()
                log.info("started %s (attempt %s)", slot, attempt)
            elif body["kind"] == "lease_order":
                a = self.agents.get(slot)
                if a is not None and a.attempt == attempt:
                    a.until = max(a.until, float(body.get("until", 0)))
        now = self.clock()
        for slot, a in list(self.agents.items()):
            held = self._program_held(a.labels) & _STOPS
            if a.proc.poll() is None and held:
                self._stop(slot, f"the program's owner: {', '.join(sorted(held))}")
            elif a.proc.poll() is None and now > a.until:
                self._stop(slot, "its lease lapsed")
            elif a.proc.poll() is not None:
                log.info("%s exited (%s)", slot, a.proc.poll())
                self.agents.pop(slot)
                if a.peer_task and self.inbox is not None:
                    from axor_wrap.agents.swarm_gateway import checkout_result
                    self.inbox.finish(a.peer_task, checkout_result(
                        self.workdir or Path.cwd(), a.proc.poll()))
                self._end(a.proc)              # what it started goes with it
        self.reap()
        self._save()
        self.call("POST", f"{base}/hosts/{self.name}/report", {
            "pool": self.pool, "free": max(0, self.slots - len(self.agents)), "gate": False,
            "slots": {s: {"attempt": a.attempt} for s, a in self.agents.items()}})

    def stop_all(self) -> None:
        for slot in list(self.agents):
            self._stop(slot, "the host is stopping")
        for proc, _at in self._dying:
            proc.kill()
        self._dying.clear()
        self._save()


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def _ours(pgid: int) -> bool:
    """Still an agent this host started, not a process that reused its id
    since (a reboot): its environment names a swarm slot."""
    try:
        return b"AXOR_SLOT=" in Path(f"/proc/{pgid}/environ").read_bytes()
    except OSError:
        return False


class _Group:
    """An agent's shell and everything it started: stopped together."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.pid = proc.pid           # its own session: the group's id

    def poll(self) -> int | None:
        return self.proc.poll()

    def terminate(self) -> None:
        _killpg(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        _killpg(self.pid, signal.SIGKILL)
        self.proc.poll()


def shell_agent(command: str, workdir: Path) -> Callable[[dict], Any]:
    def start(env: dict) -> Any:  # noqa: ANN401
        return _Group(subprocess.Popen(command, shell=True, cwd=workdir,  # noqa: S602 - the operator's own command
                                       env={**os.environ, **env}, start_new_session=True))
    return start


def variant_agent(runtimes: tuple[str, ...], workdir: Path) -> Callable[[dict], Any]:
    """Run the variant the order names: its CLI, on this machine's own
    sign-in, governed by the axor hooks and inside the CLI's sandbox."""
    def start(env: dict) -> Any:  # noqa: ANN401
        runtime = env.get("AXOR_RUNTIME", "")
        if not runtime:
            raise CannotRun("the spec names no runtime for this variant; give the host --agent")
        if env.get("AXOR_ACCOUNT_CLASS") == "api":
            raise CannotRun("API variants need the host's meter proxy, not here yet")
        if runtime not in runtimes:
            raise CannotRun(f"{runtime} is not signed in on this host (--runtimes)")
        # -P keeps the workdir's own packages off the path; this package's
        # parent goes on it, as for the sidecar (client._start_sidecar)
        package_parent = str(Path(__file__).resolve().parents[2])
        path = os.pathsep.join(p for p in (package_parent, os.environ.get("PYTHONPATH", "")) if p)
        return _Group(subprocess.Popen(
            [sys.executable, "-P", "-m", "axor_wrap.agents.swarm_run", "agent"], cwd=workdir,
            env={**os.environ, **env, "AXOR_SANDBOX": "1", "PYTHONPATH": path},
            start_new_session=True))
    return start


def _agent_main(workdir: str) -> int:
    """One slot's agent: its variant's CLI as a one-node tree, so the
    workspace sidecar and the hooks govern it as any tree node."""
    import asyncio

    from axor_wrap.agents.tree import NodeSpec, TreeSpec, run_tree

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # a fence: clean up, then go
    runtime = os.environ["AXOR_RUNTIME"]
    if runtime not in RUNTIMES:
        return 2
    spec = TreeSpec(task=os.environ.get("AXOR_FOCUS") or "Work on the lane's focus.",
                    nodes=[NodeSpec(name=os.environ.get("AXOR_SLOT", "agent"), agent=runtime,
                                    model=os.environ.get("AXOR_MODEL", ""),
                                    timeout=float(10**7))])
    run = asyncio.run(run_tree(spec, workdir))
    print(json.dumps(run.report, ensure_ascii=False))
    return 0 if run.report.get("status") == "done" else 1


def run_host(host: SwarmHost) -> None:
    def bye(*_: Any) -> None:  # noqa: ANN401
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGHUP, bye)            # a closed terminal stops its agents too
    try:
        while True:
            try:
                host.step()
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - the plane away is not the end
                log.warning("pass failed: %s", exc)
                now = host.clock()
                for slot, a in list(host.agents.items()):
                    if now > a.until:
                        host._stop(slot, "its lease lapsed")
                host.reap()
            time.sleep(PASS_S)
    except KeyboardInterrupt:
        host.stop_all()


if __name__ == "__main__" and sys.argv[1:] == ["agent"]:
    raise SystemExit(_agent_main(os.getcwd()))
