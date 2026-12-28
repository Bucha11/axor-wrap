"""The console adds and removes the person's tools with a click: the machine
jobs `tool_connect` and `tool_disconnect` (axor_wrap.tools.jobs), run by the
worker with the steps of `tools connect|disconnect --yes`, against the
stand-in CLIs of Orca, bb, Gnomish and Legion."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from axor_wrap import worker as w
from axor_wrap.tools import engine, gnomish, jobs, levels, report, state
from tests import engine_stand as stand
from tests import tools_machine
from tests.test_worker import FakePlane

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    return tools_machine.make(tmp_path, monkeypatch)


def _run(tmp_path: Path, *queued: dict, root: Path | None = None) -> FakePlane:
    plane = FakePlane([{"job_id": f"job-{n}", **job} for n, job in enumerate(queued)])
    w.Worker(plane, root or tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    return plane


def _shaped(done: dict) -> dict:
    """A done job's result as the contract has it."""
    assert done["state"] == "done", done
    result = done["result"]
    assert set(result) <= {"level", "steps", "ask", "why"} and result["level"] in levels.LEVELS
    assert 0 < len(result["steps"]) <= 20
    for step in result["steps"]:
        assert set(step) == {"what", "done"} and isinstance(step["done"], bool)
        assert isinstance(step["what"], str) and 0 < len(step["what"]) <= 200 and "\n" not in step["what"]
    assert len(result.get("why", "")) <= 200
    return result


def _failed(done: dict) -> str:
    assert done["state"] == "failed", done
    assert done["result"] == {"why": done["error"][:200]}
    return done["error"]


def test_the_heartbeat_lists_both_kinds(tmp_path: Path) -> None:
    plane = FakePlane()
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", machine="m-1", tools=list).heartbeat()
    body = next(b for m, p, b in plane.calls if p.endswith("/heartbeat"))
    assert {"tool_check", "tool_connect", "tool_disconnect"} <= set(body["jobs"])


# ── Orca: the person approves its plugin in the console, never axor ──
def test_orca_waits_for_the_person_s_approval_and_installs_only_the_fingerprint_shown_now(
        machine, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_ORCA", "approval")
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "orca"}})
    result = _shaped(plane.completed[0])
    assert result["ask"] == {"kind": "orca_approve", "fingerprint": "fp-1234", "plugin": "local.axor"}
    assert result["level"] == "none" and "fp-1234" in result["why"]
    assert {"what": "Orca: the plugin local.axor waits for your approval (fingerprint fp-1234)",
            "done": False} in result["steps"]
    # it stopped there: no --approve, no guard, no check
    assert not any("--approve" in c for c in machine.calls())
    assert not (machine.home / ".axor" / "bin").exists()
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in machine.calls())
    # its steps went as progress while it ran
    assert any("waits for your approval" in n for p in plane.progress for n in p.get("notes", []))

    # an old or wrong fingerprint is refused: Orca is asked again, never with --approve
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "orca", "approve": "fp-0000"}})
    why = _failed(plane.completed[0])
    assert "fp-1234" in why and "fp-0000" in why
    assert not any("--approve" in c for c in machine.calls())
    assert state.tool("orca").get("entry") is not True

    # the fingerprint Orca shows now: installed with it, then the guard and the check
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "orca", "approve": "fp-1234"}})
    result = _shaped(plane.completed[0])
    installs = [c for c in machine.calls() if c[:2] == ["plugin", "install"]]
    assert installs[-1][-3:] == ["--approve", "fp-1234", "--json"]
    assert [c for c in installs if "--approve" in c] == [installs[-1]]
    assert "ask" not in result and result["level"] == "per_call" and "why" not in result
    assert [s for s in result["steps"] if "orca · claude-code: passed" in s["what"]][0]["done"] is True
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    assert report.tools()[0]["connected"] == ["entry", "guard"]

    # disconnect: what connect did, undone
    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "orca"}})
    result = _shaped(plane.completed[0])
    assert ["plugin", "uninstall", "local.axor", "--json"] in machine.calls()
    assert {"what": "Orca: the plugin local.axor is uninstalled", "done": True} in result["steps"]
    assert set(state.tool("orca")) <= {"checks", "checked_ts"}         # what it measured stays
    assert not (machine.home / ".axor" / "bin" / "claude").exists()


# ── bb: only the runtimes the console named ──
def test_bb_is_connected_for_one_runtime_and_says_the_other_holds_the_level(
        tmp_path, monkeypatch) -> None:  # noqa: ANN001
    machine = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "bb", "runtimes": ["claude-code"]}})
    result = _shaped(plane.completed[0])
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    assert not (machine.home / ".axor" / "bin" / "codex").exists()
    assert state.tool("bb")["guard"] == ["claude-code"] and state.tool("bb")["acp"] is True
    spawned = [c for c in machine.calls() if c[:2] == ["thread", "spawn"]]
    assert spawned and {c[c.index("--provider") + 1] for c in spawned} == {"claude-code"}
    assert set(state.tool("bb")["checks"]) == {"claude-code"}
    # the level is the heartbeat's: codex is here and unguarded, so none, and why
    assert result["level"] == "none" and "codex" in result["why"]
    assert any(s["what"].startswith("bb · claude-code: passed") and s["done"] for s in result["steps"])


def test_a_runtime_not_here_is_refused_before_anything_changes(machine, tmp_path) -> None:  # noqa: ANN001
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "bb", "runtimes": ["codex"]}})
    assert "Codex is not on this computer" in _failed(plane.completed[0])
    assert machine.calls() == [] or all(c == ["--version"] for c in machine.calls())


@pytest.mark.parametrize(("spec", "why"), [
    ({"tool": "bb", "image": "x:1"}, "connect bb takes no image"),
    ({"tool": "orca", "command": "rm -rf ~"}, "connect orca takes no command"),
    ({"tool": "orca", "runtimes": ["qwen-code"]}, "runtimes is a list of"),
    ({"tool": "orca", "runtimes": "claude-code"}, "runtimes is a list of"),
    ({"tool": "orca", "approve": "fp 1; rm -rf ~"}, "approve is the fingerprint"),
    ({"tool": "gnomish", "image": "--privileged"}, "image is a container image"),
    ({"tool": "gnomish", "write": "yes"}, "write is true or false"),
    ({"tool": "legion"}, "read_words"),
    ({"tool": "legion", "read_words": "true"}, "read_words"),
    ({"tool": "vim"}, "not 'vim'"),
])
def test_a_spec_outside_the_contract_is_refused(machine, tmp_path, spec: dict, why: str) -> None:  # noqa: ANN001
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": spec})
    assert why.lower() in _failed(plane.completed[0]).lower()
    assert not any(c[:2] == ["plugin", "install"] for c in machine.calls())
    assert state.load() == {}


def test_disconnect_takes_the_tool_alone(machine, tmp_path) -> None:  # noqa: ANN001
    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "orca", "approve": "x"}})
    assert "only the tool" in _failed(plane.completed[0])
    with pytest.raises(jobs.Refused):
        jobs.disconnect_spec(["orca"])


# ── Gnomish: the project file, and the copy disconnect puts back ──
@pytest.fixture
def clone(machine, tmp_path, monkeypatch):  # noqa: ANN001, ANN201
    stand.install(machine.bin, "gnomish")
    monkeypatch.setenv("GNOMISH_STAND", str(stand.plan(tmp_path / "gnomish.json", runs=[])))
    monkeypatch.setenv("GNOMISH_HOME", str(tmp_path / "gh"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    project = stand.gnomish_home(tmp_path / "gh", repo)
    built: list[tuple[str, str]] = []
    monkeypatch.setattr(gnomish, "build", lambda base, name, **_: built.append((base, name)) or name)
    return repo, project, built


def test_gnomish_without_write_builds_the_image_and_changes_no_file(clone, tmp_path) -> None:  # noqa: ANN001
    repo, project, built = clone
    before = project.read_text()
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "gnomish", "image": "axor-gnomish:1.0"}},
                 root=repo)
    result = _shaped(plane.completed[0])
    assert built == [("gnomish-box:1", "axor-gnomish:1.0")] and project.read_text() == before
    assert result["steps"][0] == {"what": f"built axor-gnomish:1.0 from gnomish-box:1: axor-wrap and its hooks in "
                                          f"{gnomish.MANAGED}", "done": True}
    assert result["steps"][-1]["done"] is False and "is not changed" in result["steps"][-1]["what"]
    assert not list(project.parent.glob("project.yaml.axor-*")) and "project" not in state.tool("gnomish")


def test_gnomish_with_write_changes_its_file_and_disconnect_puts_it_back(clone, tmp_path) -> None:  # noqa: ANN001
    repo, project, _ = clone
    before = project.read_text()
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "gnomish", "image": "axor-gnomish:1.0",
                                                             "write": True}}, root=repo)
    result = _shaped(plane.completed[0])
    assert "image: axor-gnomish:1.0" in project.read_text()
    [kept] = project.parent.glob("project.yaml.axor-*")
    assert kept.read_text() == before
    assert any(s["what"].startswith(f"{project}: its boxes run axor-gnomish:1.0") for s in result["steps"])
    assert next(t for t in report.tools() if t["name"] == "gnomish")["connected"] == ["engine"]

    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "gnomish"}}, root=repo)
    result = _shaped(plane.completed[0])
    assert project.read_text() == before and not kept.exists()
    assert {"what": f"{project}: as it was before connect", "done": True} in result["steps"]
    assert next(t for t in report.tools() if t["name"] == "gnomish")["connected"] == []
    # nothing more to put back
    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "gnomish"}}, root=repo)
    assert "nothing to put back" in _failed(plane.completed[0])


def test_disconnect_refuses_to_put_back_a_file_changed_since_connect(clone, tmp_path) -> None:  # noqa: ANN001
    repo, project, _ = clone
    _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "gnomish", "write": True}}, root=repo)
    [kept] = project.parent.glob("project.yaml.axor-*")
    changed = project.read_text() + "# the person's own line\n"
    project.write_text(changed)
    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "gnomish"}}, root=repo)
    why = _failed(plane.completed[0])
    assert "changed since connect" in why and str(kept) in why
    assert project.read_text() == changed and kept.exists()


def test_gnomish_without_a_clone_it_knows_is_refused(clone, tmp_path) -> None:  # noqa: ANN001
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "gnomish"}}, root=tmp_path / "home")
    assert "clone Gnomish knows" in _failed(plane.completed[0])


# ── Legion: only on the person's word ──
def test_legion_is_connected_only_with_its_words_read(machine, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    stand.install(machine.bin, "legion")
    monkeypatch.setenv("LEGION_STAND", str(stand.plan(tmp_path / "legion.json")))
    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "legion", "read_words": False}})
    assert "read_words" in _failed(plane.completed[0])
    assert state.tool("legion") == {} and engine.checked("legion") is None

    plane = _run(tmp_path, {"kind": "tool_connect", "spec": {"tool": "legion", "read_words": True}})
    result = _shaped(plane.completed[0])
    assert state.tool("legion")["engine"] is True and engine.checked("legion")["ok"]
    assert [s["done"] for s in result["steps"]] == [True, True]
    assert result["steps"][1]["what"].startswith("Legion's check: passed")

    plane = _run(tmp_path, {"kind": "tool_disconnect", "spec": {"tool": "legion"}})
    _shaped(plane.completed[0])
    assert state.tool("legion")["engine"] is False


def test_the_cli_and_the_job_share_one_step_runner(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.tools import adapter
    from axor_wrap.tools.steps import Steps

    asked: list[str] = []
    run = Steps(lambda q: asked.append(q) or False, print)
    assert adapter.adapter("orca").connect(run=run) == 0
    assert [s["done"] for s in run.result()] == [False, False, False]
    assert len(asked) == 3 and not any(c[:2] == ["plugin", "install"] for c in machine.calls())
    out = capsys.readouterr().out
    assert all(s["what"] in out for s in run.result())
    assert json.dumps(run.result())


def test_symphony_is_connected_for_codex_only() -> None:
    from axor_wrap.tools import jobs
    assert jobs.connect_spec({"tool": "symphony", "runtimes": ["codex"]})["runtimes"] == ["codex"]
    with pytest.raises(jobs.Refused, match="Symphony starts Codex only"):
        jobs.connect_spec({"tool": "symphony", "runtimes": ["claude-code", "codex"]})
