"""A tree of coding agents under the kernel: planner → five readers → implementer."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from axor_wrap.agents.context import ContextStore
from axor_wrap.agents.tree import TreeSpecError, node_prompt, parse_tree, run_tree

FAKE = str(Path(__file__).parent / "fixtures" / "fake_agent.py")
PKG = str(Path(__file__).resolve().parents[1])


def spec(**over):
    cmd = [sys.executable, FAKE, "{prompt}"]
    tree = {"task": "Add rate limiting to the auth module", "nodes": {
        "plan": {"agent": "claude-code", "model": "claude-fable-5-2", "out": "plan",
                 "command": cmd},
        "read": {"agent": "codex", "model": "luna", "count": 5, "access": "read",
                 "shard": "plan.questions", "out": "findings", "command": cmd},
        "impl": {"agent": "claude-code", "model": "claude-opus-5-5", "command": cmd},
    }}
    tree.update(over)
    return parse_tree(tree)


@pytest.fixture
def workspace(tmp_path, monkeypatch, stop_sidecar):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.py").write_text("def login(): ...\n")
    sock = str(tmp_path / "side.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", sock)
    monkeypatch.setenv("AXOR_SIDECAR_IDLE", "20")
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    monkeypatch.setenv("PYTHONPATH", PKG + os.pathsep + os.environ.get("PYTHONPATH", ""))
    yield str(tmp_path)
    stop_sidecar(sock)
    time.sleep(0.1)


async def test_planner_readers_implementer(workspace) -> None:
    run = await run_tree(spec(), workspace)
    nodes = run.report["nodes"]
    assert [o["status"] for o in nodes["plan"]] == ["ok"]
    assert [o["status"] for o in nodes["read"]] == ["ok"] * 5

    # the tree, as the kernel's spawn events recorded it
    assert [s["role"] for s in run.spawned] == ["plan"] + ["read"] * 5 + ["impl"]
    assert {s["executor"] for s in run.spawned if s["role"] == "read"} == {"codex/luna"}
    assert all(s["parent_id"] == run.tree_run for s in run.spawned)

    readers = [json.loads(o["output"]) for o in nodes["read"]]
    # each reader's findings were checked against the file it actually read
    assert all(r["verified"] == 1 and r["unverified"] == 1 for r in readers)

    impl = json.loads(nodes["impl"][0]["output"])
    assert impl == {"saw_verified": True, "saw_unverified": True, "saw_plan": True}


async def test_readers_split_the_questions_and_cannot_write(workspace) -> None:
    run = await run_tree(spec(), workspace)
    # the raw answers are inside the checked findings' source: re-run the
    # reader view through the sidecar is not needed — the fake reports in "mine"
    import axor_wrap.agents.client as client

    root = client.workspace_root(workspace)
    reads = [s["child_id"] for s in run.spawned if s["role"] == "read"]
    reports = [client.node_report(root, n) for n in reads]
    assert all(r["known"] for r in reports)
    # every reader read src/auth.py through the shell, and none wrote
    assert all(any(c[0] == "bash" for c in r["calls"]) for r in reports)
    assert not any(c[0] == "write" for r in reports for c in r["calls"])


async def test_a_node_its_hooks_never_saw_hands_on_untrusted(workspace) -> None:
    """A CLI that ran without the hooks firing is ungoverned as far as anyone
    can tell: its answer is untrusted. It is not pushed to the next stage —
    not its plan, not its questions — only listed by ref, to pull on purpose."""
    silent = [sys.executable, "-c",
              "import json; print(json.dumps({'type':'result','result': json.dumps("
              "{'steps':['x'],'questions':['q0']})}))"]
    tree = spec()
    tree.node("plan").command = silent
    run = await run_tree(tree, workspace)
    assert run.report["nodes"]["plan"][0]["status"] == "ok"
    assert run.store.items["plan#0"].untrusted
    for i in range(5):
        flow = run.report["flow"][f"read#{i}"]
        assert flow["withheld"] == ["plan#0"] and flow["pushed"] == []
    # nothing of the plan reached a reader's task, so the readers ran
    assert all(o["status"] == "ok" for o in run.report["nodes"]["read"])


async def test_a_step_the_kernel_refuses_says_so_in_words(workspace) -> None:
    """The answer of a step that read text from outside names what the task
    names: the kernel sees the same words in the next step's task."""
    silent = [sys.executable, "-c", "import json; print(json.dumps({'type':'result','result': 'I read ledger/journal.py'}))"]
    tree = spec()
    tree.task = "Change ledger/journal.py"
    tree.node("plan").command = silent
    tree.node("read").count = 1
    run = await run_tree(tree, workspace)
    assert {o["status"] for o in run.report["nodes"]["read"]} == {"denied"}
    assert "an earlier step had read text from outside" in run.report["nodes"]["read"][0]["reason"]


@pytest.mark.parametrize("mark, sources, outside, goes_on", [
    ("peer:github", ["unknown_external"], True, True),       # it read back what it wrote for that task
    ("peer:github", [], True, True),
    ("peer:github", ["unknown_external", "web"], True, False), ("peer:github", ["mcp"], True, False),
    ("peer:github", ["file"], True, False),                  # a file marked for having misled agents
    ("peer:github", ["unknown_external"], False, False),     # the mark did not reach that step
    ("own:program-p", ["unknown_external"], True, False), ("", ["unknown_external"], True, False)])
async def test_a_task_from_outside_goes_through_its_steps_and_what_they_read_still_counts(
        workspace, mark, sources, outside, goes_on) -> None:
    says = [sys.executable, "-c", "import json; print(json.dumps({'type':'result','result': 'I read ledger/journal.py'}))"]
    tree = spec()
    tree.task = "Change ledger/journal.py"
    tree.node("plan").command = says
    tree.node("read").count = 1
    run = await run_tree(tree, workspace, env={**os.environ, "AXOR_TASK_FROM": mark}, report=lambda _n: {
        "known": True, "calls": [], "sources": sources, "outside": outside})
    assert (run.report["nodes"]["read"][0]["status"] == "ok") is goes_on


async def test_untrusted_content_pushed_anyway_is_stopped_by_the_kernel(workspace) -> None:
    """The layer under the flow: if a rewrite DID carry an untrusted answer into
    a task (here, forced), the spawn gate sees it in derived_from and denies."""
    from axor_wrap.agents import context as ctx

    silent = [sys.executable, "-c",
              "import json; print(json.dumps({'type':'result','result': json.dumps("
              "{'steps':['x'],'questions':['q0']})}))"]
    tree = spec()
    tree.node("plan").command = silent
    real = ctx.ContextStore.compose

    def leaky(self, nodes, focus, budget):
        out = real(self, nodes, focus, budget)
        out["pushed"] += out["withheld"]
        out["derived_from"] += [i.raw for i in out["withheld"]]
        return out

    ctx.ContextStore.compose = leaky
    try:
        run = await run_tree(tree, workspace)
    finally:
        ctx.ContextStore.compose = real
    assert all(o["status"] == "denied" for o in run.report["nodes"]["read"])


def test_specs_are_checked() -> None:
    with pytest.raises(TreeSpecError, match="waits for"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "codex", "after": ["b"]}}})
    with pytest.raises(TreeSpecError, match="count"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "codex", "count": 9}}})
    with pytest.raises(TreeSpecError, match="shard"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "codex"},
                                          "b": {"agent": "codex", "shard": "a.questions"}}})
    with pytest.raises(TreeSpecError, match="agent"):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "cursor"}}})
    stages = spec().stages()
    assert [[n.name for n in s] for s in stages] == [["plan"], ["read"], ["impl"]]


def test_each_reader_gets_its_own_share_of_the_questions() -> None:
    tree = spec()
    store = ContextStore()
    store.add_answer("plan", 0, "plan", json.dumps(
        {"steps": ["s"], "questions": [f"q{i}" for i in range(7)]}))
    shares = [[line[2:] for line in node_prompt(tree, tree.node("read"), i, store)[0]
               .splitlines() if line.startswith("- q")] for i in range(5)]
    assert shares == [["q0", "q5"], ["q1", "q6"], ["q2"], ["q3"], ["q4"]]


async def test_an_operator_cut_from_the_plane_never_reaches_the_next_stage(workspace) -> None:
    from tests.test_context import _Excising

    plane = _Excising(["read#2"])
    run = await run_tree(spec(), workspace, plane=plane)
    assert run.report["excised"] == ["read#2/f0", "read#2/f1"]
    assert not any(r.startswith("read#2/") for r in run.report["flow"]["impl#0"]["pushed"])


async def test_the_tree_shows_itself_to_the_plane_as_it_goes(workspace) -> None:
    import asyncio

    snapshots: list[dict] = []

    class _Plane:
        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                snapshots.append(snap)

            @staticmethod
            async def post_trace(lines, run_id):
                pass

        @staticmethod
        def submit(fn):
            asyncio.get_event_loop().create_task(fn())

    run = await run_tree(spec(), workspace, plane=_Plane())
    await asyncio.sleep(0.1)
    statuses = [s["status"] for s in snapshots]
    assert statuses[-1] == "done" and "running" in statuses
    last = snapshots[-1]
    assert last["stages"] == [["plan"], ["read"], ["impl"]]
    readers = last["nodes"]["read"]["runs"]
    assert len(readers) == 5 and all(r["node_id"].startswith("node_") for r in readers)
    assert {r["node_id"] for r in readers} == \
        {s["child_id"] for s in run.spawned if s["role"] == "read"}
    assert all(r["verified"] == 1 and r["unverified"] == 1 for r in readers)
    assert any(i["kind"] == "finding" and i["verified"] for i in last["items"])
    # a run appeared while it was running, before its stage finished
    assert any(any(r.get("status") == "running" for r in s["nodes"]["read"]["runs"])
               for s in snapshots)


async def test_a_slow_snapshot_never_overwrites_a_newer_one(workspace) -> None:
    """The plane keeps the last snapshot it was sent. Sent side by side, an
    early one that took longer landed last: the readers vanished from a running
    tree, and a finished tree was put back to "running" for good."""
    import asyncio
    import itertools

    held: dict = {}
    delays = itertools.cycle([0.05, 0.0, 0.02])

    class _Plane:
        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                await asyncio.sleep(next(delays))
                held["last"] = snap

            @staticmethod
            async def post_trace(lines, run_id):
                pass

        @staticmethod
        def submit(fn):
            asyncio.get_event_loop().create_task(fn())

        deliver = submit

    await run_tree(spec(), workspace, plane=_Plane())
    await asyncio.sleep(0.5)
    last = held["last"]
    assert last["status"] == "done"
    assert len(last["nodes"]["read"]["runs"]) == 5
    assert all(r["node_id"].startswith("node_") for r in last["nodes"]["read"]["runs"])


# ── the free plan: one agent family per tree ──────────────────────────────────

MIXED = {"task": "t", "nodes": {"impl": {"agent": "claude-code"},
                                "review": {"agent": "codex", "after": ["impl"]}}}
ONE = {"task": "t", "nodes": {"impl": {"agent": "claude-code"},
                              "review": {"agent": "claude-code", "after": ["impl"]}}}


def test_one_agent_family_needs_no_plan() -> None:
    from axor_wrap.agents.tree import plan_check

    def never(*_a):  # noqa: ANN002, ANN202
        raise AssertionError("a one-family tree asks nobody")

    assert plan_check(parse_tree(ONE), None, fetch=never) is None


def test_mixing_families_needs_a_paid_workspace() -> None:
    from axor_wrap.agents.tree import plan_check

    spec = parse_tree(MIXED)
    no_plane = plan_check(spec, None)
    assert no_plane and "claude-code + codex" in no_plane and "axor-wrap connect" in no_plane
    free = plan_check(spec, "http://cp", "k", fetch=lambda *_: {"agent_families": 1})
    assert free and "Upgrade" in free
    assert plan_check(spec, "http://cp", "k", fetch=lambda *_: {"agent_families": None}) is None

    def down(*_a):  # noqa: ANN002, ANN202
        raise OSError("connection refused")

    assert "could not be asked" in plan_check(spec, "http://cp", fetch=down)


def test_cli_refuses_a_mixed_tree_without_a_paid_plane(tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture) -> None:
    from axor_wrap import cli

    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    path = tmp_path / "axor.tree.json"
    path.write_text(json.dumps(MIXED))
    assert cli.main(["tree", "check", str(path)]) == cli.EXIT_OK
    assert "paid plan" in capsys.readouterr().err
    assert cli.main(["tree", "run", str(path), "--workspace", str(tmp_path)]) == cli.EXIT_EMPTY
    assert "error: mixing agent families" in capsys.readouterr().err


async def test_a_tree_stopped_from_the_plane_runs_no_further_stage(workspace) -> None:
    """Stopped after its plan: the readers and the implementer never start, and
    they are said to be stopped — the tree is not "done"."""
    import asyncio

    snapshots: list[dict] = []

    class _Plane:
        state = "running"

        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                snapshots.append(snap)
                if snap["nodes"]["plan"]["runs"] and \
                        snap["nodes"]["plan"]["runs"][0].get("status") == "ok":
                    _Plane.state = "stopped"

            @staticmethod
            async def post_trace(lines, run_id):
                pass

        @staticmethod
        def posture():
            return _Plane.state

        @staticmethod
        def submit(fn):
            asyncio.get_event_loop().create_task(fn())

    run = await run_tree(spec(), workspace, plane=_Plane())
    await asyncio.sleep(0.1)
    nodes = run.report["nodes"]
    assert [o["status"] for o in nodes["plan"]] == ["ok"]
    assert [o["status"] for o in nodes["read"]] == ["stopped"] * 5
    assert [o["status"] for o in nodes["impl"]] == ["stopped"]
    assert snapshots[-1]["status"] == "stopped"


# ── a queued tree's recipe: waiting after the plan, a fallback agent ─────────

@pytest.mark.parametrize("answer", ["continue", "stop"])
async def test_the_tree_waits_after_the_plan_until_its_owner_says(workspace, answer) -> None:
    """"Ask me after the plan": the planner's steps are shown, and nothing
    after it starts before the owner's word — continue runs the rest, stop
    leaves it stopped."""
    asked: list[dict] = []

    async def ask(what: dict) -> str:
        asked.append(what)
        return answer

    run = await run_tree(spec(pause_after="plan"), workspace, ask=ask)
    assert [a["node"] for a in asked] == ["plan"]
    assert "1. add a limiter" in asked[0]["plan"]
    nodes = run.report["nodes"]
    assert [o["status"] for o in nodes["plan"]] == ["ok"]
    want = "ok" if answer == "continue" else "stopped"
    assert [o["status"] for o in nodes["read"]] == [want] * 5
    assert [o["status"] for o in nodes["impl"]] == [want]


async def test_a_node_whose_agent_is_out_of_quota_runs_on_its_fallback(
        workspace, tmp_path, monkeypatch) -> None:
    """Codex's reader says it hit its usage limit: the same prompt runs on
    Claude Code (a stand-in `claude` here), and the tree says so on the run."""
    if os.name == "nt":
        pytest.skip("the stand-in claude is a POSIX script")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(f"#!{sys.executable}\nimport json\n"
                      "print(json.dumps({'type': 'result', 'result': json.dumps({'findings': []})}))\n")
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    quota = [sys.executable, "-c",
             "import json, sys; print(json.dumps({'type': 'error', 'message': "
             "\"You've hit your usage limit.\"})); sys.exit(1)"]
    tree = spec()
    tree.node("read").command = quota
    tree.node("read").fallback = "claude-code"
    snapshots: list[dict] = []

    class _Plane:
        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                snapshots.append(snap)

            @staticmethod
            async def post_trace(lines, run_id):
                pass

        @staticmethod
        def posture():
            return "running"

        @staticmethod
        def submit(fn):
            import asyncio

            asyncio.get_event_loop().create_task(fn())

    notes: list[str] = []
    run = await run_tree(tree, workspace, plane=_Plane(), on_note=notes.append)
    import asyncio

    await asyncio.sleep(0.1)
    assert [o["status"] for o in run.report["nodes"]["read"]] == ["ok"] * 5
    assert notes == ["read: codex was out of quota → read by claude-code"] * 5
    runs = snapshots[-1]["nodes"]["read"]["runs"]
    assert [r.get("fallback") for r in runs] == ["codex was out of quota → read by claude-code"] * 5


async def test_a_tree_whose_agents_never_ran_has_no_answer_from_them(workspace) -> None:
    """Every node's agent exited 1 at once, saying only why on stderr (Claude
    Code refusing to run as root): no run is an answer, each failed with
    what its agent said last — never an item headed "[claude-code exited 1 …]"."""
    refuse = [sys.executable, "-c",
              "import sys; sys.stderr.write('Error: --dangerously-skip-permissions cannot be "
              "used with root/sudo privileges for security reasons\\n'); sys.exit(1)"]
    tree = spec()
    for node in tree.nodes:
        node.command = refuse
    run = await run_tree(tree, workspace)
    every = [o for outs in run.report["nodes"].values() for o in outs]
    assert every and not [o for o in every if o["status"] == "ok"]
    assert [o["status"] for o in run.report["nodes"]["plan"]] == ["failed"]
    reason = run.report["nodes"]["plan"][0]["reason"]
    assert reason.startswith("claude-code/claude-fable-5-2 exited 1: ")
    assert "cannot be used with root/sudo privileges" in reason
    assert not run.store.items


# ── a step that asks its person; a plan corrected before the rest runs ───────

class _Plane:
    """A plane that keeps every snapshot the tree posts."""

    def __init__(self) -> None:
        self.snapshots: list[dict] = []
        plane = self

        class connector:  # noqa: N801
            @staticmethod
            async def post_tree(snap):
                plane.snapshots.append(snap)

            @staticmethod
            async def post_trace(lines, run_id):
                pass

        self.connector = connector

    @staticmethod
    def posture():
        return "running"

    @staticmethod
    def submit(fn):
        import asyncio

        asyncio.get_event_loop().create_task(fn())


async def test_a_step_that_asks_waits_for_the_answer_and_runs_again_with_it(
        workspace, monkeypatch) -> None:
    """impl asks which store to use (the ask tool's file): the tree waits for
    its person with the question, and the step runs again with their answer.
    The tree keeps both runs on the step, the question and the answer."""
    monkeypatch.setenv("FAKE_ASK", "impl")
    asked: list[dict] = []

    async def ask(what: dict):
        asked.append(what)
        return "continue", "Redis"

    plane = _Plane()
    run = await run_tree(spec(), workspace, ask=ask, plane=plane)
    import asyncio

    await asyncio.sleep(0.1)
    assert asked == [{"node": "impl", "run": 0,
                      "question": "Which store should the limiter use: Redis or memory?"}]
    (impl,) = run.report["nodes"]["impl"]
    assert impl["status"] == "ok" and json.loads(impl["output"])["answer"] == "Redis"
    assert [s["role"] for s in run.spawned].count("impl") == 2
    (shown,) = plane.snapshots[-1]["nodes"]["impl"]["runs"]
    assert shown["status"] == "ok" and "question" not in shown
    (earlier,) = shown["rounds"]
    assert earlier["question"].startswith("Which store") and earlier["answer"] == "Redis"
    assert earlier["node_id"] and earlier["node_id"] != shown["node_id"]
    # while it waited, the run said it needs its person, with the question
    waiting = [s for s in plane.snapshots if s["status"] == "paused"]
    assert waiting and waiting[0]["nodes"]["impl"]["runs"][0]["status"] == "needs_you"
    assert waiting[0]["nodes"]["impl"]["runs"][0]["question"].startswith("Which store")


async def test_a_step_that_asks_and_is_stopped_stops_the_tree(workspace, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_ASK", "plan")

    async def ask(what: dict):
        return "stop", ""

    run = await run_tree(spec(), workspace, ask=ask)
    nodes = run.report["nodes"]
    assert [o["status"] for o in nodes["plan"]] == ["stopped"]
    assert nodes["plan"][0]["reason"] == "stopped while it waited for your answer"
    assert [o["status"] for o in nodes["read"]] == ["stopped"] * 5
    assert [o["status"] for o in nodes["impl"]] == ["stopped"]


async def test_a_step_that_asks_with_nobody_to_answer_says_its_question(
        workspace, monkeypatch) -> None:
    """`axor-wrap tree run` has nobody to wait for: the step ends "needs
    you" with its question, never as an answer the next step builds on."""
    monkeypatch.setenv("FAKE_ASK", "impl")
    run = await run_tree(spec(), workspace)
    (impl,) = run.report["nodes"]["impl"]
    assert impl["status"] == "needs_you"
    assert impl["question"] == "Which store should the limiter use: Redis or memory?"
    assert impl["reason"].startswith("asks you: Which store")
    assert not [i for i in run.store.items.values() if i.node == "impl"]


async def test_what_the_owner_changes_in_the_plan_reaches_the_steps_after(workspace) -> None:
    async def ask(what: dict):
        return "continue", "Keep the limit per user, not per IP."

    plane = _Plane()
    run = await run_tree(spec(pause_after="plan"), workspace, ask=ask, plane=plane)
    import asyncio

    await asyncio.sleep(0.1)
    impl = json.loads(run.report["nodes"]["impl"][0]["output"])
    assert impl["change"] == "Keep the limit per user, not per IP."
    assert plane.snapshots[-1]["nodes"]["plan"]["told"] == "Keep the limit per user, not per IP."


def test_every_step_is_told_how_to_ask_its_person() -> None:
    tree = spec()
    store = ContextStore()
    prompt, _ = node_prompt(tree, tree.node("impl"), 0, store)
    assert "axor_context tool ask(question)" in prompt


async def test_tree_nodes_run_with_the_context_integrity_default(workspace, monkeypatch) -> None:
    """G1: the tree's root session (and so every in-process child, which
    inherits its ledger) uses the kernel's "context" integrity default."""
    import axor_core

    made = []
    real = axor_core.GovernedSession

    class _Recording(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)

    # run_tree imports it from axor_core inside the function
    monkeypatch.setattr(axor_core, "GovernedSession", _Recording)
    await run_tree(spec(), workspace)
    assert made, "run_tree built no GovernedSession"
    assert all(s._taint_engine.integrity_default == "context" for s in made)


# ── what its owner writes to it as it works ──────────────────────────────────

def test_what_the_person_wrote_is_in_every_later_steps_prompt(tmp_path) -> None:
    store = ContextStore(str(tmp_path / "ctx.json"), lambda _t: (False, []))
    s = spec()
    prompt, _ = node_prompt(s, s.node("impl"), 0, store, said=["keep it in memory", "no new dependency"])
    assert "the person who started it wrote to its agents" in prompt
    assert "- keep it in memory\n- no new dependency" in prompt
    plain, _ = node_prompt(s, s.node("impl"), 0, store)
    assert "wrote to its agents" not in plain


async def test_a_message_while_a_stage_works_runs_that_stage_again_with_it(workspace) -> None:
    """Written while the plan was at work: the plan goes again with it (its
    answer taken from the run after), and the steps after start told it."""
    calls: list[int] = []

    def messages() -> list[str]:
        calls.append(1)
        # asked at the plan's start (nothing yet), then after it: the message
        return ["use Redis"] if len(calls) == 2 else []

    run = await run_tree(spec(), workspace, messages=messages)
    roles = [s["role"] for s in run.spawned]
    assert roles.count("plan") == 2 and roles.count("impl") == 1
    assert [o["status"] for o in run.report["nodes"]["plan"]] == ["ok"]
    assert [o["status"] for o in run.report["nodes"]["impl"]] == ["ok"]
