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
        fallback: codex           # when Claude Code cannot work at all (quota,
                                  # rate limit, not logged in, not installed)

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
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_core.contracts.invokable import Invokable
from axor_core.contracts.result import ExecutorEvent, ExecutorEventKind

from axor_wrap.agents.events import AGENTS

OUTS = ("text", "plan", "findings")
MAX_COUNT = 8
# how many times one run of a step may ask its person before it is given up
MAX_ASKS = 3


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
    fallback: str = ""             # the other agent, when this one cannot work at all
    fallback_model: str = ""
    # ...or Claude Code on another account of this machine — a provider's
    # (DeepSeek, Kimi, …: axor_wrap.remote.providers): "Claude → Kimi"
    fallback_account: str = ""
    # the node's own acceptance check (plan G2): {command, eval_files?, on_reject?}
    # — run on a clean checkout of the commit, never in the node's worktree
    accept: dict | None = None
    # the machine's account the node runs on (none: the agent's default one)
    account: str = ""

    @property
    def side_by_side(self) -> bool:
        """Run several times with write access: in a queued tree, each run
        works in a git worktree of its own."""
        return self.count > 1 and self.access == "write"


@dataclass
class TreeSpec:
    task: str
    nodes: list[NodeSpec]
    # the node after whose stage the tree waits for its owner's go (a queued
    # tree's "ask me after the plan"); "" never waits
    pause_after: str = ""
    # the owner's own test command, run in each side-by-side run's worktree
    # (``pnpm test``); "" runs none
    check: str = ""
    # the repository's machinery no node may change (plan E2b): CI and runner
    # config, a fixed runtime, a schema — on top of ALWAYS_PROTECTED
    protected: tuple[str, ...] = ()
    # the swarm's board limits (plan B1): rate_per_min, max_len, channels_max,
    # at_all, notify_every; a command only lowers them
    board: dict = field(default_factory=dict)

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

    def keeper(self, name: str) -> NodeSpec | None:
        """The node that keeps one of ``name``'s side-by-side runs: the first
        single run that waits for it."""
        return next((n for n in self.nodes if name in n.after and n.count == 1), None)

    def kept(self, name: str) -> NodeSpec | None:
        """The side-by-side node ``name`` keeps one run of, if it is its keeper."""
        return next((n for n in self.nodes if n.side_by_side
                     and self.keeper(n.name) is not None
                     and self.keeper(n.name).name == name), None)

    def ancestors(self, name: str) -> list[str]:
        seen: list[str] = []
        stack = list(self.node(name).after)
        while stack:
            a = stack.pop()
            if a not in seen:
                seen.append(a)
                stack += self.node(a).after
        return [n.name for n in self.nodes if n.name in seen]


# what changes how the tree's own merge sees a change: `* merge=union` in it
# would swallow every conflict (plan E2b)
ALWAYS_PROTECTED = (".gitattributes",)


def _protected(node: NodeSpec, spec: TreeSpec | None = None) -> tuple[str, ...]:
    """The paths a node may not write: the repository's machinery, and with
    ``accept`` its eval files."""
    from axor_wrap.agents.worktrees import DEFAULT_EVAL_FILES

    evals = tuple(node.accept.get("eval_files") or DEFAULT_EVAL_FILES) if node.accept else ()
    return tuple(dict.fromkeys(
        (*ALWAYS_PROTECTED, *(spec.protected if spec is not None else ()), *evals)))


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
            fallback=str(raw.get("fallback") or ("claude-code" if raw.get("fallback_account")
                                                  else "")),
            fallback_model=str(raw.get("fallback_model") or ""),
            fallback_account=str(raw.get("fallback_account") or ""),
            accept=dict(raw["accept"]) if isinstance(raw.get("accept"), dict) else raw.get("accept"),
            account=str(raw.get("account") or ""),
        )
        _check(node, [n.name for n in nodes], nodes)
        nodes.append(node)
        previous = node.name
    pause_after = data.get("pause_after") or ""
    if pause_after and pause_after not in [n.name for n in nodes]:
        raise TreeSpecError(f"pause_after names {str(pause_after)[:40]!r}, which is not a node")
    check = data.get("check") or ""
    if not isinstance(check, str) or len(check) > 500:
        raise TreeSpecError("check is a command line (text, at most 500 characters)")
    if check:
        from axor_wrap.agents.worktrees import check_argv

        try:
            if not check_argv(check):
                raise ValueError("it is empty")
        except ValueError as exc:
            raise TreeSpecError(f"check {check[:60]!r} could not be read: {exc}") from None
    protected = data.get("protected") or []
    if not isinstance(protected, list) or len(protected) > 50 or not all(
            isinstance(p, str) and p.strip("/") and ".." not in p.split("/")
            and not p.startswith(("/", "~")) for p in protected):
        raise TreeSpecError("protected is a list of paths in the repository "
                            "(tests, .github/workflows, bot/modules/arbiter.py)")
    board = data.get("board") or {}
    allowed = {"rate_per_min", "max_len", "channels_max", "at_all", "notify_every"}
    if not isinstance(board, dict) or not set(board) <= allowed:
        raise TreeSpecError("board is a map of " + ", ".join(sorted(allowed)))
    spec = TreeSpec(task=data["task"], nodes=nodes, pause_after=str(pause_after),
                    check=check.strip(), protected=tuple(protected), board=dict(board))
    for stage in spec.stages():
        writers = [n for n in stage if n.access == "write"]
        for n in writers:
            if n.accept and not n.side_by_side and len(writers) > 1:
                # its change is judged, and dropped, on its own: no other node
                # may write in the same stage
                raise TreeSpecError(
                    f"node {n.name!r} has accept: no other write node may run in its "
                    f"stage ({', '.join(w.name for w in writers if w is not n)})")
    return spec


def _check(node: NodeSpec, earlier: list[str], nodes: list[NodeSpec]) -> None:
    from axor_core.contracts.roles import ChildRole

    try:
        ChildRole(node.name)
    except ValueError as exc:
        raise TreeSpecError(str(exc)) from None
    if node.agent not in AGENTS:
        # a command runs the agent's own CLI some other way: its hooks are still
        # that agent's, so the agent must still be one with an adapter
        raise TreeSpecError(f"node {node.name!r}: agent must be one of {', '.join(AGENTS)}")
    from axor_wrap.agents.contract import refusal

    if node.command:
        # what runs is what is governed: a command that starts another program
        # under the agent's name would run with no hooks at all
        from axor_wrap.agents.contract import command_refusal

        why = command_refusal(node.agent, node.command)
        if why is not None:
            raise TreeSpecError(f"node {node.name!r}: {why}")
    # (a fallback that is no agent at all is refused below, as a fallback)
    for runtime in (node.agent, node.fallback if node.fallback in AGENTS else ""):
        why = refusal(runtime) if runtime else None
        if why is not None:
            # plan R1: a runtime the hook contract does not hold for is ungoverned
            raise TreeSpecError(f"node {node.name!r}: {why}")
    if node.context_tokens < 0:
        raise TreeSpecError(f"node {node.name!r}: context_tokens cannot be negative")
    if not 1 <= node.count <= MAX_COUNT:
        raise TreeSpecError(f"node {node.name!r}: count must be 1..{MAX_COUNT}")
    if node.access not in ("read", "write"):
        raise TreeSpecError(f"node {node.name!r}: access is read or write")
    if node.fallback_account and node.fallback != "claude-code":
        raise TreeSpecError(f"node {node.name!r}: a fallback account is a Claude Code account")
    if node.fallback and (node.fallback not in AGENTS
                          or (node.fallback == node.agent and not node.fallback_account)):
        raise TreeSpecError(f"node {node.name!r}: a fallback is the other agent "
                            f"({', '.join(a for a in AGENTS if a != node.agent)}) or another "
                            "Claude Code account")
    if node.accept is not None:
        _check_accept(node)
    if node.fallback_model and not node.fallback:
        raise TreeSpecError(f"node {node.name!r}: fallback_model needs a fallback")
    if node.out not in OUTS:
        raise TreeSpecError(f"node {node.name!r}: out is one of {', '.join(OUTS)}")
    for a in node.after:
        if a not in earlier:
            raise TreeSpecError(f"node {node.name!r} waits for {a!r}, which is not "
                                "declared before it")
    side = [a for a in node.after if next(n for n in nodes if n.name == a).side_by_side]
    if node.count == 1 and len(side) > 1:
        raise TreeSpecError(f"node {node.name!r} waits for {', '.join(side)}, each run side by "
                            "side: it can keep one run of one of them only")
    if node.shard:
        source, _, key = node.shard.partition(".")
        if key != "questions" or source not in earlier or \
                next(n for n in nodes if n.name == source).out != "plan":
            raise TreeSpecError(f"node {node.name!r}: shard is '<plan node>.questions' "
                                "for a node declared before it with out: plan")


ACCEPT_ON_REJECT = ("retry_narrower", "escalate", "drop")


def _check_accept(node: NodeSpec) -> None:
    from axor_wrap.agents.worktrees import check_argv

    a = node.accept
    if not isinstance(a, dict):
        raise TreeSpecError(f"node {node.name!r}: accept is a mapping "
                            "{command, eval_files?, on_reject?}")
    unknown = set(a) - {"command", "eval_files", "on_reject"}
    if unknown:
        raise TreeSpecError(f"node {node.name!r}: accept has unknown keys {sorted(unknown)}")
    if node.access != "write":
        raise TreeSpecError(f"node {node.name!r}: accept checks a change, so the node "
                            "needs access: write")
    command = a.get("command")
    if not isinstance(command, str) or not command.strip() or len(command) > 500:
        raise TreeSpecError(f"node {node.name!r}: accept.command is a command line "
                            "(text, at most 500 characters)")
    try:
        if not check_argv(command):
            raise ValueError("it is empty")
    except ValueError as exc:
        raise TreeSpecError(f"node {node.name!r}: accept.command could not be read: "
                            f"{exc}") from None
    files = a.get("eval_files")
    if files is not None and (not isinstance(files, list) or not files
                              or not all(isinstance(f, str) and f and not f.startswith("/")
                                         and ".." not in f for f in files)):
        raise TreeSpecError(f"node {node.name!r}: accept.eval_files is a list of "
                            "repo-relative paths or file names")
    if a.get("on_reject", "retry_narrower") not in ACCEPT_ON_REJECT:
        raise TreeSpecError(f"node {node.name!r}: accept.on_reject is one of "
                            f"{', '.join(ACCEPT_ON_REJECT)}")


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
_ASK = (
    "If you cannot do this step without an answer from the person who started this "
    "tree, call the axor_context tool ask(question) once and end your turn: the tree "
    "waits for their answer and runs this step again with it.")


def node_prompt(spec: TreeSpec, node: NodeSpec, index: int, store: Any,
                failures: dict | None = None,
                told: dict | None = None, said: list[str] | None = None) -> tuple[str, dict]:
    """(prompt, flow) for one run of ``node``: its task, the context its
    ancestors left — ranked for its part, within its budget, untrusted withheld
    — and what it must answer with. ``flow`` says what was pushed, pointed to
    and withheld, and the answers the pushed items were cut from. ``told``:
    what the person said to change in a plan they read (by the plan's node).
    ``said``: what they wrote to the tree as it ran, oldest first."""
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
    texts = [i for i in pushed if i.kind in ("text", "diff")]
    attempts = [i for i in pushed if i.kind == "attempt"]
    for item in plans:
        parts.append(f"Plan ({item.ref}):\n{item.text}")
    for name in ancestors:
        change = (told or {}).get(name)
        if change:
            parts.append(f"The person who started this tree read {name}'s plan and asked "
                         f"for this change — where it differs from the plan, follow it:\n{change}")
    if said:
        parts.append(_SAID + "\n".join(f"- {m}" for m in said))
    if attempts:
        parts.append("Attempts — each ran in a git worktree of its own; its changes are "
                     "on its branch:\n" + "\n\n".join(i.text for i in attempts))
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
    parts.append(_ASK)
    return "\n\n".join(parts), flow


_SAID = ("While this tree ran, the person who started it wrote to its agents — where it "
         "differs from the task or a plan above, follow it:\n")


def with_said(prompt: str, said: list[str]) -> str:
    """A step's prompt again, for the run after one its person wrote to as it worked."""
    return (f"{prompt}\n\nWhile you worked on this step, the person who started this tree "
            "wrote:\n" + "\n".join(f"- {m}" for m in said) + "\n\nGo on with the step with "
            "that in mind; what you changed is already in the workspace. Answer as the step "
            "asks, again in full.")


def with_answer(prompt: str, question: str, answer: str) -> str:
    """A step's prompt again, for the run after one that asked its person."""
    return (f"{prompt}\n\nAn earlier run of this step asked the person who started this "
            f"tree:\n{question}\n\nTheir answer:\n"
            f"{answer or '(none: they said go on — decide yourself)'}\n\n"
            "Go on with the step with that answer; what the earlier run changed is "
            "already in the workspace.")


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
        self.poll = 1.0
        # prompt → the runs it was issued for, in order (identical prompts —
        # readers with no questions to share out — are told apart by order)
        self._asked: dict[str, list[tuple[str, int]]] = {}
        self._bus = _Bus()
        self._seq = 0
        self._sent = 0
        self._latest: dict | None = None
        self._send_lock: Any = None
        # "ask me after the plan", and a step's question to its person:
        # async (what to show) -> "continue" | "stop" | ("continue", their words)
        self.ask: Any = None
        # what the person said to change in a plan they read, by its node
        self.told: dict[str, str] = {}
        # what the person wrote to the tree as it ran (messages() hands over the new)
        self.said: list[str] = []
        self.messages: Any = None
        # (node, index) -> the prompt and flow its run was issued with: a run
        # that asked its person runs again on them, with the answer
        self._issued: dict[tuple[str, int], tuple[str, dict]] = {}
        # the person stopped the tree while a step waited for their answer
        self._halted = False
        self.acceptance: list[dict] = []
        # a line for the run as a whole ("codex was out of quota → …")
        self.on_note: Any = None
        self.notes: list[str] = []
        # a queued tree's branch and worktrees (worktrees.TreeGit); None: every
        # run works in the one workspace
        self.git: Any = None
        # (node, index) -> the worktree a side-by-side run works in
        self._where: dict[tuple[str, int], str] = {}

    # ── the Control-Plane view ───────────────────────────────────────────────

    def note_start(self, node_id: str, task: str, parent: str = "") -> str | None:
        """A child started (its executor says so, with the kernel's node id);
        where it works, when that is a worktree of its own."""
        self._spawned(node_id, parent)
        queue = self._asked.get(task)
        if not queue:
            return None
        name, i = queue.pop(0)
        # a run again after its question keeps the earlier runs' questions and answers
        rounds = (self.runs[name].get(i) or {}).get("rounds")
        self.runs[name][i] = {"index": i, "node_id": node_id, "status": "running",
                              **({"rounds": rounds} if rounds else {})}
        try:
            self.publish()
        except Exception:  # noqa: BLE001 - a view, never where the run works
            pass
        return self._where.get((name, i))

    def _spawned(self, node_id: str, parent: str) -> None:
        """Tie the child to its parent on the plane as it starts: its agent
        reports under the kernel's node id, and a run that never ended (stopped,
        killed) left dozens of such nodes tied to nothing — listed as
        production agents. The run's end says them all again; the plane keeps
        one edge per pair."""
        post = getattr(getattr(self.plane, "connector", None), "post_trace", None)
        send = getattr(self.plane, "submit", None)
        run = getattr(self.plane, "node_id", "")
        if not parent or post is None or send is None or not run:
            return
        line = {"kind": "node_spawned", "payload": {"child_id": node_id, "parent_id": parent,
                                                    "edge_kind": "delegation", "tree_run": run}}
        try:
            send(lambda: post([line], run))
        except Exception:  # noqa: BLE001 - a view, never where the run works
            pass

    def _say(self, line: str) -> None:
        """A line for the run's result and its owner."""
        if self.git is not None:
            self.git.notes.append(line)
        if self.on_note is not None:
            try:
                self.on_note(line)
            except Exception:  # noqa: BLE001 - a view, never the run
                pass

    def note_fallback(self, node_id: str, said: str, fell: str) -> None:
        """A run's agent could not work, and its fallback took the node over."""
        for name, runs in self.runs.items():
            for run in runs.values():
                if run.get("node_id") != node_id:
                    continue
                node = self.spec.node(name)
                verb = {"plan": "planned by", "findings": "read by"}.get(
                    node.out, "reviewed by" if node.access == "read" else "done by")
                run["fallback"] = f"{said} → {verb} {fell}"
                line = f"{name}: {run['fallback']}"
                self.notes.append(line)
                if self.on_note is not None:
                    try:
                        self.on_note(line)
                    except Exception:  # noqa: BLE001 - a view, never the run
                        pass
                self.publish()
                return

    def snapshot(self) -> dict:
        nodes = {}
        for n in self.spec.nodes:
            # copies: a snapshot already handed to the plane must not change
            runs = {i: {**r, **({"rounds": [dict(x) for x in r["rounds"]]}
                                if r.get("rounds") else {})}
                    for i, r in self.runs.get(n.name, {}).items()}
            for out in self.outputs.get(n.name, []):
                entry = runs.setdefault(out["index"], {"index": out["index"]})
                entry["status"] = out.get("status", "ok")
                if out.get("reason"):
                    entry["reason"] = str(out["reason"])[:300]
                if out.get("question"):
                    entry["question"] = out["question"]
                if n.out == "findings" and out.get("status") == "ok":
                    try:
                        checked = json.loads(out["output"])
                        entry["verified"] = checked.get("verified", 0)
                        entry["unverified"] = checked.get("unverified", 0)
                    except (ValueError, TypeError, AttributeError):
                        pass
            nodes[n.name] = {"agent": n.agent, "model": n.model, "count": n.count,
                             "access": n.access, "out": n.out, "after": n.after,
                             "runs": [runs[i] for i in sorted(runs)],
                             **({"told": self.told[n.name]} if n.name in self.told else {})}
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

    def _floor(self) -> int | None:
        """The level floor the operator holds the tree's root at (plan G7)."""
        get = getattr(self.plane, "level_floor", None)
        try:
            value = get() if get is not None else None
        except Exception:  # noqa: BLE001 - an outage raises nothing
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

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
        """During a stage: the root's pause / stop, and its level floor, reach
        the nodes running — said again when a node starts, so a node of a later
        stage is held too."""
        import asyncio

        said: tuple = ("running", None, frozenset())
        while True:
            state, floor = self._posture(), self._floor()
            nodes = self._running_nodes()
            now = (state, floor, frozenset(nodes))
            if now != said and self.hold is not None:
                try:
                    self.hold(nodes, state, floor)
                except Exception:  # noqa: BLE001 - the sidecar may be gone
                    pass
                said = now
                if state in ("paused", "stopped") or self.status == "paused":
                    self.status = state
                    self.publish()
            await asyncio.sleep(self.poll)

    async def _wait(self, what: dict) -> tuple[bool, str]:
        """The tree waits, paused, until its owner says continue (True, with
        what they wrote, "" if nothing) or stop (False) — from the console or
        the tree's own stop."""
        import asyncio

        self.status = "paused"
        self.publish()
        ask = asyncio.ensure_future(self.ask(what))
        while not ask.done():
            if self._posture() == "stopped":
                ask.cancel()
                return False, ""
            await asyncio.wait({ask}, timeout=self.poll)
        said = ask.result()
        go, text = (said, "") if isinstance(said, str) else said
        if go == "continue":
            self.status = "running"
            self.publish()
        return go == "continue", str(text or "").strip()

    async def _wait_for_go(self, name: str) -> bool:
        """"Ask me after the plan": the plan shown, the tree waits for its
        owner. What they wrote to change in it goes to every step after."""
        plan = "\n\n".join(i.text for i in self.store.items.values()
                            if i.node == name and i.kind in ("plan", "text"))
        go, change = await self._wait({"node": name, "plan": plan[:4000]})
        if go and change:
            self.told[name] = change
            self.publish()
        return go

    async def _answer_questions(self, k: int, stage: list[NodeSpec],
                                envelope: Any) -> AsyncIterator[ExecutorEvent]:  # noqa: ANN401
        """A run of this stage asked its person: the tree waits for their
        answer, and the run goes again with it — up to MAX_ASKS times. Stop
        halts the tree (``_halted``)."""
        for round_ in range(MAX_ASKS):
            if self.ask is None or self._posture() == "stopped":
                return
            waiting = [(node, o) for node in stage for o in self.outputs.get(node.name, [])
                       if o.get("status") == "needs_you"]
            if not waiting:
                return
            asked: list[tuple[NodeSpec, int]] = []
            children: list[dict] = []
            for node, out in waiting:
                i = out["index"]
                go, answer = await self._wait({"node": node.name, "run": i,
                                               "question": out["question"]})
                if not go:
                    for _, o in waiting:
                        if o.get("status") == "needs_you":
                            o.update(status="stopped",
                                     reason="stopped while it waited for your answer")
                    self._halted = True
                    return
                run = self.runs[node.name].setdefault(i, {"index": i})
                run.setdefault("rounds", []).append({"node_id": run.get("node_id", ""),
                                                     "question": out["question"],
                                                     "answer": answer})
                self.outputs[node.name].remove(out)
                prompt, flow = self._issued[(node.name, i)]
                asked.append((node, i))
                self._ask(node, i, with_answer(prompt, out["question"], answer), flow, children)
            self.publish()
            tid = f"answer-{k}-{round_}"
            async for event in self._spawn(tid, children, envelope):
                yield event
            stopped = self._posture() == "stopped"
            for (node, i), outcome in zip(asked, self._outcomes(tid, len(children))):
                self._record(node, i, outcome, stopped)
        for node in stage:
            for o in self.outputs.get(node.name, []):
                if o.get("status") == "needs_you":
                    o["reason"] = f"asked {MAX_ASKS} times — {o['reason']}"

    def _take_said(self) -> list[str]:
        """What the person wrote since the last ask: kept for every step after."""
        try:
            new = [str(m) for m in (self.messages() if self.messages is not None else []) if str(m).strip()]
        except Exception:  # noqa: BLE001 - a plane outage never stops the tree
            new = []
        self.said += new
        return new

    async def _tell_stage(self, k: int, stage: list[NodeSpec], said: list[str],
                          envelope: Any) -> AsyncIterator[ExecutorEvent]:  # noqa: ANN401
        """The person wrote while this stage worked: each of its runs that
        answered goes again with it, its answer taken from the run after."""
        asked: list[tuple[NodeSpec, int]] = []
        children: list[dict] = []
        for node in stage:
            for out in list(self.outputs.get(node.name, [])):
                if out.get("status") != "ok" or (node.name, out["index"]) not in self._issued:
                    continue
                i = out["index"]
                self.outputs[node.name].remove(out)
                prompt, flow = self._issued[(node.name, i)]
                asked.append((node, i))
                self._ask(node, i, with_said(prompt, said), flow, children)
        if not children:
            return
        self._say(f"you wrote to the agents: {len(children)} run(s) of this stage go again with it")
        self.publish()
        tid = f"said-{k}-{len(self.said)}"
        async for event in self._spawn(tid, children, envelope):
            yield event
        stopped = self._posture() == "stopped"
        for (node, i), outcome in zip(asked, self._outcomes(tid, len(children))):
            self._record(node, i, outcome, stopped)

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

    def _ask(self, node: NodeSpec, i: int, prompt: str, flow: dict,
             children: list[dict]) -> None:
        self.flow[f"{node.name}#{i}"] = {
            "pushed": [x.ref for x in flow["pushed"]],
            "pointers": [x.ref for x in flow["pointers"]],
            "withheld": [x.ref for x in flow["withheld"]],
            "tokens": flow["tokens"],
        }
        self._asked.setdefault(prompt, []).append((node.name, i))
        self._issued[(node.name, i)] = (prompt, flow)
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

    async def _spawn(self, tid: str, children: list[dict],
                     envelope: Any) -> AsyncIterator[ExecutorEvent]:  # noqa: ANN401
        import asyncio

        args = children[0] if len(children) == 1 else {"children": children}
        watcher = asyncio.ensure_future(self._watch())
        try:
            yield ExecutorEvent(kind=ExecutorEventKind.TOOL_USE,
                                payload={"tool": "spawn_child", "args": args,
                                         "tool_use_id": tid},
                                node_id=envelope.node_id)
        finally:
            watcher.cancel()

    def _record(self, node: NodeSpec, i: int, outcome: dict, stopped: bool) -> None:
        from axor_wrap.agents.runners import ASKED, EXITED, STOPPED, UNAVAILABLE

        if str(outcome.get("output", "")).startswith(STOPPED) or (
                stopped and outcome.get("status") == "ok"):
            # its answer is not the work: it was stopped mid-way
            outcome = {"status": "stopped",
                       "reason": "stopped from the Control Plane"}
        elif str(outcome.get("output", "")).startswith((UNAVAILABLE, EXITED)):
            # no agent could work on it (or its agent never ran): nothing it
            # says is an answer
            said = str(outcome["output"])
            marker = UNAVAILABLE if said.startswith(UNAVAILABLE) else EXITED
            outcome = {"status": "failed", "reason": said[len(marker):].strip(" —]")}
        elif str(outcome.get("output", "")).startswith(ASKED):
            # it asked its person and ended its turn: not an answer — the
            # tree waits for theirs (_answer_questions)
            question = str(outcome["output"]).partition("\n")[2].strip()
            outcome = {"status": "needs_you", "question": question,
                       "reason": f"asks you: {' '.join(question.split())[:1200]}"}
        self.outputs.setdefault(node.name, []).append({"index": i, **outcome})
        if outcome.get("status") == "ok":
            self.store.add_answer(node.name, i, node.out, outcome["output"])

    async def stream(self, envelope: Any) -> AsyncIterator[ExecutorEvent]:
        stages = self.spec.stages()
        for k, stage in enumerate(stages):
            if not await self._gate():
                self._stop_rest(stages[k:])
                break
            self._take_excision()
            self._take_said()
            asked: list[tuple[NodeSpec, int]] = []
            children: list[dict] = []
            for node in stage:
                attempts = self.git.start_attempts(node.name, node.count) \
                    if self.git is not None and node.side_by_side else None
                for i in range(node.count):
                    prompt, flow = node_prompt(self.spec, node, i, self.store,
                                               self._failures(), self.told, self.said)
                    if attempts:
                        a = attempts[i]
                        self._where[(node.name, i)] = str(a.workdir)
                        prompt += (f"\n\nYou are run {i + 1} of {node.count} of {node.name}, "
                                   "side by side with the others, each in a git worktree "
                                   f"of its own (branch {a.branch}). Make your change "
                                   "there: the others cannot see it, nor you theirs. "
                                   "Another node compares the runs and keeps one.")
                    asked.append((node, i))
                    self._ask(node, i, prompt, flow, children)
            self.publish()
            # the commit this stage starts from: acceptance resets eval files to it
            before = self.git.head() if self.git is not None else ""
            tid = f"stage-{k}"
            async for event in self._spawn(tid, children, envelope):
                yield event
            stopped = self._posture() == "stopped"
            for (node, i), outcome in zip(asked, self._outcomes(tid, len(children))):
                self._record(node, i, outcome, stopped)
            if not stopped:
                async for event in self._answer_questions(k, stage, envelope):
                    yield event
                stopped = self._posture() == "stopped" or self._halted
            said = self._take_said() if not stopped else []
            if said:
                async for event in self._tell_stage(k, stage, said, envelope):
                    yield event
                stopped = self._posture() == "stopped" or self._halted
            if self.git is not None:
                self.git.commit_stage([n.name for n in stage])
                # whatever else happened, nothing protected stays committed
                stopped = self._guard_stage(stage, before) or stopped
                for node in stage:
                    if node.accept and not node.side_by_side and not stopped:
                        await self._accept_single(node, before)
                for node in stage:
                    if node.side_by_side:
                        await self._collect(node)
                for node in stage:
                    kept = self.spec.kept(node.name)
                    if kept is not None and kept.name in self.git.attempts and not stopped:
                        async for event in self._keep(node, kept, envelope):
                            yield event
            self.publish()
            if self._halted:
                self._stop_rest(stages[k + 1:])
                break
            if self.spec.pause_after in [n.name for n in stage] and k + 1 < len(stages) \
                    and self.ask is not None and not stopped:
                if not await self._wait_for_go(self.spec.pause_after):
                    self._stop_rest(stages[k + 1:])
                    break
        yield ExecutorEvent(kind=ExecutorEventKind.TEXT,
                            payload={"text": json.dumps(self.report())},
                            node_id=envelope.node_id)
        yield ExecutorEvent(kind=ExecutorEventKind.STOP, payload={"usage": {}},
                            node_id=envelope.node_id)

    # ── side-by-side runs, each in a worktree; one kept ──────────────────────

    async def _collect(self, node: NodeSpec) -> None:
        """Each run's changes committed on its branch and checked; what each
        changed goes to the store for the node that keeps one."""
        outcomes = {o["index"]: o for o in self.outputs.get(node.name, [])}
        command = (node.accept or {}).get("command") or self.spec.check
        for a in await self.git.collect(node.name, node.accept,
                                        protected=_protected(node, self.spec)):
            if a.check is not None:
                self._accepted(node, a.run - 1, a.check, node.accept)
            i = a.run - 1
            t = a.view()["stat_total"]
            head = (f"Attempt {a.run} of {node.count} ({node.name}#{i}) — branch {a.branch}: "
                    f"{t['files']} files changed, +{t['added']} −{t['removed']}")
            ran = outcomes.get(i, {})
            if ran.get("status") != "ok":
                head += f"; its run did not finish ({str(ran.get('reason', ''))[:200]})"
            if a.check is not None:
                head += (f"; check `{command}`: "
                         + ("passed" if a.check["ok"] else
                            "FAILED — it drops out: it is never merged"))
            lines = [head, *(f"  {s['path']} +{s['added']} −{s['removed']}"
                             for s in a.stat[:30])]
            if len(a.stat) > 30:
                lines.append(f"  … and {len(a.stat) - 30} more files")
            if a.check is not None and not a.check["ok"]:
                lines.append("  check output (its end):\n" + a.check["tail"][-800:])
            diff = self.git.diff(a) if a.stat else ""
            self.store.add_change(
                node.name, i, "\n".join(lines),
                f"Attempt {a.run}'s diff (git diff {a.fork[:12]} {a.branch}):\n{diff}"
                if diff else f"Attempt {a.run} changed nothing.")

    async def _keep(self, keeper: NodeSpec, kept: NodeSpec,
                    envelope: Any) -> AsyncIterator[ExecutorEvent]:  # noqa: ANN401
        """The keeper named one attempt on its last line (``KEEP: <n>``): that
        branch is merged into the tree's — here, not by an agent. On a
        conflict the keeper applies it by hand, as before worktrees."""
        from axor_wrap.agents.worktrees import NotAccepted, keep_choice

        attempts = self.git.attempts[kept.name]
        # with a check, an attempt that failed it drops out; one that alone
        # passed is kept whatever the keeper said; else the keeper picks
        passing = [a for a in attempts if a.check is None or a.check["ok"]]
        said = next((o for o in self.outputs.get(keeper.name, []) if o["index"] == 0), {})
        n = keep_choice(said.get("output", "")) if said.get("status") == "ok" else None
        why = ""
        if not passing:
            why = "every attempt failed its check"
        elif (self.spec.check or kept.accept) and len(passing) == 1:
            n = passing[0].run
            self._say(f"only {kept.name} {n} passed the check: it is kept")
        elif n is None or not 1 <= n <= len(attempts):
            why = f"{keeper.name} " + ("did not finish" if said.get("status") != "ok" else
                                       "named no attempt on its last line (KEEP: <n>)")
        elif attempts[n - 1] not in passing:
            why = f"{keeper.name} named {kept.name} {n}, which failed the check"
        if why:
            self._say(f"{why}: no attempt of {kept.name} was merged — each stays on its "
                      "branch")
            self.git.remove(kept.name)
            return
        a = attempts[n - 1]
        a.chosen = True
        try:
            merged = bool(a.stat) and self.git.merge(a)
        except NotAccepted as exc:
            self._say(f"{keeper.name} kept {kept.name} {n}, but it was not merged: {exc}")
            self.git.remove(kept.name)
            return
        if not a.stat:
            self._say(f"{keeper.name} kept {kept.name} {n}, which changed nothing")
        elif merged:
            self._say(f"{keeper.name} kept {kept.name} {n}: {a.branch} merged into "
                      f"{self.git.branch}")
        else:
            self._say(f"{keeper.name} kept {kept.name} {n}, but merging {a.branch} conflicted "
                      f"with the tree's changes: {keeper.name} applied it by hand")
            before = self.git.head()
            async for event in self._by_hand(keeper, kept, a, envelope):
                yield event
            self.git.commit_stage([f"{keeper.name}: {kept.name} {n} by hand"])
            # applied by hand is applied past the run's own checks: the gate's
            # check of what no node may change still holds
            self._guard_stage([keeper], before, also=_protected(kept, self.spec))
        self.git.remove(kept.name)

    async def _by_hand(self, keeper: NodeSpec, kept: NodeSpec, a: Any,  # noqa: ANN401
                       envelope: Any) -> AsyncIterator[ExecutorEvent]:  # noqa: ANN401
        i = len(self.outputs.get(keeper.name, []))
        item = self.store.items.get(f"{kept.name}#{a.run - 1}/diff")
        budget = max(keeper.context_tokens, 0) * 4
        parts = [f"Task: {self.spec.task}",
                 f"You chose attempt {a.run} of {kept.name}. Merging its branch {a.branch} "
                 "into this tree's branch conflicted with changes already here, so it was "
                 "not merged. Apply attempt "
                 f"{a.run}'s change here by hand, keeping what is already here that it does "
                 f"not replace. Its files are in {a.workdir}."]
        pushed = item is not None and not item.untrusted and len(item.text) <= budget
        if pushed:
            parts.append(item.text)
        elif item is not None:
            parts.append(f"Its diff is {item.ref}: pull it with the axor_context tool "
                         "(get(ref)).")
        prompt = "\n\n".join(parts)
        flow = {"pushed": [item] if pushed else [], "pointers": [] if pushed or item is None
                else [item], "withheld": [], "tokens": len(item.text) // 4 if pushed else 0,
                "derived_from": [item.raw] if pushed else []}
        children: list[dict] = []
        self._ask(keeper, i, prompt, flow, children)
        self.publish()
        tid = f"keep-{keeper.name}"
        async for event in self._spawn(tid, children, envelope):
            yield event
        stopped = self._posture() == "stopped"
        self._record(keeper, i, self._outcomes(tid, 1)[0], stopped)

    def _outcomes(self, tid: str, n: int) -> list[dict]:
        result = self._bus.results.get(tid)
        if isinstance(result, dict) and isinstance(result.get("children"), list):
            return [{"status": c.get("status", "denied"),
                     **({"output": c["output"]} if "output" in c else
                        {"reason": c.get("reason", "")})}
                    for c in result["children"]]
        if isinstance(result, str):
            failed = result.startswith(("[child spawn denied", "[child failed",
                                        "[child spawn failed"))
            return [{"status": "failed", "reason": result} if failed
                    else {"status": "ok", "output": result}]
        reason = (result or {}).get("reason") if isinstance(result, dict) else None
        if reason is None and isinstance(result, dict) and result.get("category") == "spawn_denied":
            # the kernel says no more to who asked; its trace has the rule
            reason = "axor refused to start it, most often because an earlier step had read text from outside"
        return [{"status": "denied", "reason": reason or str(result)}] * n

    def _guard_stage(self, stage: list[NodeSpec], before: str,
                     also: tuple[str, ...] = ()) -> bool:
        """The gate's own check (plan E2b): a stage whose commit touches a
        protected path — however it got there — is undone, and the tree stops.
        True when it did."""
        from axor_wrap.agents.worktrees import git, touched_protected

        # the machinery always, whoever ran; the eval files of each node whose
        # change is in this commit (a side-by-side run's is on its own branch,
        # checked when it is collected); and ``also``
        protected = tuple(dict.fromkeys(
            [*ALWAYS_PROTECTED, *self.spec.protected, *also,
             *(p for n in stage if not n.side_by_side for p in _protected(n, self.spec))]))
        hit = touched_protected(self.git.repo, before, self.git.head(), protected) \
            if before else []
        if not hit:
            return False
        git(self.git.path, "reset", "-q", "--hard", before)
        self._say(f"this stage changed {', '.join(hit[:5])}, which no node may change: the "
                  "stage was undone and the tree stops here")
        self._halted = True
        return True

    async def _accept_single(self, node: NodeSpec, before: str) -> None:
        """A single write node's change, checked on a clean checkout of the
        stage's commit. A rejection stops the rest of the tree: later nodes
        would build on a change that did not hold."""
        from axor_wrap.agents.worktrees import DEFAULT_EVAL_FILES, run_accept

        result = await run_accept(
            self.git.repo, self.git.head(), before, node.accept["command"],
            eval_files=tuple(node.accept.get("eval_files") or DEFAULT_EVAL_FILES),
            sub=self.git.sub)
        self._accepted(node, 0, result, node.accept)
        if result.get("ok"):
            self._say(f"{node.name}'s change passed its acceptance check on a clean checkout")
            return
        touched = result.get("touched_eval_files") or []
        why = (f"{node.name}'s change failed its acceptance check on a clean checkout"
               + (f" (it changed {', '.join(touched[:5])}, which the check reads: they "
                  "were reset for the check)" if touched else ""))
        # what the node declared, and nothing wider
        action = node.accept.get("on_reject") or "retry_narrower"
        if action == "drop":
            from axor_wrap.agents.worktrees import git

            git(self.git.path, "reset", "-q", "--hard", before)
            self._say(f"{why}: its change was dropped, and the tree goes on")
            return
        self._say(f"{why}: the tree stops here — "
                  + ("an operator decides what next" if action == "escalate"
                     else "retry it narrower"))
        self._halted = True

    def _accepted(self, node: NodeSpec, index: int, result: dict,
                  accept: dict | None) -> None:
        """One acceptance verdict, recorded the way an audit reads it."""
        self.acceptance.append({
            "kind": "child_accepted" if result.get("ok") else "child_rejected",
            "node": node.name, "task_id": f"{node.name}#{index}", "attempt": 1,
            "eval_ref": result.get("eval_ref", ""), "artifact_digest":
            f"git:{result.get('at_sha', '')}", "at_sha": result.get("at_sha", ""),
            "touched_eval_files": list(result.get("touched_eval_files") or []),
            "reason": "" if result.get("ok") else "the check failed on a clean checkout",
            "on_reject": "" if result.get("ok") else
            str((accept or {}).get("on_reject") or "retry_narrower"),
        })

    def report(self) -> dict:
        return {"task": self.spec.task, "nodes": self.outputs, "flow": self.flow,
                "excised": self.excised, "acceptance": self.acceptance}


# ── running one ───────────────────────────────────────────────────────────────

@dataclass
class TreeRun:
    tree_run: str
    report: dict
    spawned: list[dict]
    session: Any = None
    store: Any = None


PAID_MIX = ("mixing agent families in one tree ({families}) is on the paid plan "
            "(Team, $30 / developer / month); on the free plan a tree uses one family, "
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


def fallback_account_env(account_id: str,
                         agent: str = "claude-code") -> tuple[dict[str, str], str]:
    """A node's (or a fallback's) account's environment (its key opened in memory, named as
    issued so all the run sends is redacted) and its name in words."""
    import os

    from axor_wrap import issued
    from axor_wrap.remote import accounts, providers

    found = accounts.detect() + providers.PLANE.accounts()
    try:
        account = accounts.by_id(account_id, agent, found)
        # a provider the team's policy turned off: the tree does not start
        providers.PLANE.refuse(account)
    except ValueError as exc:
        raise TreeSpecError(str(exc)) from None
    env = accounts.spawn_env(account)
    if account.get("provider"):
        named = [n for n in os.environ.get(issued.ENV_ISSUED, "").split(",") if n]
        env[issued.ENV_ISSUED] = ",".join(
            sorted({*named, providers.preset(account["provider"])["auth"]}))
    return env, providers.label(account) if account.get("provider") else account["name"]


async def run_tree(spec: TreeSpec, workspace: str, *, report: Any = None,
                   start_sidecar: bool = True, plane: Any = None,
                   plane_url: str | None = None, env: dict | None = None,
                   tree_run: str | None = None, ask: Any = None,
                   on_note: Any = None, git: Any = None,
                   account_env: Any = None, services: bool = True,
                   messages: Any = None) -> TreeRun:
    """Run ``spec`` in ``workspace``. ``report(node_id) -> dict`` is how the
    executors learn what each node did (default: ask the workspace sidecar).
    With ``plane_url`` the tree run is a Control-Plane node of its own, named
    for the run (``tree_run``, or a fresh id), and its spawns draw the tree there.
    ``ask`` is how the tree waits after ``spec.pause_after`` (none: it does not);
    ``on_note(line)`` hears what the run as a whole should say, such as a node
    run on its fallback. ``account_env(id, agent) -> (env, name)`` is how a node's
    own account, or its fallback account, starts (default: this machine's accounts,
    axor_wrap.remote.accounts). With ``git`` (a worktrees.TreeGit) the tree works in
    its worktree, a side-by-side node's runs each in one of their own, and the
    node that keeps one of them has its choice merged. ``services=False``: its
    agents get none of the person's own MCP servers and connectors."""
    from axor_core import ChildRole, GovernedSession, presets
    from axor_core.capability.executor import CapabilityExecutor
    from axor_core.contracts.policy import ToolPolicy
    from axor_core.contracts.trace import ChildSpawnedEvent, TraceConfig
    from axor_core.federation import FederationGateway

    from axor_wrap.agents import client
    from axor_wrap.agents.runners import CliAgent

    root_dir = client.workspace_root(workspace)
    # where the agents work: the tree's worktree, else the repository, as before
    work_dir = str(git.workdir) if git is not None else root_dir
    if start_sidecar:
        client.ensure_sidecar(root_dir)
    if any((n.agent == "codex" and not n.command) or n.fallback == "codex" for n in spec.nodes):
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
    root_policy = dataclasses.replace(presets.get("federated"), name="tree:root",
                                      allow_model_switch=True, max_child_depth=1)
    read_policy = dataclasses.replace(
        root_policy, name="tree:read",
        tool_policy=ToolPolicy(allow_read=True, allow_write=False, allow_bash=True,
                               allow_search=True, allow_spawn=False))
    write_policy = dataclasses.replace(
        root_policy, name="tree:write",
        tool_policy=dataclasses.replace(root_policy.tool_policy, allow_spawn=False))
    if account_env is None:
        account_env = fallback_account_env
    # each fallback account's environment, opened once, before anything runs:
    # an account this machine does not have stops the tree now, in words
    fell = {n.fallback_account: account_env(n.fallback_account)
            for n in spec.nodes if n.fallback_account}
    # each node's own account, the same way, for its agent
    own = {(n.agent, n.account): account_env(n.account, n.agent)
           for n in spec.nodes if n.account and not n.command}
    import os

    # the board's limits reach the sidecar when each node registers (plan B1);
    # a tree with none sets the defaults
    env = {**(env if env is not None else os.environ),
           "AXOR_BOARD": json.dumps(spec.board, sort_keys=True)}
    roles = [
        ChildRole(
            node.name,
            executor=CliAgent(node.agent, node.model, workspace=work_dir, tree_run=tree_run,
                              run_base=git.base if git is not None else "", services=services,
                              role=node.name, read_only=node.access == "read",
                              command=node.command, timeout=node.timeout, report=report,
                              env=env, fallback=node.fallback,
                              fallback_model=node.fallback_model,
                              fallback_env=fell[node.fallback_account][0]
                              if node.fallback_account else None,
                              fallback_label=fell[node.fallback_account][1]
                              if node.fallback_account else "",
                              # what the node's acceptance check reads is out
                              # of its reach (plan E2)
                              protected=_protected(node, spec),
                              account_env=own[(node.agent, node.account)][0]
                              if node.account and not node.command else None),
            label=f"{node.agent}/{node.model}" if node.model else node.agent,
            policy=read_policy if node.access == "read" else write_policy,
            output="findings" if node.out == "findings" else "text",
        )
        for node in spec.nodes
    ]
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
    executor.ask, executor.on_note, executor.git = ask, on_note, git
    # ``messages() -> [text]``: what its owner wrote to it since it last asked
    executor.messages = messages
    for role in roles:
        role.executor.on_fallback = executor.note_fallback
    if start_sidecar:
        executor.hold = lambda ids, state, floor=None: client.hold(root_dir, ids, state, floor)
    for role in roles:
        role.executor.on_start = executor.note_start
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
        # each acceptance verdict as a trace line the audit reads (plan G2)
        lines += [{"kind": e["kind"], "payload": e} for e in executor.acceptance]
        lines.append({"kind": "claim", "payload": {"text": json.dumps(run.report)[:4000],
                                                   "structured": True}})
        send = getattr(plane, "deliver", None) or plane.submit
        send(lambda: plane.connector.post_trace(lines, tree_run))
    if owned is not None:
        owned.close()
    return run
