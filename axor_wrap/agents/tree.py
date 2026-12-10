"""A tree of coding agents, run under the kernel.

``axor.tree.yaml`` names the nodes — which agent, which model, how many, what
they may do, what they hand on::

    task: Add rate limiting to the auth module
    nodes:
      plan:
        agent: claude-code
        model: claude-fable-5-2
        out: plan                 # {"steps": [...], "questions": [...]}
      read:
        agent: codex
        model: luna
        count: 5                  # five readers, in parallel
        access: read              # look, never change
        shard: plan.questions     # each takes its share of the planner's questions
        out: findings             # checked against the files each one opened
      impl:
        agent: claude-code
        model: claude-opus-5-5
        after: [read]             # default: the node before it

Nothing here is a second orchestration engine. The tree runs as ONE governed
session whose root is a deterministic executor: for each stage it issues the
kernel's own ``spawn_child`` — a batch when a stage has several children — and
each node is a declared child role (axor_core.contracts.roles). So every child
is gated like any spawn (capability, role, model switch, taint of the task it is
handed, the parent's ceiling), the trace records the tree from the spawns, and a
reader's findings are checked by the kernel before the next stage sees them.
"""
from __future__ import annotations

import dataclasses
import json
import os
import uuid
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

from axor_wrap.agents.events import AGENTS

OUTS = ("text", "plan", "findings")
MAX_COUNT = 8


# how axor-core hands a parent a child whose acceptance check failed
REJECTED = "[child rejected by acceptance"


class TreeSpecError(ValueError):
    pass


@dataclass
class NodeSpec:
    name: str
    agent: str
    model: str = ""
    count: int = 1
    access: str = "write"          # write | read
    out: str = "text"              # text | plan | findings
    after: list[str] = field(default_factory=list)
    prompt: str = ""
    shard: str = ""                # "<plan node>.questions"
    timeout: float = 1800.0
    command: list[str] | None = None
    context_tokens: int = 8000     # how much of its ancestors' output is pushed
    accept: Any = None             # AcceptConfig: the parent's own check of each child
    swarm: str = "governed"        # none | opaque | governed: its agent's own subagents


@dataclass
class TreeSpec:
    task: str
    nodes: list[NodeSpec]

    def node(self, name: str) -> NodeSpec:
        return next(n for n in self.nodes if n.name == name)

    def stages(self) -> list[list[NodeSpec]]:
        """Topological levels: a node runs in the first stage after all it
        waits for."""
        level: dict[str, int] = {}
        for node in self.nodes:  # declaration order is already dependency order
            level[node.name] = 1 + max((level[a] for a in node.after), default=-1)
        out: list[list[NodeSpec]] = [[] for _ in range(max(level.values()) + 1)]
        for node in self.nodes:
            out[level[node.name]].append(node)
        return out

    def ancestors(self, name: str) -> list[str]:
        seen: list[str] = []
        stack = list(self.node(name).after)
        while stack:
            a = stack.pop()
            if a not in seen:
                seen.append(a)
                stack += self.node(a).after
        return [n.name for n in self.nodes if n.name in seen]


def parse_tree(data: dict) -> TreeSpec:
    if not isinstance(data, dict) or not isinstance(data.get("task"), str) or not data["task"]:
        raise TreeSpecError("a tree needs a task (text)")
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, dict) or not raw_nodes:
        raise TreeSpecError("a tree needs nodes: {name: {agent: …}}")
    nodes: list[NodeSpec] = []
    previous = ""
    for name, raw in raw_nodes.items():
        if not isinstance(raw, dict):
            raise TreeSpecError(f"node {name!r} must be a mapping")
        unknown = set(raw) - {f.name for f in dataclasses.fields(NodeSpec)} - {"name"}
        if unknown:
            raise TreeSpecError(f"node {name!r}: unknown keys {sorted(unknown)}")
        after = raw.get("after", [previous] if previous else [])
        after = [after] if isinstance(after, str) else list(after)
        node = NodeSpec(
            name=str(name), agent=str(raw.get("agent", "")), model=str(raw.get("model", "")),
            count=int(raw.get("count", 1)), access=str(raw.get("access", "write")),
            out=str(raw.get("out", "text")), after=after, prompt=str(raw.get("prompt", "")),
            shard=str(raw.get("shard", "")), timeout=float(raw.get("timeout", 1800)),
            command=list(raw["command"]) if raw.get("command") else None,
            context_tokens=int(raw.get("context_tokens", 8000)),
            accept=_accept(raw.get("accept"), str(name)),
            swarm=str(raw.get("swarm", "governed")),
        )
        _check(node, [n.name for n in nodes], nodes)
        nodes.append(node)
        previous = node.name
    return TreeSpec(task=data["task"], nodes=nodes)


def _accept(raw: object, name: str):  # noqa: ANN202 - AcceptConfig | None
    from axor_wrap.agents.accept import AcceptError, parse_accept

    try:
        return parse_accept(raw, name)
    except (AcceptError, ValueError) as exc:
        raise TreeSpecError(str(exc)) from None


def _check(node: NodeSpec, earlier: list[str], nodes: list[NodeSpec]) -> None:
    from axor_core.contracts.roles import ChildRole

    try:
        ChildRole(node.name)
    except ValueError as exc:
        raise TreeSpecError(str(exc)) from None
    if node.agent not in AGENTS and not node.command:
        raise TreeSpecError(f"node {node.name!r}: agent must be one of {', '.join(AGENTS)} "
                            "(or give a command)")
    if node.context_tokens < 0:
        raise TreeSpecError(f"node {node.name!r}: context_tokens cannot be negative")
    if not 1 <= node.count <= MAX_COUNT:
        raise TreeSpecError(f"node {node.name!r}: count must be 1..{MAX_COUNT}")
    if node.access not in ("read", "write"):
        raise TreeSpecError(f"node {node.name!r}: access is read or write")
    if node.swarm not in ("none", "opaque", "governed"):
        raise TreeSpecError(f"node {node.name!r}: swarm is none, opaque or governed")
    if node.out not in OUTS:
        raise TreeSpecError(f"node {node.name!r}: out is one of {', '.join(OUTS)}")
    for a in node.after:
        if a not in earlier:
            raise TreeSpecError(f"node {node.name!r} waits for {a!r}, which is not "
                                "declared before it")
    if node.shard:
        source, _, key = node.shard.partition(".")
        if key != "questions" or source not in earlier or \
                next(n for n in nodes if n.name == source).out != "plan":
            raise TreeSpecError(f"node {node.name!r}: shard is '<plan node>.questions' "
                                "for a node declared before it with out: plan")


def load_tree(path: str | Path) -> TreeSpec:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:
            raise TreeSpecError("YAML trees need PyYAML (pip install pyyaml); "
                                "or write the tree as .json / .toml") from None
        data = yaml.safe_load(text)
    elif path.suffix == ".toml":
        import tomllib

        data = tomllib.loads(text)
    else:
        data = json.loads(text)
    return parse_tree(data)


# ── what each node is told ────────────────────────────────────────────────────

_PLAN_ASK = (
    "You are the planner. Do not change any file. Answer with one JSON object: "
    '{"steps": ["…"], "questions": ["…"]} — steps to implement the task, and '
    "questions to answer from the codebase before implementing (what to look up, "
    "where). Nothing outside the JSON.")
_FINDINGS_ASK = (
    "You are a reader. Investigate by reading the code; change nothing. Answer with "
    'one JSON object: {"findings": [{"claim": "…", "file": "path", "line": 0}]}. '
    "Only claim what you saw in a file you opened, and name that file — a finding "
    "naming a file you did not open is marked unverified.")


def node_prompt(spec: TreeSpec, node: NodeSpec, index: int, store: Any,
                failures: dict | None = None) -> tuple[str, dict]:
    """(prompt, flow) for one run of ``node``: its task, the context its
    ancestors left — ranked for its part, within its budget, untrusted withheld
    — and what it must answer with. ``flow`` says what was pushed, pointed to
    and withheld, and the answers the pushed items were cut from."""
    ancestors = spec.ancestors(node.name)
    mine: list[str] = []
    if node.shard:
        questions = store.questions(node.shard.partition(".")[0])
        mine = questions[index::node.count]
    plan_text = " ".join(i.text for i in store.items.values()
                         if i.kind == "plan" and i.node in ancestors)
    flow = store.compose(ancestors, " ".join([node.prompt, *mine, plan_text]),
                         node.context_tokens)
    parts = [f"Task: {spec.task}"]
    pushed = flow["pushed"]
    plans = [i for i in pushed if i.kind == "plan"]
    findings = [i for i in pushed if i.kind == "finding"]
    texts = [i for i in pushed if i.kind == "text"]
    for item in plans:
        parts.append(f"Plan ({item.ref}):\n{item.text}")
    if findings:
        parts.append("Findings (verified = the reader opened that file; check an "
                     "unverified one before relying on it):\n"
                     + "\n".join(f"- {i.ref} {i.headline()}" for i in findings))
    for item in texts:
        parts.append(f"From {item.ref}:\n{item.text}")
    if flow["pointers"]:
        parts.append("More from earlier nodes, by ref — pull what you need with the "
                     "axor_context tool (get(ref), search(query)):\n"
                     + "\n".join(i.pointer() for i in flow["pointers"]))
    if flow["withheld"]:
        parts.append("Withheld — these came from a node that read untrusted content "
                     "(the web, or a run nobody could govern). Pull one only if you must; "
                     "it is marked untrusted in your session: "
                     + ", ".join(i.ref for i in flow["withheld"]))
    for name in ancestors:
        failed = (failures or {}).get(name)
        if failed:
            parts.append(f"Note: {len(failed)} run(s) of {name} did not complete "
                         f"({failed[0]}).")
    if mine:
        parts.append("Your questions:\n" + "\n".join(f"- {q}" for q in mine))
    if node.prompt:
        parts.append(node.prompt)
    if node.out == "plan":
        parts.append(_PLAN_ASK)
    elif node.out == "findings":
        parts.append(_FINDINGS_ASK)
    return "\n\n".join(parts), flow


# ── the root: issues the spawns ───────────────────────────────────────────────

class _Bus:
    def __init__(self) -> None:
        self.results: dict[str, Any] = {}

    def push(self, tool_use_id: str, result: Any) -> None:
        self.results[tool_use_id] = result


class TreeExecutor(Invokable):
    """The tree's root node. Deterministic: it decides nothing a model would —
    it issues each stage's spawns and passes results on, through the store."""

    def __init__(self, spec: TreeSpec, store: Any, plane: Any = None) -> None:
        self.spec = spec
        self.store = store
        self.plane = plane
        self.outputs: dict[str, list[dict]] = {}
        self.flow: dict[str, dict] = {}
        self.excised: list[str] = []
        self.status = "running"
        # each run of each node, by index: its plane node id once it started
        self.runs: dict[str, dict[int, dict]] = {n.name: {} for n in spec.nodes}
        # passes the root's pause / stop to running nodes (the local sidecar)
        self.hold: Any = None
        self.on_stage_done: Any = None   # after each stage (plan W3 acceptances)
        self.poll = 1.0
        # prompt → the runs it was issued for, in order (identical prompts —
        # readers with no questions to share out — are told apart by order)
        self._asked: dict[str, list[tuple[str, int]]] = {}
        self._bus = _Bus()
        self._seq = 0
        self._sent = 0
        self._latest: dict | None = None
        self._send_lock: Any = None

    # ── the Control-Plane view ───────────────────────────────────────────────

    def note_start(self, node_id: str, task: str) -> None:
        """A child started (its executor says so, with the kernel's node id)."""
        queue = self._asked.get(task)
        if not queue:
            return
        name, i = queue.pop(0)
        self.runs[name][i] = {"index": i, "node_id": node_id, "status": "running"}
        self.publish()

    def note_exit(self, node_id: str, exit_: dict) -> None:
        """Plan L5: a child's process ended under this runner — the one
        party that may tell the plane the node is gone (a node's own claim to
        have exited is not taken)."""
        emit = getattr(self.plane, "emit", None)
        if emit is None:
            return
        emit([{"kind": "node_exited", "payload": {
            "child_node_id": node_id, "returncode": exit_.get("returncode"),
            "observed_by": exit_.get("observed_by", "runner")}}])

    def snapshot(self) -> dict:
        nodes = {}
        for n in self.spec.nodes:
            # copies: a snapshot already handed to the plane must not change
            runs = {i: dict(r) for i, r in self.runs.get(n.name, {}).items()}
            for out in self.outputs.get(n.name, []):
                entry = runs.setdefault(out["index"], {"index": out["index"]})
                entry["status"] = out.get("status", "ok")
                if out.get("reason"):
                    entry["reason"] = str(out["reason"])[:300]
                if n.out == "findings" and out.get("status") == "ok":
                    try:
                        checked = json.loads(out["output"])
                        entry["verified"] = checked.get("verified", 0)
                        entry["unverified"] = checked.get("unverified", 0)
                    except (ValueError, TypeError, AttributeError):
                        pass
            nodes[n.name] = {"agent": n.agent, "model": n.model, "count": n.count,
                             "access": n.access, "out": n.out, "after": n.after,
                             "runs": [runs[i] for i in sorted(runs)]}
        items = [{"ref": i.ref, "node": i.node, "kind": i.kind,
                  "headline": i.headline()[:300], "file": i.file, "line": i.line,
                  "verified": i.verified, "untrusted": i.untrusted, "excised": i.excised}
                 for i in self.store.items.values()]
        return {"task": self.spec.task, "status": self.status,
                "stages": [[n.name for n in s] for s in self.spec.stages()],
                "nodes": nodes, "items": items, "flow": self.flow,
                "excised": self.excised}

    def publish(self, final: bool = False) -> None:
        """Send the snapshot. The final one is waited for (``deliver``), so the
        plane does not keep showing a finished tree as running."""
        post = getattr(getattr(self.plane, "connector", None), "post_tree", None)
        send = getattr(self.plane, "deliver" if final else "submit", None) \
            or getattr(self.plane, "submit", None)
        if post is None or send is None:
            return
        # Sent one at a time, newest wins: posted side by side, six readers
        # starting at once raced each other to the plane, and an older
        # snapshot landing last hid the readers — or put a finished tree back
        # to "running" for good.
        self._seq += 1
        self._latest = {**self.snapshot(), "seq": self._seq}
        send(lambda: self._send_latest(post))

    async def _send_latest(self, post: Any) -> None:  # noqa: ANN401 - the connector's post_tree
        import asyncio

        if self._send_lock is None:
            self._send_lock = asyncio.Lock()   # made on the link's own loop
        async with self._send_lock:
            snap = self._latest
            if snap is None or snap["seq"] <= self._sent:
                return                          # a newer one already went
            await post(snap)
            self._sent = snap["seq"]

    def get_bus(self) -> _Bus:
        return self._bus

    def _failures(self) -> dict[str, list[str]]:
        return {name: [o.get("reason", "failed") for o in outs if o.get("status") != "ok"]
                for name, outs in self.outputs.items()}

    def _take_excision(self) -> None:
        """An operator's cut from the Control Plane, applied before the next
        stage is told anything."""
        take = getattr(self.plane, "take_excision", None)
        if take is None:
            return
        directive = take(self.store.provenance_map())
        if directive is not None:
            self.excised += self.store.excise(list(directive.target_refs))

    # ── the root's controls ──────────────────────────────────────────────────

    def _posture(self) -> str:
        get = getattr(self.plane, "posture", None)
        try:
            return str(get()) if get is not None else "running"
        except Exception:  # noqa: BLE001 - a plane outage never stops the tree
            return "running"

    def _running_nodes(self) -> list[str]:
        return [r["node_id"] for runs in self.runs.values() for r in runs.values()
                if r.get("node_id") and r.get("status") == "running"]

    async def _gate(self) -> bool:
        """Before a stage: wait out a pause; False once the tree is stopped."""
        import asyncio

        while True:
            state = self._posture()
            if state == "stopped":
                return False
            if state != "paused":
                if self.status == "paused":
                    self.status = "running"
                    self.publish()
                return True
            if self.status != "paused":
                self.status = "paused"
                self.publish()
            await asyncio.sleep(self.poll)

    async def _watch(self) -> None:
        """During a stage: the root's pause / stop reaches the nodes running."""
        import asyncio

        said = "running"
        while True:
            state = self._posture()
            if state != said and self.hold is not None:
                try:
                    self.hold(self._running_nodes(), state)
                except Exception:  # noqa: BLE001 - the sidecar may be gone
                    pass
                said = state
                if state in ("paused", "stopped") or self.status == "paused":
                    self.status = state
                    self.publish()
            await asyncio.sleep(self.poll)

    def _stop_rest(self, stages: list) -> None:
        """Stopped: what was not run is said so, not left looking pending."""
        for stage in stages:
            for node in stage:
                done = {o["index"] for o in self.outputs.get(node.name, [])}
                for i in range(node.count):
                    if i not in done:
                        self.outputs.setdefault(node.name, []).append(
                            {"index": i, "status": "stopped",
                             "reason": "the tree was stopped from the Control Plane"})
        self.status = "stopped"
        self.publish()

    async def stream(self, envelope: Any) -> AsyncIterator[ExecutorEvent]:
        import asyncio

        from axor_wrap.agents.runners import STOPPED

        stages = self.spec.stages()
        for k, stage in enumerate(stages):
            if not await self._gate():
                self._stop_rest(stages[k:])
                break
            self._take_excision()
            asked: list[tuple[NodeSpec, int]] = []
            children: list[dict] = []
            for node in stage:
                for i in range(node.count):
                    prompt, flow = node_prompt(self.spec, node, i, self.store,
                                               self._failures())
                    self.flow[f"{node.name}#{i}"] = {
                        "pushed": [x.ref for x in flow["pushed"]],
                        "pointers": [x.ref for x in flow["pointers"]],
                        "withheld": [x.ref for x in flow["withheld"]],
                        "tokens": flow["tokens"],
                    }
                    asked.append((node, i))
                    self._asked.setdefault(prompt, []).append((node.name, i))
                    children.append({
                        "task": prompt,
                        "role": node.name,
                        # The task is REWRITTEN from what came before (a plan
                        # parsed, findings ranked and cut), and a rewrite is not
                        # substring-faithful: the per-value ledger would lose the
                        # provenance. The answers its pushed items were cut from
                        # ride along verbatim, so the spawn gate judges the task
                        # by what it was made of.
                        "derived_from": flow["derived_from"],
                    })
            self.publish()
            tid = f"stage-{k}"
            args = children[0] if len(children) == 1 else {"children": children}
            watcher = asyncio.ensure_future(self._watch())
            try:
                yield ExecutorEvent(kind=ExecutorEventKind.TOOL_USE,
                                    payload={"tool": "spawn_child", "args": args,
                                             "tool_use_id": tid},
                                    node_id=envelope.node_id)
            finally:
                watcher.cancel()
            stopped = self._posture() == "stopped"
            for (node, i), outcome in zip(asked, self._outcomes(tid, len(children))):
                if str(outcome.get("output", "")).startswith(STOPPED) or (
                        stopped and outcome.get("status") == "ok"):
                    # its answer is not the work: it was stopped mid-way
                    outcome = {"status": "stopped",
                               "reason": "stopped from the Control Plane"}
                elif str(outcome.get("output", "")).startswith(REJECTED):
                    # the parent's own check failed: the answer is not the work
                    outcome = {"status": "rejected", "reason": outcome["output"]}
                self.outputs.setdefault(node.name, []).append({"index": i, **outcome})
                if outcome.get("status") == "ok":
                    self.store.add_answer(node.name, i, node.out, outcome["output"])
            if self.on_stage_done is not None:
                try:
                    self.on_stage_done()
                except Exception:  # noqa: BLE001 - a notice, never the run
                    pass
            self.publish()
        yield ExecutorEvent(kind=ExecutorEventKind.TEXT,
                            payload={"text": json.dumps(self.report())},
                            node_id=envelope.node_id)
        yield ExecutorEvent(kind=ExecutorEventKind.STOP, payload={"usage": {}},
                            node_id=envelope.node_id)

    def _outcomes(self, tid: str, n: int) -> list[dict]:
        result = self._bus.results.get(tid)
        if isinstance(result, dict) and isinstance(result.get("children"), list):
            return [{"status": c.get("status", "denied"),
                     **({"output": c["output"]} if "output" in c else
                        {"reason": c.get("reason", "")})}
                    for c in result["children"]]
        if isinstance(result, str):
            if result.startswith(REJECTED):
                return [{"status": "rejected", "reason": result}]
            failed = result.startswith(("[child spawn denied", "[child failed",
                                        "[child spawn failed"))
            return [{"status": "failed", "reason": result} if failed
                    else {"status": "ok", "output": result}]
        reason = (result or {}).get("reason") if isinstance(result, dict) else None
        return [{"status": "denied", "reason": reason or str(result)}] * n

    def report(self) -> dict:
        return {"task": self.spec.task, "nodes": self.outputs, "flow": self.flow,
                "excised": self.excised}


# ── running one ───────────────────────────────────────────────────────────────

@dataclass
class TreeRun:
    tree_run: str
    report: dict
    spawned: list[dict]
    session: Any = None
    store: Any = None


PAID_MIX = ("mixing agent families in one tree ({families}) is on the paid plan "
            "(Coding, $25 / developer / month); on the free plan a tree uses one family, "
            "e.g. Claude Code writing and Claude Code reviewing.")


def agent_families(spec: TreeSpec) -> list[str]:
    return sorted({n.agent for n in spec.nodes if n.agent})


def plan_check(spec: TreeSpec, plane_url: str | None, ingest_key: str | None = None,
               fetch: Any = None) -> str | None:
    """Why this tree may not run on the workspace's plan, or None when it may.

    One agent family is free. Several — Claude Code writing, Codex reviewing —
    need a paid workspace, which only the plane can vouch for: without one,
    or when it says the plan is free, a mixed tree is refused. Protection is
    not gated here; each session's hooks deny locally whatever the plan."""
    families = agent_families(spec)
    if len(families) <= 1:
        return None
    msg = PAID_MIX.format(families=" + ".join(families))
    if not plane_url:
        return msg + (" Connect this machine to a paid workspace: "
                      "axor-wrap connect <plane address> --key <key>.")
    try:
        ent = (fetch or _fetch_entitlements)(plane_url, ingest_key)
    except Exception as exc:  # noqa: BLE001 - unreachable plane: cannot vouch
        return msg + f" The plane at {plane_url} could not be asked ({exc})."
    if ent.get("agent_families") is None:
        return None
    return msg + " Upgrade the workspace on its Pricing page."


def _fetch_entitlements(plane_url: str, ingest_key: str | None) -> dict:
    import urllib.request

    req = urllib.request.Request(plane_url.rstrip("/") + "/v1/license/entitlements")
    if ingest_key:
        req.add_header("Authorization", f"Bearer {ingest_key}")
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - operator's plane
        return json.loads(resp.read().decode())


def _send_acceptances(ledger: dict, root_dir: str, tree_run: str, key: bytes,
                      sent: set) -> None:
    from axor_core.contracts.trace import TraceEventKind

    from axor_wrap.agents import client

    session = ledger.get("session")
    if session is None:
        return
    for trace in session.all_traces():
        for e in trace.events:
            if e.kind != TraceEventKind.CHILD_ACCEPTED:
                continue
            p = getattr(e, "payload", None) or {}
            ident = (p.get("task_id"), p.get("attempt"), p.get("artifact_digest"))
            if ident in sent or not p.get("artifact_digest"):
                continue
            sent.add(ident)
            client.accepted(root_dir, tree_run, {
                "digest": str(p["artifact_digest"]),
                "node": str(p.get("child_node_id", "")),
                "task_id": str(p.get("task_id", "")), "attempt": int(p.get("attempt") or 0),
                "eval_tainted": bool(p.get("eval_tainted"))}, key)


def _acceptance(node: NodeSpec, root_dir: str, pins: dict | None,
                baseline: str = "") -> dict:
    """A node's ``accept:`` as the role's acceptance: the eval pinned by hash
    (its files included), run by the parent in a clean checkout of the child's
    commit, its files out of the node's reach."""
    if node.accept is None:
        return {}
    from axor_wrap.agents.accept import CommandAcceptor, spec_for

    mine = None
    if node.accept.paths and pins is not None:
        mine = pins.get(node.name, {})
    return {"accept": spec_for(node.accept, mine),
            "acceptor": CommandAcceptor(root_dir, timeout=node.accept.timeout, pins=mine,
                                        held_out_dir=node.accept.held_out_dir,
                                        baseline=baseline if node.accept.baseline else "",
                                        mutants_dir=node.accept.mutants_dir)}


async def _baseline(spec: TreeSpec, root_dir: str) -> str:
    """The workspace as it is before any node runs (plan E6), when a node's
    eval must fail on it. Empty when none asks."""
    from axor_wrap.agents.accept import AcceptError, snapshot

    if not any(n.accept is not None and n.accept.baseline for n in spec.nodes):
        return ""
    try:
        return await snapshot(root_dir)
    except AcceptError as exc:
        raise TreeSpecError(f"accept baseline needs a git workspace: {exc}") from None


async def _pin_evals(spec: TreeSpec, root_dir: str) -> dict | None:
    """The eval files each accepting node's check reads, as they are now."""
    from axor_wrap.agents.accept import AcceptError, check_workspace, eval_files, snapshot

    nodes = [n for n in spec.nodes if n.accept is not None]
    for n in nodes:
        try:
            check_workspace(root_dir, n.accept)
        except AcceptError as exc:
            raise TreeSpecError(str(exc)) from None
    if not any(n.accept.paths for n in nodes):
        return None
    try:
        start = await snapshot(root_dir)
    except AcceptError as exc:
        raise TreeSpecError(f"accept paths need a git workspace to pin them: {exc}") from None
    return {n.name: await eval_files(root_dir, start, n.accept.paths)
            for n in nodes if n.accept.paths}


async def run_tree(spec: TreeSpec, workspace: str, *, report: Any = None,
                   start_sidecar: bool = True, plane: Any = None,
                   plane_url: str | None = None, env: dict | None = None,
                   tree_run: str | None = None) -> TreeRun:
    """Run ``spec`` in ``workspace``. ``report(node_id) -> dict`` is how the
    executors learn what each node did (default: ask the workspace sidecar).
    With ``plane_url`` the tree run is a Control-Plane node of its own, named
    for the run (``tree_run``, or a fresh id), and its spawns draw the tree there."""
    from axor_core import ChildRole, GovernedSession, presets
    from axor_core.capability.executor import CapabilityExecutor
    from axor_core.contracts.policy import ToolPolicy
    from axor_core.contracts.trace import ChildSpawnedEvent, TraceConfig
    from axor_core.federation import FederationGateway

    from axor_wrap.agents import client
    from axor_wrap.agents.runners import CliAgent

    root_dir = client.workspace_root(workspace)
    if start_sidecar:
        client.ensure_sidecar(root_dir)
    if any(n.agent == "codex" and not n.command for n in spec.nodes):
        from axor_wrap.agents.install import config_path, install

        if not config_path("codex", Path(root_dir), user=False).exists():
            install("codex", Path(root_dir))
    if report is None:
        def report(node_id: str) -> dict:
            return client.node_report(root_dir, node_id)

    tree_run = tree_run or f"tree-{uuid.uuid4().hex[:8]}"
    owned = None
    if plane is None and plane_url:
        try:
            from axor_wrap.plane.link import PlaneLink

            plane = owned = PlaneLink(plane_url, tree_run)
            # a tree run is not a governed node: its children are the sessions
            # the plane meters (by developer)
            plane.submit(lambda: plane.connector.post_profile("tree"))
        except Exception:  # noqa: BLE001 - the tree runs without a plane
            plane = None
    pins = await _pin_evals(spec, root_dir)
    baseline = await _baseline(spec, root_dir)
    root_policy = dataclasses.replace(presets.get("federated"), name="tree:root",
                                      allow_model_switch=True, max_child_depth=1)
    read_policy = dataclasses.replace(
        root_policy, name="tree:read",
        tool_policy=ToolPolicy(allow_read=True, allow_write=False, allow_bash=True,
                               allow_search=True, allow_spawn=False))
    write_policy = dataclasses.replace(
        root_policy, name="tree:write",
        tool_policy=dataclasses.replace(root_policy.tool_policy, allow_spawn=False))
    roles = [
        ChildRole(
            node.name,
            executor=CliAgent(node.agent, node.model, workspace=root_dir, tree_run=tree_run,
                              role=node.name, read_only=node.access == "read",
                              command=node.command, timeout=node.timeout, report=report,
                              env=env, swarm=node.swarm),
            label=f"{node.agent}/{node.model}" if node.model else node.agent,
            policy=read_policy if node.access == "read" else write_policy,
            output="findings" if node.out == "findings" else "text",
            **_acceptance(node, root_dir, pins, baseline),
        )
        for node in spec.nodes
    ]
    started = time.time()
    for node, role in zip(spec.nodes, roles):
        role.executor.run_started = started
        if node.accept is not None and node.accept.paths:
            role.executor.protected = tuple(node.accept.paths)
    from axor_wrap.agents.context import ContextStore
    from axor_wrap.agents.sidecar import socket_path

    store_path = str(Path(socket_path(root_dir)).parent / f"{tree_run}.context.json")
    ledger: dict = {}

    def provenance(text: str) -> tuple[bool, list[str]]:
        root = ledger["session"].provenance_of(text)
        return root.is_tainted, sorted(s.value for s in root.sources)

    store = ContextStore(store_path, provenance)
    for role in roles:
        role.executor.context_store = store_path
    executor = TreeExecutor(spec, store, plane)
    if start_sidecar:
        # plan W3: the sidecar lets a node's commits be merged only once the
        # parent's check accepted them; this run's acceptances are signed with
        # a key registered before any node runs. Plan G6: the same key
        # registers each node's process and signs the tree's holds.
        accept_key = os.urandom(32)
        sent: set = set()
        registered = client.register_tree(root_dir, tree_run, accept_key)
        signing = accept_key if registered else None
        executor.hold = lambda ids, state: client.hold(root_dir, ids, state, tree_run, signing)
        if registered:
            executor.on_stage_done = lambda: _send_acceptances(
                ledger, root_dir, tree_run, accept_key, sent)
            for role in roles:
                role.executor.channel_key = accept_key
    for role in roles:
        role.executor.on_start = executor.note_start
        role.executor.on_exit = executor.note_exit
    session = GovernedSession(
        executor=executor,
        capability_executor=CapabilityExecutor(),
        trace_config=TraceConfig(local_only=True, persist_inputs=False),
        child_roles=roles,
        max_parallel_children=max(sum(n.count for n in s) for s in spec.stages()),
        # in-process children run on this kernel: restore their per-value
        # provenance instead of re-minting every answer untrusted
        federation_gateway=FederationGateway(peers={}, compatible_kernels=set(),
                                             federated_domains=set()),
    )
    ledger["session"] = session
    try:
        await session.run(spec.task, policy=root_policy)
    except BaseException:
        executor.status = "failed"
        executor.publish(final=True)
        raise
    every = [o for outs in executor.outputs.values() for o in outs]
    if executor.status != "stopped":
        executor.status = "done" if every and all(o.get("status") == "ok" for o in every) \
            else "failed"
    executor.publish(final=True)
    # the root is the tree run on the plane; its children are named by the
    # kernel's node ids, the same ids their hooks report under
    spawned = [
        {"child_id": e.child_node_id,
         "parent_id": tree_run if e.child_depth == 1 else e.node_id,
         "depth": e.child_depth, "role": e.role, "executor": e.executor_label}
        for t in session.all_traces() for e in t.events if isinstance(e, ChildSpawnedEvent)
    ]
    run = TreeRun(tree_run, executor.report(), spawned, session)
    run.store = store
    if plane is not None and hasattr(plane, "submit"):
        lines = [{"kind": "node_spawned",
                  "payload": {**s, "edge_kind": "delegation", "tree_run": tree_run}}
                 for s in spawned]
        lines.append({"kind": "claim", "payload": {"text": json.dumps(run.report)[:4000],
                                                   "structured": True}})
        send = getattr(plane, "deliver", None) or plane.submit
        send(lambda: plane.connector.post_trace(lines, tree_run))
    if owned is not None:
        owned.close()
    return run
