"""``axor-wrap swarm gate`` — the merge gate of a continuous route (plan M7, M8, M13;
control plane docs/swarm-fleet-v0.1.md §2a "the gate runner", §4.1).

It runs on machines no agent runs on (the spec's ``gate_pool``), with its own
key, pinned in the spec. For each PR, one at a time:

1. fetch the PR's branch and check its tip is the sha that was announced —
   never the agent's working copy;
2. rebase it onto **current** main; a conflict is a refusal;
3. measure: invariants, the tests, whether tests were weakened (a test
   removed, a skip added, fewer assertions), the lane's deck on main and on the PR — it must
   beat main; a deck-only PR is checked for add-only and labelled items;
4. sign the result with the gate key and send it to the client's signer.

The signer answers with a merge order signed by the federation key, and only
then does the gate push — fast-forward, so if main moved in between, git
itself refuses. After a merge it signs the new main (the signer's notion of
"current main"), runs the post-merge check, and halts the queue with a revert
proposal if that fails. Every N merges it runs the held-out set, which lives
only here, and reports the score to the operator alone.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from axor_core.federation.signing import Signer, Verifier
from axor_core.federation.swarm import (
    GATE_TAG,
    ORDER_TAG,
    SwarmTrust,
    host_doc,
    sign,
    signed_bytes,
)
from axor_core.kernel.swarm import (
    DECK_PREFIXES,
    Overrides,
    SwarmSpec,
    apply_command,
    deck_divergence,
    effective_open_prs,
    gate_refusal,
    review_count,
)

from axor_core.swarm import probe as probes
from axor_core.swarm.digest import coverage_map, layer1, layer1_bytes

from axor_wrap.gate.weakened import tests_in
from axor_wrap.swarm.relay import Relay

_GIT_ID = ["-c", "user.name=axor-gate", "-c", "user.email=gate@axor.invalid"]
_SKIP = re.compile(r"(?:pytest\.mark\.skip|unittest\.skip|pytest\.skip\(|@skip\b|\.xfail)")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_SHA = re.compile(r"^[0-9a-f]{7,64}$")


@dataclass
class GateConfig:
    repo: str                                  # the remote agents push to
    work: Path                                 # this runner's own clone
    tests: str                                 # exit 0: tests pass
    deck: str                                  # last stdout line: an integer score
    invariants: list[str] = field(default_factory=list)
    post_merge: str | None = None              # run on main after each merge
    held_out: str | None = None                # milestones: lives only here
    held_out_every: int = 10
    tests_prefix: str = "tests/"
    deck_prefixes: tuple[str, ...] = DECK_PREFIXES
    beats: str = "strict"                      # strict: > main; else >=
    timeout: float = 1800.0
    wait_steps: int = 30                       # steps to wait for a merge order
    divergence_window: int = 5                 # milestones compared for deck divergence
    reputation_every: int = 300                # steps between re-sending P5 levels to hosts
    digest_branch: str = "axor/digest"         # where the signed lane digest is pushed
    coverage_every: int = 5                    # merges between coverage map refreshes
    probe_questions: int = 3                   # questions per probe
    probe_wait: int = 60                       # steps an agent has to answer


def _say(text: str) -> None:
    print(f"[axor swarm gate] {text}", file=sys.stderr, flush=True)


class GateRunner:
    def __init__(self, relay: Relay, name: str, key: Signer, pubkey: str,
                 federation: Verifier, trust: SwarmTrust, spec: SwarmSpec | None,
                 config: GateConfig) -> None:
        self.relay, self.name, self.key, self.pubkey = relay, name, key, pubkey
        # without a spec (before launch) the gate only checks and reports main;
        # it takes the operator-signed spec, and every newer version, from the plane
        self.trust, self.spec = trust, spec
        self._invariants: dict[str, list[dict]] = {}   # sha -> invariant results
        self.milestones: list[tuple[int, int]] = []    # (deck on main, held-out score)
        self.deck_tripped = False
        self.facts: dict | None = None                 # layer 1 of the digest at main
        self.facts_sha = ""
        self._coverage: tuple[dict, dict] | None = None
        self.recent: list[str] = []                    # the last merges, newest last
        self.focus: list[str] = []                     # modules the last merge changed
        self.probes: dict[str, dict] = {}              # probe id -> who, and the answers
        self.history: list[tuple[str, dict]] = []      # (sha, layer 1) of past mains
        self.branches: dict[str, dict] = {}            # pr -> {branch, head_sha, agent}
        self._branch_facts: dict[str, dict] = {}       # branch tip sha -> layer 1
        self.shared: dict[tuple[str, str, str], set[str]] = {}   # wrong answer -> agents
        self._traced: set[tuple[str, str, str]] = set()
        self.right: dict[tuple[str, str], set[str]] = {}   # question -> agents right on it
        self.reads: dict[str, list[str]] = {}          # agent -> hashed resources it read
        self.hosts: dict[str, str] = {}                # agent -> its host
        self.reveals: dict[str, dict] = {}             # trace id -> what is being named
        # rule P5 (axor-sentinel traces): sources traced, operators' attestations,
        # and the levels last signed for the hosts
        self.sources = None                            # a sentinel TraceStore, once used
        self.attested: dict[str, list] = {}            # resource -> AttestationRecords
        self.rep_version = 0
        self.rep_levels: dict[str, str] = {}
        self._rep_steps = 0
        # what hosts did at this gate's edge, as axor-sentinel's PeerReputation
        # scores it: heat only on a host whose pinned key signed the misdeed;
        # a doc that fails its signature names nobody, so it is only counted
        self.peers = None                              # a sentinel PeerReputation, once used
        self.unverified: dict[str, int] = {}           # claimed host -> docs not signed by it
        self._closed: list[str] = []                   # probe ids answered or run out, recent
        self.overrides = Overrides()               # quarantines, as operators signed them
        self.reviews: dict[str, list[dict]] = {}   # pr -> host-signed reviews
        self.parked: dict[str, dict] = {}          # passed the checks, waiting on reviews
        self.federation, self.cfg = federation, config
        self.queue: list[dict] = []
        self.waiting: dict | None = None          # the result awaiting a merge order
        self.halted = False
        self.merges = 0
        self.main_seq = 0
        self.announced_main = ""
        self.log: list[dict] = []

    # ── git ──────────────────────────────────────────────────────────────────

    def _git(self, *args: str, check: bool = True) -> str:
        out = subprocess.run(["git", *_GIT_ID, *args], cwd=self.cfg.work, capture_output=True,
                             text=True, timeout=self.cfg.timeout, check=False)
        if check and out.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()[:300]}")
        return out.stdout.strip()

    def prepare(self) -> None:
        if not (self.cfg.work / ".git").exists():
            self.cfg.work.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", self.cfg.repo, str(self.cfg.work)],
                           check=True, capture_output=True, timeout=self.cfg.timeout)
        self._git("fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")

    def start(self) -> None:
        """Clone or fetch, and tell the signer what main is now (signed)."""
        self.prepare()
        self._announce_main(self.main_sha())
        self.build_digest(self.main_sha())

    # ── the lane digest (M6a): layer 1 with its coverage map ─────────────────

    def _sources(self, sha: str) -> tuple[dict[str, str], list[dict]]:
        sources: dict[str, str] = {}
        items: list[dict] = []
        for path in self._git("ls-tree", "-r", "--name-only", sha).splitlines():
            if path.endswith(".py"):
                sources[path] = self._git("show", f"{sha}:{path}")
            elif path.startswith(self.cfg.deck_prefixes) and path.endswith(".json"):
                try:
                    got = json.loads(self._git("show", f"{sha}:{path}"))
                except (RuntimeError, ValueError):
                    continue
                items += [i for i in (got if isinstance(got, list) else [got])
                          if isinstance(i, dict)]
        return sources, items

    def build_digest(self, sha: str) -> None:
        """Layer 1 at ``sha`` — structure only, never text an agent wrote —
        with the coverage map refreshed every ``coverage_every`` merges. It is
        signed and pushed to the digest branch of the same remote: it stays
        with the code, never on the plane. Fresh agents read it there and can
        check it against the spec's gate_key."""
        sources, items = self._sources(sha)
        if self._coverage is None or self.merges % self.cfg.coverage_every == 0:
            self._coverage = coverage_map(sources, items, tests_prefix=self.cfg.tests_prefix)
        tests, deck = self._coverage
        if self.facts is not None and self.facts_sha != sha:
            self.history = [*self.history, (self.facts_sha, self.facts)][-10:]
        self.facts_sha = sha
        self.facts = layer1(sources, coverage=tests, deck_items=deck, merges=self.recent[-20:])
        body = layer1_bytes(self.facts)
        signed = sign(self.key, GATE_TAG, {"type": "digest", "main_sha": sha, "gate": self.name,
                                           "layer1_sha256": hashlib.sha256(body).hexdigest()},
                      self.pubkey)
        text = json.dumps({"signed": signed, "layer1": self.facts}, sort_keys=True, indent=1)
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.cfg.work,
                              input=text, capture_output=True, text=True, check=True).stdout.strip()
        tree = subprocess.run(["git", "mktree"], cwd=self.cfg.work,
                              input=f"100644 blob {blob}\tdigest.json\n", capture_output=True,
                              text=True, check=True).stdout.strip()
        commit = self._git("commit-tree", tree, "-m", f"lane digest at main {sha[:12]}")
        self._git("push", "-q", "-f", "origin", f"{commit}:refs/heads/{self.cfg.digest_branch}")

    # ── probes (M10): does an agent still see main as it is? ─────────────────

    def ask(self, targets: list) -> None:
        if self.facts is None:
            return
        main = self.main_sha()
        for t in targets:
            if not isinstance(t, Mapping) or not t.get("agent") or not t.get("host"):
                continue
            seed = f"{main}|{t['agent']}|{self.merges}"
            pid = hashlib.sha256(seed.encode()).hexdigest()[:16]
            asked, expected = probes.questions(self.facts, seed=seed, focus=self.focus,
                                               k=self.cfg.probe_questions)
            if not asked or pid in self.probes:
                continue
            self.probes[pid] = {"agent": t["agent"], "lane": t.get("lane"), "slot": t.get("slot"),
                                "template": t.get("template"), "main_sha": main, "asked": asked,
                                "host": str(t["host"]),
                                "expected": expected, "steps": 0}
            signed = sign(self.key, GATE_TAG, {"type": "probe", "probe": pid, "agent": t["agent"],
                                               "main_sha": main, "questions": asked}, self.pubkey)
            self.relay.send(f"host.{t['host']}", {"kind": "probe", "signed": signed})

    def _probe_result(self, pid: str, held: dict, **result: object) -> None:
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "probe_result", "probe": pid, "gate": self.name,
            **{k: held[k] for k in ("agent", "lane", "slot", "template", "main_sha")}, **result}})

    def _take_answer(self, doc: dict) -> None:
        pid = str(doc.get("probe", ""))
        held = self.probes.get(pid)
        if held is None or doc.get("agent") != held["agent"]:
            if pid not in self._closed:           # late, or delivered twice: no misdeed
                self._peer(str(doc.get("host")), "send_denied",
                           f"an answer to probe {pid[:20]} nobody asked {doc.get('agent')}")
            self.log.append({"refused": "a probe answer for a probe not asked of that agent"})
            return
        del self.probes[pid]
        self._close(pid)
        answers = doc.get("answers") if isinstance(doc.get("answers"), Mapping) else {}
        asked, wrong = probes.grade(held["expected"], answers)
        if isinstance(doc.get("reads"), list):
            self.reads[held["agent"]] = [str(h) for h in doc["reads"]][-500:]
            self.hosts[held["agent"]] = held["host"]
        for key in probes.right_answers(held["asked"], held["expected"], answers):
            self.right.setdefault(key, set()).add(held["agent"])
        self._probe_result(pid, held, asked=asked, wrong=wrong,
                           stale=probes.stale(asked, wrong))
        for key in probes.wrong_answers(held["asked"], held["expected"], answers):
            agents = self.shared.setdefault(key, set())
            agents.add(held["agent"])
            if len(agents) >= 2 and key not in self._traced:
                self._traced.add(key)
                self._trace_shared(key, agents)

    def _facts_of_branch(self, branch: str) -> tuple[str, dict] | None:
        try:
            tip = self._git("rev-parse", f"origin/{branch}")
        except RuntimeError:
            return None
        if tip not in self._branch_facts:
            self._branch_facts[tip] = layer1(self._sources(tip)[0])
        return tip, self._branch_facts[tip]

    def _trace_shared(self, key: tuple[str, str, str], agents: set[str]) -> None:
        """M10: two or more agents gave the same wrong answer. Where is it
        true? On a past main — they work from an old picture; on a branch an
        agent announced — it came from what that agent wrote (the edge the
        taint graph would draw); nowhere the gate can see — say so."""
        kind, subject, answer = key
        sources: list[tuple[dict, dict]] = [({"source": "main", "sha": sha}, facts)
                                            for sha, facts in reversed(self.history)]
        self.prepare()
        for pr, b in list(self.branches.items()):
            if b["agent"] in agents:
                continue                      # its own branch explains nothing about the others
            got = self._facts_of_branch(b["branch"])
            if got is not None:
                sources.append(({"source": "branch", "branch": b["branch"], "pr": pr,
                                 "author": b["agent"], "sha": got[0]}, got[1]))
        found = probes.trace(kind, subject, answer, sources)
        authors = sorted({f["author"] for f in found if f["source"] == "branch"})
        verdict = (f"from what {', '.join(authors)} wrote — an unmerged branch others read"
                   if authors else "an old picture of main" if found
                   else "a source the gate cannot see (a message, a note, an unannounced branch)")
        event = {"kind": "shared_wrong", "question": kind, "subject": subject,
                 "answer": answer, "agents": sorted(agents), "true_on": found,
                 "suspects": authors, "verdict": verdict}
        wrong = sorted(agents)
        if all(a in self.reads for a in wrong):
            # what each of them read (hashed by their hosts, axor-sentinel's
            # resource ids): every wrong one read it, no right one did
            right = sorted(self.right.get((kind, subject), set()) - agents)
            common = probes.common_reads([self.reads[a] for a in wrong],
                                         [self.reads.get(a, []) for a in right])
            event["read_by_all"] = len(common)
            if common:
                self._ask_reveal(key, wrong, common[-5:])
        self.relay.send("controller", {"kind": "gate_event", "event": event})

    def _ask_reveal(self, key: tuple[str, str, str], agents: list[str], hashes: list[str]) -> None:
        trace = hashlib.sha256("|".join(key).encode()).hexdigest()[:16]
        agent = agents[0]
        host = self.hosts[agent]
        self.reveals[trace] = {"key": key, "agents": agents, "agent": agent, "host": host}
        signed = sign(self.key, GATE_TAG, {"type": "reveal", "trace": trace, "host": host,
                                           "agent": agent, "hashes": hashes}, self.pubkey)
        self.relay.send(f"host.{host}", {"kind": "reveal_request", "signed": signed})

    def _take_reveal(self, doc: dict) -> None:
        held = self.reveals.get(str(doc.get("trace", "")))
        if held is None or doc.get("agent") != held["agent"] or doc.get("host") != held["host"]:
            self._peer(str(doc.get("host")), "send_denied", "a reveal nobody asked for")
            self.log.append({"refused": "a reveal nobody asked that host for"})
            return
        del self.reveals[str(doc["trace"])]
        kind, subject, answer = held["key"]
        resources = sorted(str(r) for r in (doc.get("resources") or {}).values())
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "shared_source", "question": kind, "subject": subject, "answer": answer,
            "agents": held["agents"], "resources": resources,
            "verdict": "every agent that answered wrong read these; none that answered "
                       "right did"}})
        self._trace_sources(str(doc["trace"]), resources, f"{kind} {subject}: {answer}")

    # ── rule P5: a traced source becomes WATCH, a twice-traced one FLAGGED ──

    def _trace_sources(self, trace: str, resources: list[str], note: str) -> None:
        try:
            from axor_sentinel.sentinel.traces import Trace, TraceStore
        except ImportError:
            return                     # no axor-sentinel here: the event is all there is
        if self.sources is None:
            self.sources = TraceStore()
        now = time.time()
        added = [self.sources.add(rid, Trace(trace_id=trace, origin=self.name,
                                             observed_at=now, note=note[:200]))
                 for rid in resources]
        if any(added):
            self.publish_reputation(now)

    def _attest(self, cmd: Mapping, by: str, now: float) -> str | None:
        rid = str(cmd.get("resource", ""))
        if self.sources is None or rid not in self.sources.resource_ids():
            return f"attest_source: {rid!r} is not a traced source"
        from axor_sentinel.sentinel.attestation import AttestationRecord

        record = AttestationRecord(
            attestation_id=hashlib.sha256(f"{rid}|{now}|{by}".encode()).hexdigest()[:16],
            operator=by, reason=str(cmd.get("reason", ""))[:500] or "attested",
            causal_root="", prior_heat=0.0, resource_id=rid, created_at=now)
        self.attested.setdefault(rid, []).insert(0, record)   # newest first
        self.publish_reputation(now)
        return None

    def publish_reputation(self, now: float | None = None) -> None:
        """Sign P5's levels and send them to every host of the swarm (they
        write them as a sentinel snapshot their agents' hooks read), and to
        the controller for the operator. Integers and strings only: the
        signed document carries no floats."""
        if self.sources is None or self.spec is None:
            return
        from axor_sentinel.sentinel.predicates import SentinelPolicy
        from axor_sentinel.sentinel.traces import traces_snapshot

        now = time.time() if now is None else now
        policy = SentinelPolicy()
        self.sources.prune(now, policy.window_days)
        self.rep_version = max(self.rep_version + 1, int(now * 1000))
        snap = traces_snapshot(self.sources, policy, now, self.rep_version, self.attested)
        self.rep_levels = dict(snap.resource_level)
        doc = {"type": "reputation", "gate": self.name, "version": self.rep_version,
               "at": int(now), "levels": self.rep_levels,
               "facts": {r: list(f) for r, f in snap.verdict_facts.items()}}
        signed = sign(self.key, GATE_TAG, doc, self.pubkey)
        for host in self.spec.hosts():
            self.relay.send(f"host.{host}", {"kind": "reputation", "signed": signed})
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "source_reputation", "levels": self.rep_levels, "facts": doc["facts"],
            "traced": sorted(self.sources.resource_ids())}})

    def _reviews_needed(self, pr: Mapping) -> int:
        """The spec's count — at least one when the author read a source traced
        more than once (P5 FLAGGED), as its host signed."""
        need = self.spec.reviews_required
        return max(need, 1) if pr.get("flagged_reads") else need

    def _expire_probes(self) -> None:
        for pid, held in list(self.probes.items()):
            held["steps"] += 1
            if held["steps"] > self.cfg.probe_wait:
                del self.probes[pid]
                self._close(pid)
                self._probe_result(pid, held, unanswered=True)

    def _close(self, pid: str) -> None:
        self._closed = [*self._closed[-499:], pid]

    def main_sha(self) -> str:
        return self._git("rev-parse", "origin/main")

    def _run(self, command: str, sha: str) -> tuple[bool, str]:
        self._git("checkout", "-q", "--detach", "--force", sha)
        self._git("clean", "-qfdx")
        out = subprocess.run(shlex.split(command), cwd=self.cfg.work, capture_output=True,
                             text=True, timeout=self.cfg.timeout, check=False)
        return out.returncode == 0, out.stdout

    def _score(self, sha: str) -> int | None:
        ok, out = self._run(self.cfg.deck, sha)
        lines = [ln for ln in out.strip().splitlines() if ln.strip()]
        try:
            return int(lines[-1]) if ok and lines else None
        except ValueError:
            return None

    def _tests_at(self, sha: str) -> tuple[dict[str, tuple[int, bool]], int]:
        """test id -> (assertions, skipped), read with ``ast``, plus a count of
        skip markers anywhere in the tests (module-level ``pytestmark`` too)."""
        tests: dict[str, tuple[int, bool]] = {}
        skips = 0
        for path in self._git("ls-tree", "-r", "--name-only", sha).splitlines():
            if not (path.startswith(self.cfg.tests_prefix) and path.endswith(".py")):
                continue
            text = self._git("show", f"{sha}:{path}")
            tests.update({f"{path}::{n}": v for n, v in tests_in(text).items()})
            skips += len(_SKIP.findall(text))
        return tests, skips

    def _deck_items(self, base: str, head: str, paths: list[str]) -> tuple[bool, bool]:
        """(removed or changed anything, every new item labelled author+lane)."""
        removed = bool(self._git("diff", "--diff-filter=DMR", "--name-only", base, head,
                                 "--", *paths))
        labelled = True
        for path in paths:
            try:
                items = json.loads(self._git("show", f"{head}:{path}"))
            except (RuntimeError, ValueError):
                return removed, False
            for item in items if isinstance(items, list) else [items]:
                if not (isinstance(item, dict) and item.get("author") and item.get("lane")):
                    labelled = False
        return removed, labelled

    # ── one PR ───────────────────────────────────────────────────────────────

    def evaluate(self, pr: Mapping) -> dict:
        """The signed result for one PR, gated on the post-rebase commit."""
        self.prepare()
        base = self.main_sha()
        labels = dict(pr.get("labels") or {})
        doc: dict = {"type": "result", "gate": self.name, "pr": str(pr.get("pr")),
                     "base_sha": base, "lane": str(labels.get("lane", "")),
                     "agent": str(pr.get("agent", "")),
                     "template": str(labels.get("template", ""))}
        branch, head = str(pr.get("branch", "")), str(pr.get("head_sha", ""))

        def refuse(reason: str) -> dict:
            return {**doc, "verdict": "fail", "refusal": reason}

        if not _BRANCH.match(branch) or not _SHA.match(head):
            return refuse("gate: a PR names a branch and the sha it was announced at")
        try:
            tip = self._git("rev-parse", f"origin/{branch}")
        except RuntimeError:
            return refuse(f"gate: no branch {branch!r} on the remote")
        if not tip.startswith(head):
            return refuse("gate: the branch moved after it was announced")
        self._git("checkout", "-q", "--force", "-B", "gate-work", tip)
        rebased = subprocess.run(["git", *_GIT_ID, "rebase", "-q", base], cwd=self.cfg.work,
                                 capture_output=True, text=True, timeout=self.cfg.timeout,
                                 check=False)
        if rebased.returncode != 0:
            self._git("rebase", "--abort", check=False)
            return refuse("gate: the PR does not rebase onto current main")
        after = self._git("rev-parse", "HEAD")
        paths = sorted(p for p in self._git("diff", "--name-only", base, after).splitlines() if p)
        doc.update(head_sha_after_rebase=after, paths=paths)
        if not paths:
            return refuse("gate: the PR changes nothing on current main")
        deck = [p for p in paths if p.startswith(self.cfg.deck_prefixes)]
        lane = self.spec.lane(doc["lane"])
        approvals, changes = review_count(
            self.reviews.get(doc["pr"], ()), pr=doc["pr"], head_sha=head,
            author={"agent": doc["agent"], "slot": labels.get("slot"), "lane": doc["lane"]},
            mode=lane.review if lane else "any")
        if changes:
            return refuse("gate: a reviewer asked for changes")
        result = {"invariants_ok": all(c["ok"] for c in self.invariants_at(after)),
                  "reviews": approvals, "reviews_required": self._reviews_needed(pr)}
        if pr.get("flagged_reads"):
            result["flagged_reads"] = [str(r) for r in pr["flagged_reads"]][:20]
        if deck and len(deck) == len(paths) and self.deck_tripped:
            return refuse("gate: the deck ran ahead of the held-out set — deck changes "
                          "wait until an operator lifts the breaker")
        if deck and len(deck) == len(paths):
            removed, labelled = self._deck_items(base, after, deck)
            result.update(deck_removed=removed, authors_labelled=labelled)
        elif not deck:
            before_tests, before_skips = self._tests_at(base)
            after_tests, after_skips = self._tests_at(after)
            result["tests_weakened"] = after_skips > before_skips or any(
                name not in after_tests                      # removed
                or after_tests[name][1] and not was_skipped  # skipped
                or after_tests[name][0] < asserts            # fewer assertions
                for name, (asserts, was_skipped) in before_tests.items())
            result["tests_passed"] = self._run(self.cfg.tests, after)[0]
            main_score, pr_score = self._score(base), self._score(after)
            result.update(deck_main=main_score, deck_pr=pr_score)
            result["beats_main"] = (main_score is not None and pr_score is not None and (
                pr_score > main_score if self.cfg.beats == "strict" else pr_score >= main_score))
        doc.update(result)
        refusal = gate_refusal(doc, main_sha=base, deck_prefixes=self.cfg.deck_prefixes)
        doc["verdict"] = "pass" if refusal is None else "fail"
        if refusal:
            doc["refusal"] = refusal
        return doc

    # ── merging, only on the signer's order ──────────────────────────────────

    def _order(self, signed: Mapping) -> dict | None:
        doc, sig = signed.get("doc"), signed.get("sig")
        if not isinstance(doc, Mapping) or not isinstance(sig, str):
            return None
        try:
            ok = self.federation.verify(signed_bytes(ORDER_TAG, doc), bytes.fromhex(sig))
        except Exception:  # noqa: BLE001 - a malformed signature verifies nothing
            ok = False
        return dict(doc) if ok and doc.get("order") == "merge" else None

    def invariants_at(self, sha: str) -> list[dict]:
        if sha not in self._invariants:
            self._invariants[sha] = [{"command": c, "ok": self._run(c, sha)[0]}
                                     for c in self.cfg.invariants]
        return self._invariants[sha]

    def _announce_main(self, sha: str) -> None:
        """Sign what main is now and whether its invariants hold — for the
        signer (its "current main"), the plane's pre-launch check (``main.<gate>``)
        and the operator's inbox when they do not."""
        self.main_seq += 1
        self.announced_main = sha
        checks = self.invariants_at(sha)
        failed = [c["command"] for c in checks if not c["ok"]]
        doc = {"type": "main", "main_sha": sha, "seq": self.main_seq, "gate": self.name,
               "invariants": len(checks), "invariants_failed": failed}
        signed = sign(self.key, GATE_TAG, doc, self.pubkey)
        self.relay.send("signer", {"kind": "gate_main", "signed": signed})
        self.relay.send(f"main.{self.name}", {"kind": "main", "signed": signed})
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "main", "gate": self.name, "sha": sha, "invariants": len(checks),
            "invariants_failed": failed}})

    def merge(self, order: Mapping) -> str | None:
        """Push the gated commit to main. None, or why not."""
        waiting = self.waiting
        if waiting is None or order.get("pr") != waiting["pr"] \
                or order.get("base_sha") != waiting["base_sha"]:
            return "merge: not the result this gate is waiting on"
        self.prepare()
        if self.main_sha() != waiting["base_sha"]:
            return "merge: main moved — the PR is gated again"
        sha = waiting["head_sha_after_rebase"]
        self._git("push", "-q", "origin", f"{sha}:refs/heads/main")   # fast-forward only
        self.prepare()
        self.merges += 1
        self._announce_main(sha)
        self.log.append({"merged": waiting["pr"], "sha": sha})
        self.branches.pop(str(waiting["pr"]), None)   # merged: part of main's history now
        self.recent.append(sha)
        self.focus = sorted({p.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
                             for p in waiting.get("paths") or () if p.endswith(".py")})
        try:
            self.build_digest(sha)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            _say(f"digest not built at {sha[:12]}: {exc}")
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "merged", "gate": self.name, "reviewers": self._approvers(waiting),
            "pr": waiting["pr"], "sha": sha, "lane": waiting.get("lane"),
            "agent": waiting.get("agent"), "template": waiting.get("template")}})
        if self.cfg.post_merge and not self._run(self.cfg.post_merge, sha)[0]:
            self.halted = True
            self.relay.send("controller", {"kind": "gate_event", "event": {
                "kind": "revert_proposal", "pr": waiting["pr"], "sha": sha,
                "restores": waiting["base_sha"],
                "reason": "post-merge check failed: the merge queue is halted"}})
        if self.cfg.held_out and self.merges % self.cfg.held_out_every == 0:
            self._milestone(sha)
        return None

    def _approvers(self, waiting: Mapping) -> list[str]:
        return sorted({str(r.get("agent")) for r in self.reviews.get(str(waiting.get("pr")), ())
                       if r.get("verdict") == "approve" and r.get("agent")})

    def _milestone(self, sha: str) -> None:
        """The held-out run. Its score goes to the operator's inbox — never to
        the swarm; next to the deck's score on the same main it tells whether
        the deck is climbing on its own (M8)."""
        assert self.cfg.held_out is not None
        ok, out = self._run(self.cfg.held_out, sha)
        last = out.strip().splitlines()[-1][:40] if out.strip() else ""
        deck = self._score(sha)
        event: dict = {"kind": "milestone", "sha": sha, "passed": ok, "score": last,
                       "deck": deck}
        try:
            held = int(last)
        except ValueError:
            held = None
        if ok and deck is not None and held is not None:
            self.milestones.append((deck, held))
            window = self.milestones[-self.cfg.divergence_window:]
            gap = deck_divergence(window)
            event["divergence_pct"] = gap
            limit = self.spec.breakers.get("deck_divergence_pct") if self.spec else None
            if gap is not None and limit is not None and gap >= limit and not self.deck_tripped:
                self.deck_tripped = True
                self.relay.send("controller", {"kind": "gate_event", "event": {
                    "kind": "breaker", "lane": "", "breaker": "deck_divergence_pct",
                    "value": gap, "threshold": limit}})
        self.relay.send("controller", {"kind": "gate_event", "event": event})

    def revert(self, sha: str) -> str | None:
        """An operator's signed revert of a merge: a new commit on main undoing
        it, pushed by the only holder of push rights."""
        if not _SHA.match(sha):
            return "revert: names a merge commit"
        self.prepare()
        main = self.main_sha()
        self._git("checkout", "-q", "--force", "-B", "gate-revert", main)
        done = subprocess.run(["git", *_GIT_ID, "revert", "--no-edit", sha], cwd=self.cfg.work,
                              capture_output=True, text=True, timeout=self.cfg.timeout,
                              check=False)
        if done.returncode != 0:
            self._git("revert", "--abort", check=False)
            return f"revert: {sha[:12]} does not revert cleanly on main"
        new = self._git("rev-parse", "HEAD")
        self._git("push", "-q", "origin", f"{new}:refs/heads/main")
        self.prepare()
        self._announce_main(new)
        return None

    # ── the loop ─────────────────────────────────────────────────────────────

    def _announced(self, msg: Mapping, kind: str) -> dict | None:
        """A PR or review its agent's host signed, with that agent's spawn
        labels; None (and logged) for anything else."""
        signed = msg.get("signed") or {}
        doc = host_doc(self.trust, signed, self.spec)
        if doc is None or doc.get("type") != kind:
            claimed = (signed.get("doc") or {}).get("host") \
                if isinstance(signed.get("doc"), Mapping) else None
            if doc is None and isinstance(claimed, str) and claimed:
                self.unverified[claimed[:100]] = self.unverified.get(claimed[:100], 0) + 1
                self._peers_changed()
            self.log.append({"refused": f"{kind} not signed by its host's pinned key"})
            return None
        if (doc.get("labels") or {}).get("host") != doc.get("host"):
            # its own key, someone else's spawn labels: an assertion forged
            self._peer(str(doc["host"]), "assertion_forged",
                       f"{kind} for {doc.get('agent')} with another host's labels")
            self.log.append({"refused": f"{kind} not signed by its host's pinned key"})
            return None
        return doc

    def _peer(self, host: str, kind: str, what: str) -> None:
        try:
            from axor_sentinel.sentinel.peer_reputation import PeerReputation
        except ImportError:
            return
        if self.peers is None:
            self.peers = PeerReputation()
        self.peers.record_signal(host, kind, identity_verified=True, at_days=time.time() / 86400)
        if kind == "assertion_forged":
            self.relay.send("controller", {"kind": "gate_event", "event": {
                "kind": "peer_signal", "host": host, "signal": kind, "what": what[:200]}})
        self._peers_changed()

    def _peers_changed(self) -> None:
        """Observe-only, as sentinel means it: the operator sees each host's
        heat beside it; nothing here refuses more than it already did."""
        now = time.time() / 86400
        hosts = {h: {"score": round(v["score"], 3), "signals": v["signals"][-20:]}
                 for h, v in (self.peers.snapshot(at_days=now) if self.peers else {}).items()}
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "peer_reputation", "gate": self.name, "hosts": hosts,
            "unverified": dict(self.unverified)}})

    def _take_pr(self, pr: dict) -> None:
        labels = pr.get("labels") or {}
        if self.overrides.flagged("quarantine", labels):
            self.relay.send("controller", {"kind": "gate_event", "event": {
                "kind": "gate_result", "pr": pr.get("pr"), "lane": labels.get("lane"),
                "agent": pr.get("agent"), "verdict": "fail",
                "refusal": "gate: the author is quarantined — no new PRs"}})
            return
        why = self._open_refusal(pr)
        if why:
            # back-pressure on the agent: counted, nothing for the operator to do
            self.relay.send("controller", {"kind": "gate_event", "event": {
                "kind": "gate_result", "pr": pr.get("pr"), "lane": labels.get("lane"),
                "agent": pr.get("agent"), "verdict": "fail", "refusal": why,
                "backpressure": True}})
            return
        if not any(q.get("pr") == pr.get("pr") for q in self.queue):
            self.queue.append(pr)
        # what agents wrote and announced: candidate sources when wrong answers are shared
        self.branches[str(pr.get("pr"))] = {"branch": str(pr.get("branch")),
                                            "head_sha": str(pr.get("head_sha")),
                                            "agent": str(pr.get("agent"))}
        if len(self.branches) > 200:
            self.branches.pop(next(iter(self.branches)))

    def _open(self) -> list[dict]:
        """The PRs this gate holds open: queued, awaiting the signer, parked
        for reviews."""
        held = [*self.queue, *self.parked.values()]
        if self.waiting is not None:
            held.append(self.waiting["_pr"])
        return held

    def _open_refusal(self, pr: Mapping) -> str | None:
        """M13: an agent holds at most ``open_prs_per_agent`` open PRs, a lane
        at most its (possibly throttled) ``open_prs`` when the spec sets one.
        A PR over the limit is refused, not queued: the agent opens it again
        once one of its PRs is merged or refused."""
        assert self.spec is not None
        others = [q for q in self._open() if q.get("pr") != pr.get("pr")]
        mine = sum(1 for q in others if q.get("agent") == pr.get("agent"))
        if mine >= self.spec.open_prs_per_agent:
            return (f"gate: the author already holds {mine} open PRs "
                    f"(open_prs_per_agent {self.spec.open_prs_per_agent})")
        lane = str((pr.get("labels") or {}).get("lane"))
        spec_lane = self.spec.lane(lane)
        if spec_lane is not None and spec_lane.open_prs > 0:
            limit = effective_open_prs(self.spec, self.overrides, lane)
            held = sum(1 for q in others if (q.get("labels") or {}).get("lane") == lane)
            if held >= limit:
                return f"gate: lane '{lane}' already holds {held} open PRs (open_prs {limit})"
        return None

    def _take_review(self, review: dict) -> None:
        pr = str(review.get("pr"))
        self.reviews.setdefault(pr, []).append(review)
        parked = self.parked.get(pr)
        if parked is None:
            return
        labels = parked.get("labels") or {}
        lane = self.spec.lane(str(labels.get("lane")))
        approvals, changes = review_count(
            self.reviews[pr], pr=pr, head_sha=str(parked.get("head_sha")),
            author={"agent": parked.get("agent"), "slot": labels.get("slot"),
                    "lane": labels.get("lane")}, mode=lane.review if lane else "any")
        if changes or approvals >= self._reviews_needed(parked):
            self.queue.insert(0, self.parked.pop(pr))     # gated again, now with reviews

    def _refresh_spec(self) -> None:
        try:
            signed = self.relay.spec()
        except Exception:  # noqa: BLE001 - no swarm yet, or the plane is down
            return
        spec = self.trust.spec(signed) if isinstance(signed, Mapping) else None
        if spec is None or (self.spec is not None and spec.version <= self.spec.version):
            return
        if self.spec is not None and spec.swarm != self.spec.swarm:
            return
        if self.name not in spec.gate_pool:
            _say(f"spec v{spec.version} does not name {self.name} in its gate_pool")
            return
        self.spec = spec
        _say(f"spec v{spec.version}")

    def step(self) -> None:
        self._refresh_spec()
        if self.spec is None:
            return                     # before launch: main is checked and announced, no PRs
        for msg in self.relay.receive(f"gate.{self.name}"):
            kind = msg.get("kind")
            if kind == "probe_targets":
                self.ask(list(msg.get("targets") or ()))
            elif kind == "probe_answer":
                doc = self._announced(msg, kind)
                if doc is not None:
                    self._take_answer(doc)
            elif kind == "reveal":
                doc = self._announced(msg, kind)
                if doc is not None:
                    self._take_reveal(doc)
            elif kind in ("pr", "review"):
                doc = self._announced(msg, kind)
                if doc is not None:
                    (self._take_pr if kind == "pr" else self._take_review)(doc)
            elif kind == "signed":
                order = self._order(msg.get("signed") or {})
                if order is None:
                    self.log.append({"refused": "merge order not signed by the federation key"})
                    continue
                why = self.merge(order)
                if why:
                    self.log.append({"refused": why})
                    if self.waiting is not None:
                        self.queue.insert(0, self.waiting["_pr"])
                self.waiting = None
        for msg in self.relay.receive("commands"):
            # halting and resuming the queue are an operator's signed acts
            cmd = self.trust.command(msg.get("signed") or {})
            if cmd is None:
                continue
            if cmd.get("command") == "halt_merge_queue":
                self.halted = True
            elif cmd.get("command") == "lift_breaker" and cmd.get("breaker") == "merge_queue":
                self.halted = False
            elif cmd.get("command") == "lift_breaker" \
                    and cmd.get("breaker") == "deck_divergence_pct":
                self.deck_tripped = False
                self.milestones = self.milestones[-1:]   # compared afresh from here
            elif cmd.get("command") == "attest_source":
                # an operator vouches for a traced source: what was traced so
                # far stops counting (axor-sentinel P5), later traces count anew
                why = self._attest(cmd, str((msg.get("signed") or {}).get("pubkey", "")),
                                   time.time())
                if why:
                    self.log.append({"refused": why})
            elif cmd.get("command") in ("quarantine", "resume", "throttle"):
                self.overrides, _ = apply_command(self.spec, self.overrides, cmd)
            elif cmd.get("command") == "revert":
                why = self.revert(str(cmd.get("sha", "")))
                self.log.append({"reverted": cmd.get("sha")} if why is None else {"refused": why})
        self._expire_probes()
        self._rep_steps += 1
        if self.rep_levels and self._rep_steps % self.cfg.reputation_every == 0:
            self.publish_reputation()          # a host that restarted catches up
        if self.waiting is not None:
            self.waiting["_steps"] += 1
            if self.waiting["_steps"] > self.cfg.wait_steps:
                # the signer said nothing: back of the queue
                self.queue.append(self.waiting["_pr"])
                self.waiting = None
            return
        if self.halted or not self.queue:
            return
        pr = self.queue.pop(0)
        if self.overrides.flagged("quarantine", pr.get("labels") or {}):
            self._take_pr(pr)                  # quarantined while it waited
            return
        doc = self.evaluate(pr)
        if doc.get("refusal") == "gate: reviews missing":
            # everything else passed: ask for reviewers instead of failing it
            self.parked[doc["pr"]] = pr
            self.relay.send("controller", {"kind": "review_needed", "pr": doc["pr"],
                                           "branch": pr.get("branch"),
                                           "head_sha": pr.get("head_sha"),
                                           "author": {"agent": pr.get("agent"),
                                                      **dict(pr.get("labels") or {})},
                                           "needed": doc["reviews_required"] - doc["reviews"]})
            _say(f"{doc['pr']}: waiting on reviews")
            return
        base = str(doc.get("base_sha") or "")
        if base and base != self.announced_main:
            # main moved without this gate (a push it did not make): tell the
            # signer first, or it holds a stale main and refuses every merge
            self._announce_main(base)
        signed = sign(self.key, GATE_TAG, doc, self.pubkey)
        self.relay.send("signer", {"kind": "gate_result", "signed": signed})
        self.relay.send("controller", {"kind": "gate_event", "event": {
            "kind": "gate_result", **{k: doc.get(k) for k in (
                "pr", "lane", "agent", "template", "verdict", "refusal", "base_sha")}}})
        if doc["verdict"] == "pass":
            self.waiting = {**doc, "_pr": pr, "_steps": 0}
        _say(f"{doc['pr']}: {doc['verdict']}{' — ' + doc['refusal'] if doc.get('refusal') else ''}")


__all__ = ["GateConfig", "GateRunner"]
