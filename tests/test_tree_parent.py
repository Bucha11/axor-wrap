"""A tree run's agent says whose it is. It reports under the kernel's node id
(node_…), which says nothing on the plane; a run that never ended tied its
agents to nothing, and the plane listed them as production agents."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from axor_wrap.agents import runners
from axor_wrap.agents.tree import TreeExecutor, parse_tree


def _started(lineage: Any) -> tuple[str, list[tuple]]:  # noqa: ANN401
    """AXOR_PARENT_NODE the agent is started with, and what on_start was told."""
    seen: dict[str, str] = {}
    told: list[tuple] = []
    node = runners.CliAgent("claude-code", workspace=".", tree_run="tree-t", role="review",
                            on_start=lambda *a: told.append(a))

    async def run(task: str, env: dict, cwd: str = "") -> tuple:
        seen.update(env)
        return "ok", {}, None, ""

    node._run = run  # type: ignore[method-assign]
    envelope = SimpleNamespace(node_id="node_0a1b2c3d4e5f", task="read it", lineage=lineage)

    async def go() -> None:
        async for _ in node.stream(envelope):
            pass

    asyncio.run(go())
    return seen["AXOR_PARENT_NODE"], told


def test_the_roots_child_is_the_runs_and_a_deeper_one_its_parents() -> None:
    # the kernel's root is the tree run on the plane
    assert _started(SimpleNamespace(parent_id="node_root00000000", depth=1)) == (
        "tree-t", [("node_0a1b2c3d4e5f", "read it", "tree-t")])
    assert _started(SimpleNamespace(parent_id="node_mid000000000", depth=2))[0] == "node_mid000000000"


def test_a_child_is_tied_to_its_parent_as_it_starts() -> None:
    posted: list[tuple] = []

    class Connector:
        async def post_trace(self, lines: list, run: str) -> None:
            posted.append((lines, run))

        async def post_tree(self, *_a: Any) -> None:  # noqa: ANN401
            return None

    plane = SimpleNamespace(node_id="tree-t", connector=Connector(),
                            submit=lambda fn: asyncio.run(fn()))
    spec = parse_tree({"task": "t", "nodes": {"review": {"agent": "claude-code"}}})
    executor = TreeExecutor(spec, SimpleNamespace(items={}), plane)
    executor.note_start("node_0a1b2c3d4e5f", "read it", "tree-t")
    assert posted == [([{"kind": "node_spawned", "payload": {
        "child_id": "node_0a1b2c3d4e5f", "parent_id": "tree-t", "edge_kind": "delegation",
        "tree_run": "tree-t"}}], "tree-t")]
