"""/clear in Claude Code ends one session id and starts the next in the same
terminal: the ended one points to it, so the phone's chat follows it there."""
from axor_wrap.remote.host import _successors

PANE = {"TMUX_PANE": "%3"}


def rec(sid: str, status: str, started: float, updated: float, pane: dict | None = None,
        agent: str = "claude-code") -> dict:
    return {"id": f"{agent}:{sid}", "agent": agent, "status": status, "started": started,
            "updated": updated, "terminal": PANE if pane is None else pane}


def test_a_session_started_in_its_pane_right_after_it_ended_is_its_next() -> None:
    assert _successors([rec("a", "ended", 100, 200), rec("b", "done", 201, 300)]) \
        == {"claude-code:a": "claude-code:b"}


def test_another_pane_a_later_start_a_running_one_or_another_agent_is_none() -> None:
    assert _successors([rec("a", "ended", 100, 200), rec("b", "done", 201, 300, {"TMUX_PANE": "%4"})]) == {}
    assert _successors([rec("a", "ended", 100, 200), rec("b", "done", 400, 500)]) == {}
    assert _successors([rec("a", "working", 100, 200), rec("b", "done", 201, 300)]) == {}
    assert _successors([rec("a", "ended", 100, 200), rec("b", "done", 201, 300, agent="codex")]) == {}
    assert _successors([rec("a", "ended", 100, 200, {}), rec("b", "done", 201, 300, {})]) == {}
