"""One link to the plane per session: a session's profile (its provider and
region among it) is said on the link the session keeps, and no event opens
another — a link that leaked beat its heartbeat until the sidecar stopped."""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from axor_wrap.agents.events import HookEvent
from axor_wrap.agents.sidecar import Sidecar
from axor_wrap.connect import PlaneConnector


class FakeLink:
    """A PlaneLink with the real connector (its real post_profile signature)
    and no thread: what is submitted is built, and run here."""

    made: list[FakeLink] = []

    def __init__(self, url: str, node_id: str, **_kw: Any) -> None:
        self.node_id = node_id
        self.connector = PlaneConnector(url, node_id, ingest_key="ak_x.y").connect()
        self.profiles: list[dict] = []

        async def post_profile(*args: Any, **kwargs: Any) -> bool:
            self.profiles.append(kwargs)
            return True

        self.connector._client.post_profile = post_profile  # type: ignore[union-attr]
        self.closed = False
        FakeLink.made.append(self)

    def submit(self, coro_fn: Any) -> None:  # noqa: ANN401
        # as PlaneLink.submit: built here (a wrong call raises here), run on
        # the link's loop, where a failure is the link's alone
        coro = coro_fn()
        with contextlib.suppress(Exception):
            asyncio.run(coro)

    def close(self) -> None:
        self.closed = True

    def posture(self) -> str:
        return "running"

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - the rest: nothing to do
        return lambda *a, **k: None


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> list[FakeLink]:
    import axor_wrap.plane.link as link_mod

    FakeLink.made = []
    monkeypatch.setattr(link_mod, "PlaneLink", FakeLink)
    return FakeLink.made


def test_a_session_with_a_provider_keeps_one_link_and_says_its_region(
        tmp_path: Any, links: list[FakeLink]) -> None:  # noqa: ANN401
    car = Sidecar(str(tmp_path), plane_url="https://plane.test")

    def event(kind: str, **kw: Any) -> HookEvent:  # noqa: ANN401
        return HookEvent("claude-code", kind, "s-1", cwd=str(tmp_path), provider="anthropic",
                         region="global", **kw)

    car.handle(event("session_start"))
    for _ in range(3):
        car.handle(event("pre_tool", tool="Read", tool_input={"file_path": "a.py"}))
        car.handle(event("post_tool", tool="Read", tool_input={"file_path": "a.py"},
                         tool_response="x"))
    assert len(links) == 1
    assert links[0].profiles == [{"provider": "anthropic", "region": "global"}]


def test_a_profile_that_cannot_be_said_opens_no_second_link(
        tmp_path: Any, links: list[FakeLink], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    def broken(self: PlaneConnector, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        raise TypeError("post_profile() got an unexpected keyword argument")

    monkeypatch.setattr(PlaneConnector, "post_profile", broken)
    car = Sidecar(str(tmp_path), plane_url="https://plane.test")
    for kind in ("session_start", "prompt", "stop"):
        answer = car.handle(HookEvent("claude-code", kind, "s-1", cwd=str(tmp_path),
                                      provider="anthropic", region="global"))
        assert "error" not in answer
    assert len(links) == 1


def test_a_tree_runs_agent_says_its_tree_in_its_profile(
        tmp_path: Any, links: list[FakeLink]) -> None:  # noqa: ANN401
    car = Sidecar(str(tmp_path), plane_url="https://plane.test")
    car.handle(HookEvent("claude-code", "session_start", "s-1", cwd=str(tmp_path),
                         node_id="node_0a1b2c3d4e5f", parent_node="tree-t", tree_run="tree-t"))
    assert links[0].node_id == "node_0a1b2c3d4e5f"
    assert links[0].profiles == [{"parent": "tree-t"}]
