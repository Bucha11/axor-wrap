"""The guard's level of each tool (outside-tools §7, §10): measured, never
assumed; reported in the heartbeat; checked again from the console (the
`tool_check` job) and by the daemon when the version changed, once a day."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from axor_wrap import worker as w
from axor_wrap.tools import adapter, check, detect, levels, report, state, worktrees
from tests import tools_machine
from tests.test_worker import FakePlane

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")
HERE = ["claude-code"]


def _check(ok: bool, version: str, level: str = "per_call", why: str = "") -> dict:
    return {"ok": ok, "level": level if ok else "none", "version": version, "why": why, "ts": 1.0}


@pytest.mark.parametrize(("checks", "guard", "runtimes", "level", "note"), [
    ({}, {}, HERE, "none", "claude-code: not checked yet"),
    ({"claude-code": _check(True, "1.4.214")}, {}, HERE, "per_call", ""),
    ({"claude-code": _check(False, "1.4.214", why="no refusal")}, {}, HERE, "none", "claude-code: no refusal"),
    ({"claude-code": _check(True, "1.4.200")}, {}, HERE, "none", "checked at 1.4.200, not at 1.4.214"),
    ({"claude-code": _check(True, "1.4.214")}, {"claude-code": "the shim is not in ~/.axor/bin"}, HERE,
     "none", "the shim is not in"),
    # the lowest of the runtimes here: codex unchecked holds it at none
    ({"claude-code": _check(True, "1.4.214")}, {}, ["claude-code", "codex"], "none", "codex: not checked yet"),
    ({"claude-code": _check(True, "1.4.214"), "codex": _check(True, "1.4.214")}, {},
     ["claude-code", "codex"], "per_call", ""),
    ({}, {}, [], "none", "neither claude nor codex"),
])
def test_a_level_is_what_the_checks_measured_at_this_version(checks, guard, runtimes, level, note) -> None:  # noqa: ANN001
    got, said = levels.computed(version="1.4.214", guard=guard, checks=checks, runtimes=runtimes)
    assert got == level and note in said


def test_levels_are_ordered_as_the_plane_orders_them() -> None:
    assert levels.LEVELS == ("per_call", "per_call_in_box", "contained", "result", "none")
    assert levels.lowest(["per_call", "contained", "result"]) == "result"
    assert levels.at_least("per_call", "contained") and not levels.at_least("result", "contained")
    assert levels.rank("bogus") == 0 and levels.lowest([]) == "none"


def test_versions_are_read_as_the_plane_takes_them() -> None:
    assert detect.version_in("1.4.214\n") == "1.4.214"
    assert detect.version_in("bb version 0.52.0 (12ebafd)") == "0.52.0"
    assert detect.version_in("gnomish 0.2.0-rc.1") == "0.2.0-rc.1"
    assert detect.version_in("no version here") == ""


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    return tools_machine.make(tmp_path, monkeypatch)


@POSIX
def test_the_heartbeat_says_each_tool_and_its_level(machine, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    tools_machine.tools_fakes.write_cli(machine.bin, "gnomish", "orca")      # answers --version
    monkeypatch.setenv("FAKE_VERSION", "0.2.0")
    report.forget()
    plane = FakePlane()
    worker = w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
                      machine="m-1")
    worker.heartbeat()
    body = next(b for m, p, b in plane.calls if p.endswith("/heartbeat"))
    assert "tool_check" in body["jobs"]
    tools = {t["name"]: t for t in body["tools"]}
    assert set(tools) == {"orca", "bb", "gnomish"}
    assert tools["gnomish"] == {"name": "gnomish", "version": "0.2.0", "tested": True, "level": "none",
                                "checked_ts": None, "connected": [], "note": "not checked yet"}
    assert tools["orca"]["tested"] is False and tools["orca"]["level"] == "none"   # 0.2.0 is no Orca of ours
    for t in body["tools"]:
        assert set(t) <= {"name", "version", "tested", "level", "checked_ts", "connected", "note"}
        assert t["level"] in levels.LEVELS and len(t.get("note", "")) <= 300


@POSIX
def test_the_console_s_check_again_is_a_tool_check_job(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    adapter.adapter("orca").connect(ask=adapter.asker(True), run_check=False)
    job = {"job_id": "job-9", "kind": "tool_check", "spec": {"tool": "orca", "runtime": "claude-code"}}
    plane = FakePlane([job])
    worker = w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
                      machine="m-1")
    worker.loop(once=True)
    assert plane.completed == [{"state": "done", "error": "", "result": {"level": "per_call"}}]
    # a failing one is done too, with the level it measured and why
    os.environ["FAKE_AGENT"] = "unguarded"
    try:
        plane = FakePlane([dict(job, job_id="job-10")])
        w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
                 machine="m-1").loop(once=True)
    finally:
        del os.environ["FAKE_AGENT"]
    (done,) = plane.completed
    assert done["state"] == "done" and done["result"]["level"] == "none"
    assert "reached axor" in done["result"]["why"]
    # a tool this axor-wrap cannot check: failed, in words
    plane = FakePlane([dict(job, job_id="job-11", spec={"tool": "nope"})])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["state"] == "failed" and "cannot check 'nope'" in plane.completed[0]["error"]


@POSIX
def test_the_daemon_checks_again_when_the_version_changed_once_a_day(machine, monkeypatch) -> None:  # noqa: ANN001
    adapter.adapter("orca").connect(ask=adapter.asker(True))
    assert report.due() == []                                    # checked at this version
    monkeypatch.setenv("FAKE_VERSION", "1.4.300")
    report.forget()
    assert report.due() == [("orca", "1.4.300")]
    ran: list[str] = []
    assert report.recheck(run=lambda tool: ran.append(tool) or {}, say=lambda line: None) == ["orca"]
    report.forget()
    assert report.due() == []                                    # not again the same day
    assert report.due(now=state.tool("orca")["auto_ts"] + report.RECHECK_S + 1) == [("orca", "1.4.300")]
    # the real one: checked at the new version, its level measured there
    state.change("orca", lambda e: e.pop("auto_ts"))
    report.forget()
    assert report.recheck(say=lambda line: None) == ["orca"]
    assert state.tool("orca")["checks"]["claude-code"]["version"] == "1.4.300"
    assert report.tools()[0]["level"] == "per_call"


@POSIX
def test_a_tool_never_connected_is_not_checked_by_the_daemon(machine, monkeypatch) -> None:  # noqa: ANN001
    state.record_check("bb", "claude-code", ok=True, level="per_call", version="0.51.0", why="", ts=1.0)
    report.forget()
    assert report.due() == []


def test_a_worktree_registers_and_opens_its_repository_s_journal(tmp_path: Path) -> None:
    from axor_wrap.agents import journal

    main = tmp_path / "shop"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "i"], check=True)
    tree = tmp_path / "orca-wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "x", str(tree)], check=True)
    got = worktrees.register(tree, "orca")
    assert got["key"] == journal.repo_key(str(main)) and got["tool"] == "orca"
    header = json.loads(Path(got["journal"]).read_text().splitlines()[0])
    assert header["repo"] == os.path.realpath(main / ".git") and header["v"] == journal.VERSION
    worktrees.register(tree, "orca")                              # once, however often told
    assert [w["path"] for w in worktrees.of_tool("orca")] == [os.path.realpath(tree)]
    with pytest.raises(ValueError, match="not in a git repository"):
        worktrees.register(tmp_path, "bb")
    from axor_wrap.cli import main as cli

    assert cli(["tools", "register-worktree", str(tree), "--tool", "bb"]) == 0
    assert worktrees.of_tool("bb")[0]["path"] == os.path.realpath(tree)
    assert cli(["tools", "register-worktree", str(tmp_path / "nowhere"), "--tool", "bb"]) == 2


def test_the_state_is_the_person_s_alone(tmp_path: Path) -> None:
    state.record_check("orca", "codex", ok=False, level="none", version="1", why="x" * 900, ts=2.0)
    assert len(state.tool("orca")["checks"]["codex"]["why"]) == 300
    if os.name != "nt":
        assert oct(state.path().stat().st_mode & 0o777) == "0o600"


def test_a_check_that_cannot_start_is_kept_as_failed(tmp_path: Path) -> None:
    got = check.failed("bb", "codex", "this computer is not connected", version="0.52.0")
    assert (got.ok, got.level) == (False, "none")
    assert state.tool("bb")["checks"]["codex"] == {"ok": False, "level": "none", "version": "0.52.0",
                                                   "why": "this computer is not connected",
                                                   "ts": state.tool("bb")["checks"]["codex"]["ts"]}
