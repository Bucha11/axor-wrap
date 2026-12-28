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

On a program's task AXOR_FOCUS is the task in words and AXOR_TASK the task
itself (JSON); what the agent leaves uncommitted in its workstream's paths is
committed by the host when it ends.

A variant runs only on the seat this machine is signed in with, through the
official CLI, inside the CLI's own sandbox; API variants wait for the host's
meter proxy (H3) and are not run here yet.

Both run until interrupted. Where they keep state: ``~/.axor/swarm/<swarm>/``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.agents import base_branch, exchange, lead_files, live, open_prs, proc_groups, safe_git, usage
from axor_wrap.agents.events import OWN_PROGRAM
from axor_wrap.agents.factory import OURS_ALL, OUTSIDE_ALL
from axor_wrap.agents.operator_keys import MachinePolicy
from axor_wrap.windows import read_list, write_private

log = logging.getLogger("axor.swarm")

PASS_S = 5.0
KILL_AFTER_S = 10.0           # a stopped agent's group gets SIGKILL after this


# what a host can run itself: the CLIs with a sandbox it can turn on (K1)
RUNTIMES = ("claude-code", "codex")
LED = "lead@"                   # the template of a slot that runs a lead and its agents (agents/lead_run)
RUN_MAX_S = 3 * 3600.0          # an agent CLI still at one task then hangs: its attempt failed
_LABEL_ENV = {"runtime": "AXOR_RUNTIME", "provider": "AXOR_PROVIDER", "model": "AXOR_MODEL",
              "account_class": "AXOR_ACCOUNT_CLASS"}


# what running a project's code leaves behind, in a repository that ignores none of it
_LEAVINGS = ("__pycache__/", "*.py[co]", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/",
             ".coverage", "node_modules/", ".DS_Store")


class CannotRun(Exception):
    """This host does not run the variant an order names."""


def only_one(program: str) -> Any:  # noqa: ANN401
    """The lock of the one process that runs ``program`` on this machine: an
    open file to keep, None when another holds it. The system lets it go with
    the process, however it ends."""
    fh = open(state_dir(f"program-{program}") / "run.lock", "a+b")  # noqa: SIM115
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    write_private(state_dir(f"program-{program}") / "run.pid", {"pid": os.getpid()})
    return fh


def end_other(program: str, *, wait_s: float = 30.0) -> bool:
    """End the process that runs ``program`` here and is no child of this one: a
    daemon that was killed left it, and nobody could stop it. Its state is kept
    as it goes, so the next one goes on. Whether there was one."""
    held = only_one(program)
    if held is not None:
        held.close()
        return False
    try:
        pid = int(json.loads((state_dir(f"program-{program}") / "run.pid").read_text())["pid"])
        log.warning("program %s runs in process %d of an earlier daemon: ended", program, pid)
        os.kill(pid, signal.SIGTERM)
        until = time.monotonic() + wait_s
        while time.monotonic() < until:
            held = only_one(program)
            if held is not None:
                held.close()
                return True
            time.sleep(0.2)
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("program %s: the process that runs it was not ended: %s", program, exc)
    return True


def state_dir(swarm: str) -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    p = home / ".axor" / "swarm" / swarm
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p



# ── the swarm as a federation peer (F1) ─────────────────────────────────────

def federation_key(swarm: str) -> str:
    """The swarm's own federation key (its peer identity), made once on this
    machine and kept beside the signer's (0600). Its public half is what peer
    swarms declare in their spec's ``peers``."""
    from axor_core.federation import org as fo

    from axor_wrap.agents.signed import _locked

    path = state_dir(swarm) / "federation.json"
    if not path.exists():
        with _locked(path):              # processes that need it at once get the same one
            if not path.exists():
                write_private(path, {"sk": fo.new_key()[0]})
    return str(json.loads(path.read_text(encoding="utf-8"))["sk"])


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
    write_private(p, {"sk": sk, "chain": chain})
    return sk, chain


SIGNER_STATE = "signer-state.json"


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
    return SwarmSigner(trust, swarm, namespace(keys, swarm), signer_sk=sk,
                       signer_chain=chain, repo=repo, hosts=hosts, main_sha=main_sha,
                       log_path=d / "signer.log", state_path=d / SIGNER_STATE,
                       # the admin's own laptop: its ceiling holds without the plane serving it
                       own_ceiling=keys.get("ceiling"))


def git_main(checkout: Path | None, base: str = "") -> Callable[[], str]:
    """Where the branch merges go onto is now (``base``; "": the default one).
    "" when the remote does not say: what it said before may be long past."""
    def main_sha() -> str:
        if checkout is None:
            return ""
        try:
            got = base_branch.look(checkout, base)
        except ValueError as exc:
            log.warning("%s", exc)
            return ""
        return safe_git.run(checkout, "rev-parse", f"{got.ref}^{{commit}}").stdout.strip() if got.now else ""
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


def git_in(tree: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess:  # noqa: ANN401
    """git in an agent's worktree, as its owner (agents/safe_git)."""
    who = [] if safe_git.run(tree, "var", "GIT_AUTHOR_IDENT", agents=True).returncode == 0 else \
        ["-c", "user.name=axor swarm", "-c", "user.email=swarm@axor.invalid"]
    return safe_git.run(tree, *who, *args, agents=True, **kw)


def commit_work(tree: Path, task: dict, base_sha: str) -> None:
    """What the agent left uncommitted in its workstream's paths becomes a
    commit: its CLI's sandbox may keep it from the repository's ``.git``.
    Files outside those paths (a tool's leavings) are left out, but for
    one its commits already changed: taking that back counts."""
    from axor_core.kernel.program_gate import matches

    paths = task.get("paths")
    if not isinstance(paths, list):
        return

    def git(*args: str, **kw: Any) -> subprocess.CompletedProcess:  # noqa: ANN401
        return git_in(tree, *args, **kw)

    git("reset", "-q")                       # only what is chosen here goes in
    since = git("merge-base", f"refs/heads/{live.branch_of(task)}", "HEAD").stdout.strip() or base_sha
    touched = set(git("diff", "--no-renames", "--name-only", "-z", since,
                      "HEAD").stdout.split("\0")) if since else set()
    listed = git("ls-files", "-z", "-m", "-o", "-d", "--exclude-standard",
                 *(f"--exclude={x}" for x in _LEAVINGS)).stdout
    inside = safe_git.nested(tree)           # a repository in it is no work of its own
    mine = sorted({f for f in listed.split("\0")
                   if f and f.rstrip("/") not in inside and (f in touched or matches(f, [str(p) for p in paths]))})
    if mine:
        git("--literal-pathspecs", "add", "-A", "--pathspec-from-file=-",
            "--pathspec-file-nul", input="\0".join(mine))
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    title = " ".join(str(task.get("feature") or "").split())[:60]
    done = git("commit", "-q", "-m", f"{task.get('workstream')}: {title}")
    if done.returncode:
        log.warning("its work could not be committed: %s", done.stderr.strip()[:300])


@dataclass
class _Agent:
    attempt: int
    until: float
    proc: Any
    labels: dict = field(default_factory=dict)
    peer_task: str = ""          # the inbox key of a peer's task it works on (F2)
    tree: Path | None = None     # its own worktree of the host's checkout
    env: dict = field(default_factory=dict)          # the slot's own, from its order
    base_labels: dict = field(default_factory=dict)  # the order's labels, no task's
    base_sha: str = ""           # where its worktree started
    task: dict = field(default_factory=dict)         # the program's task it works on
    result: Path | None = None   # where its run says more than its exit code
    # what the runs of this attempt took so far, and what the one at work did of it
    turns: int = 0
    tokens: int = 0
    run: tuple[int, int] = (0, 0)
    counted: float = 0.0         # when it was looked at last
    agents: int = 1              # at work in its slot: a lead for another computer's lead has some of its own
    used: Path | None = None     # where a run tells it: one in the host's own checkout, one of a lead's tree
    waits: str = ""              # why it begins nothing new, as said last


class SwarmHost:
    """One pass at a time (:meth:`step`): verify, start, renew, stop, report.

    ``start(env)`` starts an agent and returns a handle with ``poll()`` and
    ``terminate()`` (a Popen in real use)."""
    # what this computer runs for a colleague's lead, whose lanes say which: runtime -> its
    # owner's model for it (lead_files.runs_here); None: what the spec says
    here: dict[str, str] | None = None


    def __init__(self, trust: Any, swarm: str, name: str, pool: str, slots: int,  # noqa: ANN401
                 call: Callable, start: Callable[[dict], Any],
                 clock: Callable[[], float] = time.time,
                 cursor_path: Path | None = None, inbox: Any = None,  # noqa: ANN401
                 workdir: Path | None = None, own_peer: str = "", owner: str = "",
                 led: Callable[[str, dict, int], tuple[str, int]] | None = None, here: dict[str, str] | None = None) -> None:
        self.here = here
        # (peer, task, agents free) -> a piece as a lead's own program here, and how many agents
        # it takes (lead_files.part); None: one agent does whatever is asked
        self.led = led
        # the operator whose swarm this is, when known; else the first one seen here
        self.owner, self._owner_ns = owner, ""
        # the gateway of the program this machine's owner signed and runs alone
        self.own_peer = own_peer
        self.trust, self.swarm, self.name, self.pool, self.slots = trust, swarm, name, pool, slots
        # peers' tasks the gateway here took into this swarm's lanes (F2)
        self.inbox, self.workdir = inbox, workdir
        if inbox is not None:
            inbox.release_taken()     # what a host before this one left half done
        self.call, self.start, self.clock = call, start, clock
        self.cursor_path = cursor_path
        self.cleared = False         # what a host before this one ran is known, and ended
        self.cursor = 0
        self.agents: dict[str, _Agent] = {}
        self.focus: dict[str, str] = {}
        self.task_lanes: set[str] = set()
        self._dying: list[tuple[Any, float]] = []
        self._fresh = True           # until the plane heard that this host started
        self._machine = MachinePolicy()
        self._hosts: list[str] = []  # what the team's policy opened when last read
        self.effective: Any = None   # the spec with its commands, under the org ceiling
        self.programs: dict[str, set[str]] = {}     # lane -> the programs that give it tasks
        self.meter = usage.Meter()   # the tokens its agents took
        self.spent: Any = None       # the plane's word on the tokens of all the swarm's hosts
        self.open_prs = open_prs.OpenPrs(workdir) if workdir is not None else None
        if cursor_path is not None:
            try:
                held = json.loads(cursor_path.read_text())
                self.cursor = int(held["after"])
                self.meter = usage.Meter(held.get("spent"))
                # agents a host that died left behind: their leases are not
                # kept by anyone, and the plane will respawn their slots
                when = held.get("started") or {}
                for pgid in held.get("groups", []):
                    if proc_groups.ours(int(pgid), str(when.get(str(pgid)) or ""), swarm):
                        log.info("ending group %s: a host before this one left it", pgid)
                        _killpg(int(pgid), signal.SIGKILL)
                self.cleared = True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if workdir is not None:
            self._recover_trees()            # once their agents are gone

    def _recover_trees(self) -> None:
        """Worktrees a host that was killed left: what their agents committed
        is kept for the next attempt (refs/axor/...), the trees go."""
        for tree in sorted(self._trees().glob("*")):
            try:
                safe_git.adopt(self.workdir, tree)
                head = self._in(tree, "rev-parse", "HEAD").stdout.strip()
            except safe_git.NotPinned as exc:
                log.warning("%s", exc)
                head = ""
            if head and self._git("rev-list", "-1", head, "--not", "--branches").stdout.strip():
                self._git("update-ref", f"refs/axor/{self.swarm}/{tree.name}", head)
            self._gone(tree)
        self._git("worktree", "prune")

    def _trees(self) -> Path:
        # not under ~/.axor: the agent's sandbox may read nothing there
        return Path(os.environ.get("HOME") or Path.home()) / ".cache" / "axor" / \
            "worktrees" / self.swarm / self.name       # another host's are its own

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
        if got.namespace != self._owner_ns:
            log.warning("an order of %s, who does not own this swarm", got.signer)
            return None
        return body

    # ── program work (PG7): the owner's commands, verified by `swarm join` ──

    def _program_commands(self) -> list[dict]:
        return [c for path in state_dir(self.swarm).glob(PROGRAM_COMMANDS.format("*"))
                for c in read_list(path) if isinstance(c, dict)]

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
            if a.proc is not None:
                self._end(a.proc)
            self._count(a)
            try:
                self._commit(a)                     # the next slot on it goes on from here
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                log.warning("%s's work could not be kept: %s", slot, exc)
            if a.peer_task and self.inbox is not None:
                self.inbox.release(a.peer_task)     # another slot may take it
            self._drop_tree(a)

    # ── each agent works in its own worktree: what it commits is its own ──

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return safe_git.run(self.workdir, *args)

    def _gone(self, tree: Path) -> None:
        """The worktree taken away, one whose ``.git`` its agent changed too."""
        if self._git("worktree", "remove", "--force", str(tree)).returncode:
            shutil.rmtree(tree, ignore_errors=True)
            self._git("worktree", "prune")
        safe_git.forget(tree)

    def _tree(self, a: _Agent, slot: str, key: str, task: dict) -> Path | None:
        """A detached worktree for one task: at the head a review names, at
        what a slot stopped on this task left, where the task of another
        computer's lead says it begins (agents/exchange, which fails when that
        is not to be had), or at the head a next attempt starts from; else its program's integration head, else the checkout's
        HEAD. An attempt's own head has the others' merged work brought in.
        None off git, or when a review's head is not here."""
        start = exchange.of(task)
        if self.workdir is None:
            if start:
                raise exchange.Failed("this host works in no repository")
            return None
        review, previous = task.get("review"), task.get("previous")
        named = review.get("head") if isinstance(review, dict) else \
            previous.get("head") if isinstance(previous, dict) else None
        program = a.labels.get("program")
        merged = f"refs/heads/program/{program}" if program else None
        mark = hashlib.sha256(key.encode()).hexdigest()[:12]
        left = None if isinstance(review, dict) else self._git(
            "for-each-ref", "--sort=-committerdate", "--count=1", "--format=%(objectname)",
            f"refs/axor/{self.swarm}/*.{mark}").stdout.strip()
        if start and not left:
            exchange.take(self.workdir, start["from"], start["head"], f"refs/axor/{self.swarm}/{mark}.given")
        sha = ""
        for want in (named,) if isinstance(review, dict) else (left, start["head"]) if start else (left, named, merged, "HEAD"):
            if isinstance(want, str) and want and not want.startswith("-"):
                sha = self._git("rev-parse", "--verify", "--quiet",
                                f"{want}^{{commit}}").stdout.strip()
                if sha:
                    break
        name = f"{slot.replace('/', '_')}.{a.attempt}.{mark}"
        tree = self._trees() / name
        if tree.exists():
            self._gone(tree)
        if not sha or self._git("worktree", "add", "--force", "--detach", str(tree),
                                sha).returncode:
            return None
        safe_git.pin(tree)                            # nobody was in it yet
        if start:                                     # the worktree holds it now
            self._git("update-ref", "-d", f"refs/axor/{self.swarm}/{mark}.given")
        a.base_sha = sha
        if not start and merged and sha in (left, named) and not isinstance(review, dict) and \
                self._git("rev-parse", "--verify", "--quiet", merged).returncode == 0 and \
                self._in(tree, "merge", "--no-edit", "-q", merged).returncode:
            self._in(tree, "merge", "--abort")
            self._in(tree, "checkout", "-q", "--detach", merged)
            a.task["previous"] = {**(previous if isinstance(previous, dict) else {}),
                                  "head": sha, "conflicts": True}
        return tree

    def _in(self, tree: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess:  # noqa: ANN401
        return git_in(tree, *args, **kw)

    def _commit(self, a: _Agent) -> None:
        if a.tree is not None:
            commit_work(a.tree, a.task, a.base_sha)

    def _finished(self, a: _Agent, code: int | None) -> dict:
        """What the run comes to: its commit, its exit code, and what it said."""
        from axor_wrap.agents.swarm_gateway import checkout_result

        self._commit(a)
        said: Any = None
        if a.result is not None:
            try:
                said = json.loads(a.result.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # its words are lost: a review that says nothing approves nothing
                said = {"verdict": "", "why": "what its run said could not be read"} \
                    if isinstance(a.task.get("review"), dict) else None
        said = {k: v for k, v in said.items() if k != "asks"} if isinstance(said, dict) else {}
        got = {**({"used": {"": a.run[1]}} if self.here is not None else {}), **{k: v for k, v in said.items() if k != exchange.PUT},
               **checkout_result(a.tree or self.workdir or Path.cwd(), code)}
        return self._to_go(a, got) if code == 0 and a.tree is not None else got

    def _to_go(self, a: _Agent, got: dict) -> dict:
        """What was made for another computer's lead, as the one commit it gets.
        The gateway sends it, once the result may leave."""
        try:
            if (start := exchange.of(a.task)) is None:
                return got
            paths = a.task.get("paths")
            sha = exchange.one_commit(a.tree, start["head"], paths if isinstance(paths, list) else [],
                                      f"{str(a.task.get('workstream'))[:60]}: done by the swarm {self.swarm}")
        except (exchange.Failed, safe_git.NotPinned) as exc:
            return {**got, "digest": "", "claim": "fail", "why": str(exc)}
        put = {"repo": str(self.workdir), "head": sha, "ref": start["made"]}
        return {**got, "digest": f"git:{sha}", **({exchange.PUT: put} if sha != start["head"] else {})}

    def _drop_tree(self, a: _Agent) -> None:
        """Its commit stays reachable (refs/axor/...), its worktree goes."""
        if a.tree is None:
            return
        head = self._in(a.tree, "rev-parse", "HEAD").stdout.strip()
        if head and head != a.base_sha:      # it committed: kept, else nothing to keep
            self._git("update-ref", f"refs/axor/{self.swarm}/{a.tree.name}", head)
        self._gone(a.tree)
        a.tree = None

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
            # those told to end too: one may not listen, and is killed only later
            procs = {p.pid: getattr(p, "started", "") for p in (
                *(a.proc for a in self.agents.values()), *(p for p, _at in self._dying)) if getattr(p, "pid", None)}
            write_private(self.cursor_path, {"after": self.cursor, "groups": list(procs), "spent": self.meter.kept(),
                                             "started": {str(pid): at for pid, at in procs.items() if at}})

    def _documents(self) -> None:
        docs = self.call("GET", f"/v1/swarms/{self.swarm}/documents", None)
        if isinstance(docs.get("org"), dict):
            try:
                self.trust.ingest(docs["org"])
            except Exception:  # noqa: BLE001 - the plane's input never stops a pass
                log.exception("the org's word from the plane could not be taken")
        # one that does not hold ends the pass: no order runs on words nobody signed
        body = self.trust.spec(self.swarm, docs, owner=self.owner, now=int(self.clock()))
        self.effective = self.trust.in_force(self.swarm, docs, body, now=int(self.clock()))
        self._owner_ns = "/".join(body["namespace"].split("/")[:2])
        if self.effective.composition is not None:       # whom its lead starts is held to it too (agents/lead_run)
            lead_files.tell(self.swarm, docs)
        self.focus = {k: str(v.get("focus", "")) for k, v in body["lanes"].items()}
        # lanes a peer (a program's gateway) gives tasks to: an agent per task
        self.task_lanes = {str(lane) for p in (body.get("peers") or {}).values()
                           for lane in (p.get("receive_lanes") or [])}
        self.programs = {lane: {name[len("program-"):] for name, p in (body.get("peers") or {}).items()
                                if name.startswith("program-") and lane in (p.get("receive_lanes") or [])}
                         for lane in self.task_lanes}

    # ── what the swarm's own limits and commands hold here ──

    def _count(self, a: _Agent) -> None:
        """What its run took since it was looked at last."""
        if a.tree is None and a.used is None:
            return
        a.counted = self.clock()
        try:
            now = usage.told(a.used) if a.used is not None else usage.of_folder(a.tree)
        except OSError as exc:
            log.warning("what an agent took could not be read: %s", exc)
            return
        turns, tokens = (max(0, x - was) for x, was in zip(now, a.run, strict=True))
        a.turns, a.tokens = a.turns + turns, a.tokens + tokens
        a.run = max(now[0], a.run[0]), max(now[1], a.run[1])
        self.meter.add(tokens, self.clock())

    def _begins_nothing(self, slot: str, a: _Agent) -> str:
        """Why the slot's next agent does not start yet ("": it may): the
        controller and the signer hold back new orders, this what a slot
        goes on to under the order it has."""
        from axor_core.kernel import swarm as sw

        if self.effective is None:
            return ""
        lane = a.env["AXOR_LANE"]
        held = sw.holds(self.effective, a.base_labels) & (
            {"stop", "pause", "drain", "quarantine"} if lane in self.task_lanes else {"stop", "pause", "drain"})
        if held:                             # a quarantined slot leaves the program's work to the others
            return f"the swarm's owner: {', '.join(sorted(held))}"
        if why := usage.spent(self.effective, self.meter, self.spent, self.clock()):
            return why
        return "" if lane in self.task_lanes else self._prs_full(slot, lane, "")

    def _prs_full(self, slot: str, lane: str, program: str) -> str:
        """Why the pull requests its lane has open hold new work back. Work for
        ``program`` adds to the one that program has: only the others count."""
        from axor_core.kernel import swarm as sw

        state = self.effective.lanes.get(lane) if self.effective is not None else None
        if state is None or self.open_prs is None or not hasattr(sw, "not_enforced"):
            return ""                        # an older axor-core reads a limit nobody set as 0
        return self.open_prs.full(self.swarm, slot, state.open_prs, state.open_prs_per_agent,
                                  self.programs.get(lane, set()) - {program})

    def step(self) -> None:
        base = f"/v1/swarms/{self.swarm}"
        self._documents()
        got = self.call("GET", f"{base}/hosts/{self.name}/orders?after={self.cursor}", None)
        self.spent = got.get("spent")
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
                       "AXOR_ATTEMPT": str(attempt), "AXOR_TEMPLATE": str(body.get("template")),
                       **{v: str(labels[k]) for k, v in _LABEL_ENV.items() if labels.get(k)}}
                egress = body.get("egress")
                if isinstance(egress, list) and egress:
                    env["AXOR_EGRESS"] = ",".join(str(h) for h in egress)
                try:
                    until = float(body["not_after"])
                except (KeyError, TypeError, ValueError):
                    continue
                self.agents[slot] = _Agent(attempt, until, None, dict(labels), env=env,
                                           base_labels=dict(labels))
                self._run(slot, self.agents[slot])
            elif body["kind"] == "lease_order":
                a = self.agents.get(slot)
                if a is not None and a.attempt == attempt:
                    a.until = max(a.until, float(body.get("until", 0)))
        now = self.clock()
        off = self.inbox.cancelled() if self.inbox is not None and any(
            a.peer_task for a in self.agents.values()) else set()
        for slot, a in list(self.agents.items()):
            if a.peer_task in off:
                self._stop(slot, "its task was given to another")
                continue
            try:
                self._pass(slot, a, now)
            except Exception as exc:  # noqa: BLE001 - one slot never holds the others
                log.exception("%s", slot)
                if a.peer_task and self.inbox is not None and a.proc is not None \
                        and a.proc.poll() is not None:
                    # its run ended and cannot be taken in: said, not tried for ever
                    self.inbox.finish(a.peer_task, {"claim": "fail", "digest": "",
                                                    "why": f"its work could not be taken in: {exc}"})
                    a.peer_task = ""
                    self._stop(slot, "its work could not be taken in")
        self.reap()
        self._save()
        self.call("POST", f"{base}/hosts/{self.name}/report", {
            "pool": self.pool, "free": max(0, self.slots - len(self.agents)), "gate": False,
            **({"fresh": True} if self._fresh else {}),
            "spent": self.meter.total,       # since this host began: the plane adds up what is new
            "slots": {s: {"attempt": a.attempt, "turns": a.turns, "tokens": a.tokens}
                      for s, a in self.agents.items()}})
        self._fresh = False

    def _pass(self, slot: str, a: _Agent, now: float) -> None:
        if a.proc is None:                          # a warm slot, waiting for work
            if now > a.until:
                self._stop(slot, "its lease lapsed")
            else:
                self._run(slot, a)
            return
        held = self._program_held(a.labels) & _STOPS
        if a.proc.poll() is None and now - a.counted >= usage.COUNT_S:
            self._count(a)
        if a.proc.poll() is None and held:
            self._stop(slot, f"the program's owner: {', '.join(sorted(held))}")
        elif a.proc.poll() is None and now > a.until:
            self._stop(slot, "its lease lapsed")
        elif a.proc.poll() is None and self.here is not None and a.agents == 1 and _over(a):
            self._over_its_tokens(slot, a)
        elif a.proc.poll() is not None:
            code = a.proc.poll()
            log.info("%s exited (%s)", slot, code)
            self._end(a.proc)              # what it started goes with it
            self._count(a)
            if a.peer_task and self.inbox is not None:
                self.inbox.finish(a.peer_task, self._finished(a, code), a.labels)
                if a.result is not None:       # read again until it is kept
                    a.result.unlink(missing_ok=True)
            self._drop_tree(a)
            if a.env.get("AXOR_LANE") not in self.task_lanes:
                self.agents.pop(slot)      # its focus run is over: the plane respawns it
                return
            # a task lane: the slot stays, under the attempt signed for it, and
            # its next agent takes the next task at once
            a.proc, a.peer_task, a.labels = None, "", dict(a.base_labels)
            if now <= a.until:
                self._run(slot, a)

    def _over_its_tokens(self, slot: str, a: _Agent) -> None:
        """A colleague's piece took what their lane set aside for it: it ends, and they hear why."""
        self._end(a.proc)
        self._commit(a)
        self.inbox.finish(a.peer_task, {"claim": "fail", "digest": "", "outside": False, "used": {"": a.run[1]},
                                        "why": f"the {a.task['tokens']:,} tokens set aside for it are used up"}, a.labels)
        if a.result is not None:
            a.result.unlink(missing_ok=True)
        self._drop_tree(a)
        a.proc, a.peer_task, a.labels = None, "", dict(a.base_labels)

    def _team_hosts(self) -> list[str]:
        """The hosts the team's policy opens to an agent that starts now, taken
        as this machine takes every rule that widens. One that cannot be read
        leaves what was read last, at first nothing."""
        from axor_wrap.agents.rules import sandbox_hosts

        try:
            answer = self.call("GET", "/v1/coding/policy", None)
            if not isinstance(answer, dict):
                raise TypeError("the plane's answer is not a policy")
            self._hosts = sandbox_hosts(self._machine.take(answer))
        except Exception as exc:  # noqa: BLE001 - the plane's input never stops a pass
            log.warning("the team's list of sites could not be read: %s", exc)
        return self._hosts

    def _run(self, slot: str, a: _Agent) -> None:
        """Start the slot's agent on the next task its lane holds, in a
        worktree of its own (off git: in the checkout). With none, a task lane
        (a peer gives it tasks) waits, running nothing; any other lane runs on
        its focus, in the host's checkout."""
        from axor_wrap.agents.brief import brief, task_of

        why = self._begins_nothing(slot, a)
        if why != a.waits:
            a.waits = why
            log.info("%s %s", slot, f"waits: {why}" if why else "goes on")
        if why:
            return
        env = dict(a.env)
        a.task, a.result, a.run, a.used, a.counted = {}, None, (0, 0), None, self.clock()
        lane, a.agents, leads = env["AXOR_LANE"], 1, False
        # a lead here has the agents of slots that stand still meanwhile
        free = self.slots - sum(x.agents for s, x in self.agents.items() if s != slot and x.proc is not None)
        if free < 1:
            return
        peer, skipped = None, frozenset()
        while self.inbox is not None:
            peer = self.inbox.take(lane, slot, skipped)
            labels = _program_labels(peer)
            held = self._program_held({**a.base_labels, **labels}) & _NOT_TAKEN
            if peer is not None and not held and (full := self._prs_full(slot, lane, labels.get("program", ""))):
                held = {full}
            if peer is None:
                break
            if not held:
                leads = self.led is not None and lead_files.part_leads(task_of(peer[1]["text"]))
                if not leads or free > 1:
                    break
                if self.slots > 1:           # it is next, as soon as two are free
                    self.inbox.release(peer[0])
                    return
                self.inbox.finish(peer[0], {"claim": "fail", "digest": "", "outside": False, "why":
                                            "this computer runs one agent at a time: nobody can lead here"})
                peer = None
                continue
            # the program's owner holds this work: it waits, the next is taken
            log.info("program work %s held (%s)", peer[0], ", ".join(sorted(held)))
            self.inbox.release(peer[0])
            skipped, peer = skipped | {peer[0]}, None
        if lane in self.task_lanes and peer is None:
            return
        a.labels = {**a.base_labels, **_program_labels(peer)}
        env["AXOR_FOCUS"] = self.focus.get(lane, "")
        led = leads or env.get("AXOR_TEMPLATE", "").startswith(LED)       # it runs agents in worktrees of their own
        if peer is None or led:              # it works where the host's owner may be working too
            a.used = state_dir(self.swarm) / "usage" / (hashlib.sha256(slot.encode()).hexdigest()[:24] + ".json")
            a.used.parent.mkdir(exist_ok=True, mode=0o700)
            a.used.unlink(missing_ok=True)
            env["AXOR_USAGE"] = str(a.used)
        if peer is None:
            state = self.effective.lanes.get(lane) if self.effective is not None else None
            if state is not None and (state.open_prs or state.open_prs_per_agent) and self.open_prs is not None:
                env["AXOR_FOCUS"] += (
                    f"\n\nWhen you open a pull request, do it from a branch whose name begins with "
                    f"{open_prs.prefix(self.swarm, slot)} (then a few words of your own): how many are open "
                    "at once is limited, and yours are counted by that name.")
        try:
            if peer is not None:
                # a peer's task: its text is the focus, and it is from outside —
                # but for the owner's own program (events.OWN_PROGRAM), unless it
                # carries words of a run that read outside text
                a.task = task_of(peer[1]["text"])
                feature = str(a.task.get("feature", ""))
                clean = peer[1].get("clean") is True
                own = (peer[1]["peer"] == self.own_peer or clean) and a.task \
                    and not a.task.get("read_outside") \
                    and (feature.startswith(OURS_ALL) or not feature.startswith(OUTSIDE_ALL)) and not any(
                    isinstance(a.task.get(k), dict) and a.task[k].get("outside")
                    for k in ("previous", "review"))
                # or for another swarm of this operator's, or of one an org admin
                # joined with them, that says it is their own word
                own = own or (clean and not a.task)
                env.update({"AXOR_FOCUS": peer[1]["text"],
                            "AXOR_TASK_FROM": (OWN_PROGRAM if own else "peer:")
                            + peer[1]["peer"]})
                if (lease := self.inbox.lease(peer[0])).exists():
                    env["AXOR_LEASE"] = str(lease)
                if a.task:
                    # beside the swarm's state, out of the agent's own reach
                    a.result = state_dir(self.swarm) / "results" / (
                        hashlib.sha256(f"{slot} {peer[0]}".encode()).hexdigest()[:24] + ".json")
                    a.result.parent.mkdir(exist_ok=True, mode=0o700)
                    # what it is asked after the work is kept there too, not in its task
                    write_private(a.result, {"asks": a.task.pop("asks", [])})
                    env.update({"AXOR_TASK": json.dumps(a.task, sort_keys=True),
                                "AXOR_RESULT": str(a.result)})
                try:
                    a.tree = self._tree(a, slot, peer[0], a.task)
                except exchange.Failed as exc:
                    log.warning("%s is not begun: %s", peer[0], exc)
                    self.inbox.finish(peer[0], {"claim": "fail", "digest": "", "unavailable": True, "why": str(exc)})
                    a.labels = dict(a.base_labels)
                    return
                review = isinstance(a.task.get("review"), dict)
                if a.tree is None and (review or (self.workdir is not None and not self._git(
                        "rev-parse", "--git-dir").returncode)):
                    # never in the owner's own checkout
                    self.inbox.finish(peer[0], {"claim": "fail", "digest": "",
                                                **({"verdict": ""} if review else {"unavailable": True}),
                                                "why": "the head to review is not in this "
                                                       "machine's checkout" if review else
                                                "no worktree could be made for it here"})
                    a.labels = dict(a.base_labels)
                    return
                if a.task:
                    env["AXOR_FOCUS"] = brief(a.task, self.focus.get(lane, ""),
                                              env.get("AXOR_RUNTIME", ""))
                if a.tree is not None:
                    env["AXOR_WORKTREE"] = str(a.tree)
                try:
                    if leads:
                        program, a.agents = self.led(peer[1]["peer"], a.task, free)
                        log.info("%s is led here, with %d agents", peer[0], a.agents)
                        env.update({"AXOR_TEMPLATE": f"{LED}1", "AXOR_TASK": json.dumps({**a.task, "program": program}, sort_keys=True)})
                    elif self.here is not None:
                        who = lead_files.runs_here(a.task, self.here)
                        env.update({"AXOR_RUNTIME": who["runtime"], "AXOR_MODEL": who["model"]})
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    log.warning("%s is not begun: %s", peer[0], exc)
                    self.inbox.finish(peer[0], {"claim": "fail", "digest": "", "outside": False, "used": {"": 0}, "why": str(exc)[:500]})
                    self._drop_tree(a)
                    a.labels = dict(a.base_labels)
                    return
            env["AXOR_EGRESS"] = ",".join(sorted({*filter(None, env.get("AXOR_EGRESS", "").split(",")),
                                                  *self._team_hosts()}))
            a.proc = self.start(env)
        except CannotRun as exc:
            log.warning("not starting %s: %s", slot, exc)
            if peer is not None:
                self.inbox.release(peer[0])
            self._drop_tree(a)
            self.agents.pop(slot, None)
            return
        except BaseException:
            if peer is not None:
                self.inbox.release(peer[0])
            self._drop_tree(a)
            self.agents.pop(slot, None)
            raise
        a.peer_task = peer[0] if peer is not None else ""
        self._save()
        log.info("started %s (attempt %s)%s", slot, a.attempt,
                 f" on {peer[0]}" if peer is not None else "")

    def stop_all(self) -> None:
        for slot in list(self.agents):
            self._stop(slot, "the host is stopping")
        for proc, _at in self._dying:
            proc.kill()
        self._dying.clear()
        self._save()


def _over(a: _Agent) -> bool:
    most = a.task.get("tokens")
    return isinstance(most, int) and not isinstance(most, bool) and 0 < most <= a.run[1]


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


class _Group:
    """An agent's shell and everything it started: stopped together."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.pid = proc.pid           # its own session: the group's id
        self.started = proc_groups.started(proc.pid)     # by it a later host knows the group

    def poll(self) -> int | None:
        return self.proc.poll()

    def terminate(self) -> None:
        _killpg(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        _killpg(self.pid, signal.SIGKILL)
        self.proc.poll()


def shell_agent(command: str, workdir: Path) -> Callable[[dict], Any]:
    def start(env: dict) -> Any:  # noqa: ANN401
        return _Group(subprocess.Popen(command, shell=True,
                                       cwd=env.get("AXOR_WORKTREE") or workdir,  # noqa: S602 - the operator's own command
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
            [sys.executable, "-P", "-m", "axor_wrap.agents.swarm_run", "agent"],
            cwd=env.get("AXOR_WORKTREE") or workdir,
            env={**os.environ, **env, "AXOR_SANDBOX": "1", "PYTHONPATH": path},
            start_new_session=True))
    return start


def engine_agent(name: str, settings: str, runtimes: tuple[str, ...], workdir: Path) -> Callable[[dict], Any]:
    """The whole issue done by an engine (``single`` with ``engine:<name>``):
    a variant's process that hands it to the tool (axor_wrap.tools.engine)."""
    start = variant_agent(runtimes, workdir)

    def go(env: dict) -> Any:  # noqa: ANN401
        return start({**env, "AXOR_ENGINE": name, "AXOR_ENGINE_SETTINGS": settings})
    return go


def with_keeper() -> None:
    """An agent of a lead's tree ends when the keeper it was started by is
    gone, with all it started: nobody would take in what it does."""
    keeper = os.environ.pop("AXOR_KEEPER", "")
    if not keeper:
        return

    def watch() -> None:
        while str(os.getppid()) == keeper:
            time.sleep(1.0)
        log.warning("its keeper is gone: it ends")
        _killpg(os.getpgrp(), signal.SIGTERM)
        time.sleep(KILL_AFTER_S)
        _killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=watch, name="axor-keeper", daemon=True).start()


def _tree_nodes(node: Any) -> list:  # noqa: ANN401
    """The template ``tree``: one agent plans, builds, reads its own change with
    fresh eyes, and mends what it found."""
    from dataclasses import replace

    return [replace(node, name="plan", access="read", out="plan"),
            replace(node, name="build", after=["plan"]),
            replace(node, name="review", access="read", after=["build"], prompt=(
                "Review the uncommitted change in this worktree (git status, git diff) against the task. "
                "Change nothing. Say each real fault with its file and line and what must change; "
                "say so plainly when there is none.")),
            replace(node, name="mend", after=["review"], prompt=(
                "Mend the faults the review found in the uncommitted change in this worktree, then see "
                "that the task's check passes. When it found none, change nothing."))]


def _agent_main(workdir: str) -> int:
    """One slot's agent: its variant's CLI as a one-node tree, so the
    workspace sidecar and the hooks govern it as any tree node."""
    import asyncio

    from axor_wrap.agents import client, deps, sources
    from axor_wrap.agents.brief import task_of, verdict_of
    from axor_wrap.agents.runners import UNAVAILABLE_WORDS
    from axor_wrap.agents.tree import NodeSpec, TreeSpec, run_tree

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # a fence: clean up, then go
    task, result = task_of(os.environ.pop("AXOR_TASK", "")), os.environ.pop("AXOR_RESULT", "")
    review = isinstance(task.get("review"), dict)
    reads = task.get("reads") is True               # of a lead's lane whose agents only read: what it found is its work
    if not review and os.environ.get("AXOR_TEMPLATE", "").startswith(LED):
        from axor_wrap.agents import lead_run

        return lead_run.main(workdir, task, result)
    asks = json.loads(Path(result).read_text(encoding="utf-8"))["asks"] if result else []
    with_keeper()
    if os.environ.get("AXOR_ENGINE"):                # another tool does it (outside-tools §11)
        from axor_wrap.tools import engine

        return engine.leaf_main(workdir, task, result)
    runtime = os.environ["AXOR_RUNTIME"]
    if runtime not in RUNTIMES:
        return 2
    with contextlib.suppress(OSError):               # off git; its agent has not begun yet
        safe_git.pin(workdir)
    laid = deps.lay(str(task["check"]), Path(workdir)) if task.get("check") else ""
    if laid:
        log.info("%s", laid)
    # it works without a break and once: an hour of cache costs more than it saves
    os.environ.setdefault("FORCE_PROMPT_CACHING_5M", "1")
    # a node's name is a plain identifier: build/c/0 is build_c_0
    node = NodeSpec(name=re.sub(r"[^A-Za-z0-9_]", "_", os.environ.get("AXOR_SLOT", "agent")),
                    agent=runtime, model=os.environ.get("AXOR_MODEL", ""),
                    access="read" if review or reads else "write", timeout=RUN_MAX_S)
    # one agent, or one that goes through a tree of steps, may use its CLI's subagents; those of a swarm may not
    alone = os.environ.get("AXOR_TEMPLATE", "").startswith(("single@", "tree@"))
    if not alone:
        os.environ["AXOR_NO_SPAWN"] = "1"
    beside = None if review or alone or not result else _beside(workdir, task)
    spec = TreeSpec(task="\n\n".join(filter(None, [os.environ.get("AXOR_FOCUS") or "Work on the lane's focus.", laid,
                                                   live.words(bool(beside.box)) if beside is not None else ""])),
                    nodes=_tree_nodes(node) if not review and
                    os.environ.get("AXOR_TEMPLATE", "").startswith("tree@") else [node])
    used, over = os.environ.pop("AXOR_USAGE", ""), threading.Event()
    telling = threading.Thread(target=usage.tell, args=(Path(used), lambda: _sessions(workdir), over)) if used else None
    if telling is not None:
        telling.daemon = True
        telling.start()
    watch = None if review or reads or runtime != "claude-code" else _checkpoints(workdir, task)
    if watch is not None:
        os.environ.update(AXOR_GATE_DIR=watch.folder, MCP_TOOL_TIMEOUT="1900000")
        watch.start()
    if beside is not None:
        os.environ.update(AXOR_LIVE_DIR=beside.folder, AXOR_LIVE_LEAD="1" if beside.box else "", MCP_TOOL_TIMEOUT="1900000")
        beside.start()
    # what its lead's keeper asks of it at a checkpoint, a copy of its session answers (agents/probing)
    answerer = _answerer(beside.box, runtime, workdir) if beside is not None and beside.box else None
    reports: list[dict] = []

    def report(node_id: str) -> dict:
        reports.append(client.node_report(client.workspace_root(workdir), node_id))
        return reports[-1]

    run = asyncio.run(run_tree(spec, workdir, report=report, services=False))
    if beside is not None:
        beside.over.set()
    if answerer is not None:
        answerer.over.set()
    if telling is not None:
        over.set()
        telling.join(10.0)
    print(json.dumps(run.report, ensure_ascii=False))
    runs = [r for node in run.report["nodes"].values() for r in node]
    done = bool(runs) and all(r.get("status") == "ok" for r in runs)
    if result:
        answer = "\n".join(str(r.get("output") or "") for r in runs)
        # a review's words go to the author whole, as far as they fit
        why = (answer.strip()[:4000] if review or reads else answer.strip()[-1500:]) if done else \
            "; ".join(dict.fromkeys(str(r["reason"]) for r in runs if r.get("reason")))[:1300]
        said: dict = {"why": why or "its run failed",
                      # its words may be a page's: nobody's own task carries them
                      "outside": not reports or any(
                          not r.get("known") or r.get("outside") is not False for r in reports)}
        if not done and any(w in why for w in UNAVAILABLE_WORDS.values()):
            said["unavailable"] = True       # no work of its own to judge: later again
        if review:
            said["verdict"] = verdict_of(answer) if done else ""
        elif watch is not None:
            watch.over.set()
            said["checkpoints"] = watch.said
            off = bool(watch.said) and watch.said[-1]["verdict"] == "off_course"
            said["probe"] = {"workstream": "" if off else task.get("workstream"), "passes": not watch.lost}
            if watch.lost:                   # it was told to stop: not work to judge
                last = watch.said[-1]
                said["why"], done = f"checkpoint {watch.lost}: {last['verdict']}: {last['saw']}", False
        elif done and asks:                  # its owner's own questions, asked when it is done
            said["probe"] = _probe(asks)
        if beside is not None and beside.help:
            said["help"] = beside.help
        if not review:                       # for whoever is misled by the same (agents/sources)
            said["read"] = sources.reads([c for r in reports for c in r.get("calls") or []], workdir)
        if done and not review and not reads and beside is not None and beside.box:
            said.update(_asked(beside.box, runtime, workdir))
        write_private(Path(result), said)
    return 0 if done else 1


def _sessions(workdir: str) -> set[str]:
    """Of the agents this process ran so far, by its sidecar's word and the CLIs'."""
    from axor_wrap.agents import client
    from axor_wrap.agents.runners import CliAgent

    root = client.workspace_root(workdir)
    return {s for s in (CliAgent.last_session[1], *(
        client.node_report(root, node).get("session") for node in list(client._TOKENS))) if s}


def labels(workdir: str) -> list[str]:
    """Of what the agent at work here has read: its words may carry it."""
    from axor_wrap.agents import client
    from axor_wrap.agents.runners import ASKED_NODE

    root = client.workspace_root(workdir)
    got = [r for node in list(client._TOKENS) if not node.startswith(ASKED_NODE)
           and (r := client.node_report(root, node)).get("known")]
    if got and all(r.get("outside") is False for r in got):
        return []
    return sorted({str(s) for r in got for s in r.get("sources") or []}) or ["child_agent"]


def _beside(workdir: str, task: dict) -> Any:  # noqa: ANN401
    """What its agent hears of the other pieces and may ask (agents/live); None:
    it works for no program."""
    from axor_wrap.agents import client
    from axor_wrap.agents.runners import ASKED_NODE

    if not task.get("program") or not task.get("workstream"):
        return None
    root, had = client.workspace_root(workdir), set()

    def nodes() -> list[tuple[str, str]]:
        return [(n, t) for n, t in list(client._TOKENS.items()) if not n.startswith(ASKED_NODE)]

    def tell(n: int, text: str) -> None:
        for node, token in nodes():
            if (node, n) not in had:
                with contextlib.suppress(OSError, ValueError):
                    if client._request(client.socket_path(root), {"op": "tell", "node_id": node, "token": token, "n": n,
                                                                  "text": text, "outside": beside.led or n in beside.outside}, 5.0).get("ok"):
                        had.add((node, n))

    try:
        beside = live.Live(workdir, task, tell=tell, labels=lambda: labels(workdir), box=os.environ.pop("AXOR_LEAD_BOX", ""))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("its agent hears nothing of the other pieces: %s", exc)
        return None
    return beside


def _checkpoints(workdir: str, task: dict) -> Any:  # noqa: ANN401
    """The route of this work, walked beside its agent; None: it has none."""
    import shlex

    from axor_wrap.agents import checkpoints, client
    from axor_wrap.agents.runners import ASKED_NODE, ask_again

    route = checkpoints.of(str(task.get("program")), str(task.get("workstream") or ""))
    if not route or not task.get("check"):
        return None
    root, program, ws = client.workspace_root(workdir), str(task["program"]), str(task.get("workstream"))
    from axor_wrap.agents import sources
    from axor_wrap.agents.repo import repo_identity

    def answered(answers: list) -> None:
        node, _ = newest()
        calls = client.node_report(root, node).get("calls") or []
        sources.answered(repo_identity(workdir)[1], node, sources.reads(calls, workdir), answers)

    def newest() -> tuple[str, str]:
        """(node, session) of the agent at work: the last one this run started."""
        for node in reversed([n for n in client._TOKENS if not n.startswith(ASKED_NODE)]):
            got = client.node_report(root, node)
            if got.get("known") and got.get("session"):
                return node, got["session"]
        return "", ""

    def ask(session: str, text: str) -> str:
        return ask_again(text, session, 180)

    def expects(text: str) -> None:
        for node, token in list(client._TOKENS.items()):
            with contextlib.suppress(OSError, ValueError):
                client._request(client.socket_path(root), {"op": "expects", "node_id": node, "token": token,
                                                           "text": text}, 5.0)

    return checkpoints.Checkpoints(route, workdir, shlex.split(str(task["check"])), task=str(task.get("feature")),
                                   session=lambda: newest()[1], ask=ask, expects=expects,
                                   since=f"refs/heads/program/{program}", answered=answered,
                                   noted=lambda said: checkpoints.walked(program, ws, said))


def live_session(workdir: str) -> str:
    """The session of the agent at work here: the last one this process started, by its sidecar's word."""
    from axor_wrap.agents import client
    from axor_wrap.agents.runners import ASKED_NODE, CliAgent

    root = client.workspace_root(workdir)
    for node in reversed([n for n in list(client._TOKENS) if not n.startswith(ASKED_NODE)]):
        with contextlib.suppress(OSError, ValueError):
            if (got := client.node_report(root, node)).get("known") and got.get("session"):
                return str(got["session"])
    return CliAgent.last_session[1]


def _answerer(box: str, runtime: str, workdir: str) -> Any:  # noqa: ANN401
    from axor_wrap.agents import probing
    from axor_wrap.agents.runners import ask_again

    got = probing.Answerer(box, session=lambda: live_session(workdir), forks=runtime == "claude-code",
                           ask_copy=lambda session, text: ask_again(text, session, probing.ASK_S))
    got.start()
    return got


def _asked(box: str, runtime: str, workdir: str) -> dict:
    """The questions of its piece, asked once it is done: {asked: {key: answer}, asked_in}, or {}."""
    from axor_wrap.agents import probing
    from axor_wrap.agents.runners import ask_again

    questions, session = probing.asks(box), live_session(workdir)
    if not questions or not session:
        return {}
    # Codex makes no copy: its own session is asked, and an attempt after this starts another
    return {"asked": probing.ask(questions, session, lambda s, text: ask_again(text, s, probing.ASK_S)),
            "asked_in": "copy" if runtime == "claude-code" else "session"}


def _probe(asks: list[str]) -> dict:
    """The expectation probe (plan C3): {} when its session could not be asked."""
    from axor_wrap.agents.brief import probe, probe_answer
    from axor_wrap.agents.runners import CliAgent, ask_again

    _, session = CliAgent.last_session
    return probe_answer(ask_again(probe(asks), session, 300), asks) if session else {}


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
