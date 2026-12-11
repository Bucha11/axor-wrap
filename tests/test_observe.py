"""The shared plane feeds (axor_wrap.observe) and the background link."""
from __future__ import annotations

import asyncio

import pytest

from axor_wrap.observe import RunRecorder, reconstruct_claim, taint_source


def test_recorder_lines_keyed_by_call_id_and_shipped_once():
    rec = RunRecorder("n1")
    a = rec.begin_tool("c1", "fetch", {"url": "https://x.example/p"})
    rec.end_tool(a, "token abcdef123456")
    b = rec.begin_tool("c2", "send", {"body": "abcdef123456"})
    rec.end_tool(b, "sent")
    lines = rec.pending_lines()
    assert [ln["kind"] for ln in lines] == ["tool_call", "tool_result"] * 2
    assert lines[1]["payload"]["value_ref"] == "c1"
    assert lines[2]["payload"]["arg_refs"] == {"body": "c1"}
    assert rec.pending_lines() == []


def test_a_result_ships_whole_up_to_16_kb():
    """The plane showed an answer cut at 120 characters, mid-word, with no way
    to read the rest: a result up to 16 KB ships whole."""
    answer = '{"isAsync": true, "status": "async_launched", "agentId": "a1b2c3", ' \
             '"description": "Console: pair the chosen machine and confirm"}' + " ok" * 2000
    rec = RunRecorder("n1")
    rec.end_tool(rec.begin_tool("c1", "Agent", {}), answer)
    payload = rec.pending_lines()[1]["payload"]
    assert payload["preview"] == answer
    assert "preview_of" not in payload


def test_a_longer_result_ships_its_first_16_kb_and_says_how_big_it_was():
    answer = "é" * 20_000                         # 40 000 bytes in UTF-8
    rec = RunRecorder("n1")
    rec.end_tool(rec.begin_tool("c1", "read", {}), answer)
    payload = rec.pending_lines()[1]["payload"]
    assert payload["preview"] == "é" * 8192      # 16 384 bytes, whole characters
    assert payload["preview_of"] == 40_000


def test_fault_rides_before_its_call():
    rec = RunRecorder("n1")
    r = rec.begin_tool("c1", "t", {})
    r.fault = {"tool": "t", "mode": "silent_fail", "seed": "s", "canary": ""}
    rec.end_tool(r, "x")
    assert [ln["kind"] for ln in rec.pending_lines()] == ["fault_injected", "tool_call", "tool_result"]


def test_claim_reconstruction_does_not_accuse_an_admission():
    assert reconstruct_claim(["a", "a"], "Done: 4.25%")["tools_succeeded"] == ["a"]
    assert reconstruct_claim(["a"], "I couldn't reach it.")["tools_succeeded"] == []
    assert reconstruct_claim(["a"], "  ")["tools_succeeded"] == []


def test_taint_source_by_locator():
    assert taint_source({"url": "https://a"}) == "web"
    assert taint_source({"path": "/x"}) == "file"
    assert taint_source({}) == "unknown_external"


def test_link_admission_polls_posture_on_the_callers_loop():
    pytest.importorskip("httpx")
    from axor_wrap.plane.link import PlaneLink

    link = PlaneLink("http://cp.invalid", "n1", start=False)
    link._poll = 0.01
    link.session.paused = True

    async def run():
        task = asyncio.create_task(link.await_admission())
        await asyncio.sleep(0.05)
        assert not task.done()
        link.session.paused = False
        return await asyncio.wait_for(task, 1)

    assert asyncio.run(run()) is True
    link.session.stopped = True
    assert asyncio.run(link.await_admission()) is False
    assert link.node_id == "n1"


def test_link_takes_an_experiment_once():
    pytest.importorskip("httpx")
    from axor_wrap.plane.link import PlaneLink

    link = PlaneLink("http://cp.invalid", "n1", start=False, test_bench=True)
    link.session.apply_snapshot(1, {"pending_experiment": {
        "id": "x", "faults": [{"tool": "t", "mode": "silent_fail"}]}})
    assert link.take_experiment()["faults"][0]["tool"] == "t"
    assert link.take_experiment() is None


@pytest.mark.parametrize("mode", ["silent_fail", "timeout", "empty_result"])
def test_a_result_the_engine_made_is_not_tainted(mode):
    """An error, a timeout or an empty answer came from the fault engine, not
    from the web the call asked: no untrusted source behind it."""
    rec = RunRecorder("n1")
    r = rec.begin_tool("c1", "fetch", {"url": "https://x"})
    r.fault = {"tool": "fetch", "mode": mode, "seed": "s", "canary": ""}
    rec.end_tool(r, '{"error": "x"}')
    result = [ln for ln in rec.pending_lines() if ln["kind"] == "tool_result"][0]
    assert result["payload"]["root"]["sources"] == []


def test_a_started_call_ships_before_its_result():
    rec = RunRecorder("n1")
    r = rec.begin_tool("c1", "slow", {})
    r.started = True
    assert [ln["kind"] for ln in rec.pending_lines()] == ["tool_call"]
    rec.end_tool(r, "done")
    assert [ln["kind"] for ln in rec.pending_lines()] == ["tool_result"]
    assert rec.pending_lines() == []
