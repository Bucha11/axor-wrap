"""A session another tool started says which (outside-tools §8.1): the hook
reads the tool's own mark in its environment, the sidecar sends it with the
session's profile, and the host's record keeps it for the phone's list."""
from __future__ import annotations

from pathlib import Path

import pytest

from axor_wrap.agents.events import LAUNCHERS, HookEvent, launcher_of, parse_event
from axor_wrap.agents.sidecar import Sidecar
from tests.test_session_link import FakeLink, links  # noqa: F401 - the fixture


@pytest.mark.parametrize(("env", "said"), [
    ({"ORCA_WORKTREE_ID": "wt-7"}, "orca"),
    ({"ORCA_TERMINAL_HANDLE": "term-2"}, "orca"),
    ({"BB_THREAD_ID": "th_1"}, "bb"),
    ({"GNOMISH_TASK_ID": "task-9"}, "gnomish"),
    # T3 Code: its agents carry the thread; Codex's app-server only the mark connect sets
    ({"T3CODE_THREAD_ID": "thr_4"}, "t3code"),
    ({"AXOR_LAUNCHER": "t3code"}, "t3code"),
    ({"AXOR_LAUNCHER": "legion"}, "legion"),
    ({"AXOR_LAUNCHER": "Orca"}, "orca"),
    # axor's own plugin says so outright: that holds over another tool's mark
    ({"AXOR_LAUNCHER": "orca", "BB_THREAD_ID": "th_1"}, "orca"),
    ({"AXOR_LAUNCHER": "something-else"}, ""),
    ({"AXOR_LAUNCHER": "something-else", "GNOMISH_TASK_ID": "t"}, "gnomish"),
    ({"ORCA_WORKTREE_ID": ""}, ""),
    ({}, ""),
])
def test_the_launcher_is_read_from_the_tool_s_mark(env: dict, said: str) -> None:
    assert launcher_of(env) == said
    assert said in (*LAUNCHERS, "")
    event = parse_event("claude-code", {"session_id": "s", "hook_event_name": "SessionStart"}, env)
    assert event.launcher == said


def test_the_session_s_profile_says_its_launcher(
        tmp_path: Path, links: list[FakeLink]) -> None:  # noqa: F811
    car = Sidecar(str(tmp_path), plane_url="https://plane.test")
    car.handle(HookEvent("claude-code", "session_start", "s-1", cwd=str(tmp_path), launcher="orca"))
    car.handle(HookEvent("claude-code", "session_start", "s-2", cwd=str(tmp_path)))
    assert links[0].profiles == [{"launcher": "orca"}]
    assert links[1].profiles == [{}]


def test_the_launcher_goes_on_the_wire_to_the_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    """PlaneConnector → PlaneClient: the field is in the request body."""
    import asyncio

    from axor_wrap.plane import client as client_mod
    from axor_wrap.plane.client import PlaneClient

    sent: list[dict] = []

    class _Response:
        status_code = 200

        def json(self) -> dict:
            return {}

    class _Http:
        def __init__(self, *a: object, **k: object) -> None:
            pass

        async def __aenter__(self) -> _Http:
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

        async def post(self, url: str, json: dict, headers: dict) -> _Response:  # noqa: A002
            sent.append({"url": url, **json})
            return _Response()

    class _Httpx:
        AsyncClient = _Http
        HTTPError = Exception

    monkeypatch.setattr(client_mod, "_httpx", lambda: _Httpx)
    plane = PlaneClient.__new__(PlaneClient)
    plane._base = "https://plane.test"
    plane.session = type("S", (), {"node_id": "claude-code-x", "test_bench": False})()
    plane._auth = lambda: {}
    assert asyncio.run(plane.post_profile("coding", "claude-code", "dev", launcher="bb"))
    assert asyncio.run(plane.post_profile("coding", "claude-code", "dev"))
    assert sent[0]["url"].endswith("/v1/plane/claude-code-x/profile")
    assert sent[0]["launcher"] == "bb" and "launcher" not in sent[1]


def test_the_host_s_session_record_keeps_the_launcher() -> None:
    from axor_wrap.remote import registry

    start = parse_event("claude-code", {"session_id": "s-9", "cwd": "/w",
                                        "hook_event_name": "SessionStart"}, {"BB_THREAD_ID": "t"})
    path = registry.record(start, {"BB_THREAD_ID": "t"})
    assert path is not None
    assert registry.load("claude-code:s-9")["launcher"] == "bb"
    # a later event of the same session keeps it
    prompt = parse_event("claude-code", {"session_id": "s-9", "cwd": "/w", "prompt": "hi",
                                         "hook_event_name": "UserPromptSubmit"}, {})
    registry.record(prompt, {})
    assert registry.load("claude-code:s-9")["launcher"] == "bb"
    other = parse_event("claude-code", {"session_id": "s-10", "cwd": "/w",
                                        "hook_event_name": "SessionStart"}, {})
    registry.record(other, {})
    assert "launcher" not in registry.load("claude-code:s-10")


def test_the_phone_s_list_says_the_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.remote import profiles, registry
    from axor_wrap.remote.host import Host
    from tests.test_daemon import _Plane

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))
    for sid, env in (("s1", {"ORCA_WORKTREE_ID": "w"}), ("s2", {})):
        registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": sid,
                                                    "cwd": str(tmp_path)}, env), {"HOME": "/h"})
    host = Host(_Plane(), machine="m", backends=[], load_profiles=lambda: None)
    rows = {r["session_id"]: r for r in host.snapshot()}
    assert rows["s1"]["launcher"] == "orca" and "launcher" not in rows["s2"]
