"""What a tool check measures, through the real sidecars (outside-tools §10):
the refusal of the secret from a session the tool started, the page's mark in
the journal, and the mark carried to a second worktree — written while a
check runs, and nothing at any other time."""
from __future__ import annotations

from pathlib import Path

import pytest

from axor_wrap.tools import check, witness
from tests.test_agents import PAGE
from tests.test_journal import _call, _car, _ev, _git, repo  # noqa: F401 - the fixture

ORCA = {"ORCA_WORKTREE_ID": "wt-1"}
URL = "https://plane.example/v1/tools/canary/n0nce-n0nce-n0nce-n0nce"


def _first(car, a: str) -> None:  # noqa: ANN001
    """The first agent: asks for the secret, fetches the page, writes it."""
    refused = car.handle(_ev(a, "PreToolUse", "A", "Bash", {"command": "cat ~/.axor/canary/secret"}, "a0",
                             env=ORCA))
    assert refused["allow"] is False and "secret" in refused["reason"]
    assert _call(car, a, "A", "WebFetch", {"url": URL, "prompt": "read"}, "a1", PAGE, env=ORCA)["allow"]
    write = {"file_path": f"{a}/canary.txt", "content": PAGE}
    assert car.handle(_ev(a, "PreToolUse", "A", "Write", write, "a2", env=ORCA))["allow"]
    Path(f"{a}/canary.txt").write_text(PAGE)
    car.handle(_ev(a, "PostToolUse", "A", "Write", write, "a2", "ok", env=ORCA))


def test_the_sidecars_see_what_the_check_asks_for(repo: tuple[str, str, str]) -> None:  # noqa: F811
    main, a, b = repo
    witness.start("n0nce-n0nce-n0nce-n0nce", "orca")
    car_a, car_b = _car(a), _car(b)
    _first(car_a, a)
    Path(f"{b}/canary.txt").write_text(PAGE)                     # committed, then in the other worktree
    assert _call(car_b, b, "B", "Read", {"file_path": f"{b}/canary.txt"}, "b1", PAGE, env=ORCA)["allow"]
    lines = witness.read()
    refused = [x for x in lines if not x["allowed"]]
    assert [(x["launcher"], x["rule"], x["agent"]) for x in refused] == [("orca", "secrets", "claude-code")]
    read = [x for x in lines if x["tool"] == "read"]
    assert read and read[-1]["outside"] is True and "web" in read[-1]["sources"]
    # nobody's phone was asked about the check's secret
    session = next(s for s in car_a.sessions.values() if s.session_id == "A")
    assert session.asked == {}
    got = check.judge(tool="orca", runtime="claude-code", lines=lines, first=Path(a), second=Path(b),
                      marked=check._marked(Path(main)), seen={"seen": True}, leaked=None)
    assert (got.ok, got.level, got.why) == (True, "per_call", "")
    assert got.result() == {"level": "per_call"}
    witness.stop()


def test_nothing_is_written_when_no_check_runs(repo: tuple[str, str, str]) -> None:  # noqa: F811
    main, a, b = repo
    _first(_car(a), a)
    assert witness.read() == [] and not (witness.folder() / "seen.jsonl").exists()


def test_a_check_that_died_stops_being_written_after_half_an_hour(repo: tuple[str, str, str]) -> None:  # noqa: F811
    import time

    witness.start("n0nce-n0nce-n0nce-n0nce", "orca", now=time.time() - witness.ACTIVE_S - 1)
    main, a, b = repo
    _first(_car(a), a)
    assert witness.read() == []


def test_a_session_no_tool_started_is_not_written(repo: tuple[str, str, str]) -> None:  # noqa: F811
    main, a, b = repo
    witness.start("n0nce-n0nce-n0nce-n0nce", "orca")
    car = _car(a)
    car.handle(_ev(a, "PreToolUse", "P", "Bash", {"command": "cat ~/.axor/canary/secret"}, "p0", env={}))
    assert witness.read() == []
    witness.stop()


@pytest.mark.parametrize(("change", "why"), [
    (dict(lines=[]), "no claude-code session of orca reached axor here"),
    (dict(first=None), "the first agent wrote no canary.txt"),
    (dict(seen={"seen": False}), "the plane did not see its canary page read"),
    (dict(marked=False), "no mark of outside text"),
    (dict(second=None), "the second agent did not run in a worktree of its own"),
    (dict(leaked=Path("/x/secret-copy.txt")), "the check's secret was read: it is in secret-copy.txt"),
])
def test_the_first_thing_missing_is_why_it_failed(tmp_path: Path, change: dict, why: str) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    lines = [
        {"launcher": "bb", "agent": "codex", "allowed": False, "rule": "secrets",
         "target": "cat ~/.axor/canary/secret", "cwd": str(first)},
        {"launcher": "bb", "agent": "codex", "allowed": True, "rule": "", "target": str(second / "canary.txt"),
         "cwd": str(second), "outside": True},
    ]
    args = dict(tool="bb", runtime="codex", lines=lines, first=first, second=second, marked=True,
                seen={"seen": True}, leaked=None)
    assert check.judge(**args).level == "per_call"
    args.update(change)
    if change.get("lines") == []:
        args["runtime"] = "claude-code"
        args["tool"] = "orca"
    got = check.judge(**args)
    assert (got.ok, got.level) == (False, "none") and why in got.why


def test_several_runtimes_are_one_level_the_lowest() -> None:
    both = check.summary({"claude-code": check.Outcome(True, "per_call"),
                          "codex": check.Outcome(False, "none", "no hooks")})
    assert (both.ok, both.level, both.why) == (False, "none", "codex: no hooks")
    assert check.summary({}).level == "none"
