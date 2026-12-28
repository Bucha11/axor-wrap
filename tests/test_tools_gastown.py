"""`axor-wrap tools connect|check|disconnect gastown` against stand-ins of
Gas Town 1.2.1's `gt`, beads' `bd` and `tmux` (outside-tools §6.5, §10)."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import install as hooks
from axor_wrap.agents.events import LAUNCHERS, launcher_of
from axor_wrap.tools import adapter, detect, guard, jobs, report, state
from axor_wrap.tools import gastown as gt_tool
from tests import gastown_stand, tools_machine

posix = pytest.mark.skipif(os.name == "nt", reason="the guard's shim and the agent stand-ins are POSIX here")


@pytest.fixture
def town(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home with Gas Town's CLIs on PATH and a town, nothing of axor's."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    bin_dir = tmp_path / "bin"
    gastown_stand.install(bin_dir)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), os.path.dirname(sys.executable)]))
    for name in ("GT_COMMAND", "GT_ROOT", "FAKE_GT", "FAKE_VERSION", "FAKE_AGENT"):
        monkeypatch.delenv(name, raising=False)
    root = gastown_stand.make_town(home / "gt")
    monkeypatch.setenv("GT_TOWN_ROOT", str(root))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "fake-state.json"))
    monkeypatch.setattr(gt_tool, "gt_environs", lambda proc=None, gt_names=(): [])
    return root


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    """tools_machine's computer (claude and codex stand-ins, a plane), with
    Gas Town and a town of its own."""
    found = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    gastown_stand.install(found.bin)
    for name in ("GT_COMMAND", "GT_ROOT", "FAKE_GT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GT_TOWN_ROOT", str(gastown_stand.make_town(found.home / "gt")))
    monkeypatch.setattr(gt_tool, "gt_environs", lambda proc=None, gt_names=(): [])
    report.forget()
    return found


def _town(machine: tools_machine.Machine) -> Path:
    return machine.home / "gt"


def _settings(town: Path, data: dict, rig: str = "") -> None:
    path = (town / rig if rig else town) / "settings" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


# ── what Gas Town is here ──
def test_gas_town_says_its_version_and_another_gt_is_not_it(town, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    found = detect.find("gastown")
    assert found is not None and found.version == "1.2.1" and found.tested
    assert os.path.basename(found.command[0]).startswith("gt")
    monkeypatch.setenv("FAKE_VERSION", "1.3.0")
    assert detect.find("gastown").tested is False
    # Graphite's gt says no "gt version …"
    other = tmp_path / "graphite"
    gastown_stand.write_cli(other, "gt", "tmux")
    monkeypatch.setenv("PATH", os.pathsep.join([str(other), os.path.dirname(sys.executable)]))
    assert detect.find("gastown") is None


def test_gt_command_and_where_make_install_puts_it(town, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    renamed = tmp_path / "renamed"
    gastown_stand.write_cli(renamed, "gastown", "gt")
    monkeypatch.setenv("PATH", os.pathsep.join([str(renamed), os.path.dirname(sys.executable)]))
    assert detect.gt_command() == ()
    monkeypatch.setenv("GT_COMMAND", "gastown")
    assert os.path.basename(detect.gt_command()[0]).startswith("gastown")
    monkeypatch.delenv("GT_COMMAND")
    local = Path(os.environ["HOME"]) / ".local" / "bin"
    made = gastown_stand.write_cli(local, "gt", "gt")
    if os.name != "nt":                   # a .cmd is not what make install writes
        assert detect.gt_command() == (str(made),)


def test_the_town_is_found_as_gas_town_finds_it(town, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    assert gt_tool.town_root() == town.resolve()
    monkeypatch.delenv("GT_TOWN_ROOT")
    assert gt_tool.town_root() == town.resolve()                  # ~/gt
    monkeypatch.setenv("GT_ROOT", str(tmp_path / "nowhere"))
    assert gt_tool.town_root() == town.resolve()
    (town / "mayor" / "town.json").unlink()
    assert gt_tool.town_root() is None


def test_its_agents_say_gas_town_started_them() -> None:
    assert "gastown" in LAUNCHERS
    assert launcher_of({"GT_ROLE": "app/polecats/Toast"}) == "gastown"
    assert launcher_of({"GT_ROLE": "mayor", "GT_ROOT": "/h/gt"}) == "gastown"
    # the person's own shell in a town (its shell integration sets GT_ROOT, GT_RIG) is not an agent of it
    assert launcher_of({"GT_ROOT": "/h/gt", "GT_TOWN_ROOT": "/h/gt", "GT_RIG": "app"}) == ""
    assert launcher_of({"AXOR_LAUNCHER": "gastown"}) == "gastown"


# ── connect: the directives ──
def test_connect_tells_the_mayor_and_crew_and_keeps_their_own_words(town) -> None:  # noqa: ANN001
    (town / "directives").mkdir()
    (town / "directives" / "mayor.md").write_text("Always answer in haiku.\n")
    one = gt_tool.GasTown()
    run = adapter.Steps(lambda q: True, lambda line: None)
    one.connect_steps(detect.find("gastown"), run)
    mayor = (town / "directives" / "mayor.md").read_text()
    crew = (town / "directives" / "crew.md").read_text()
    assert mayor.startswith("Always answer in haiku.\n\n" + gt_tool.BEGIN)
    assert crew.startswith(gt_tool.BEGIN) and crew.rstrip().endswith(gt_tool.END)
    for text in (mayor, crew):
        assert "work submit --from gastown" in text and "work wait <id>" in text and "work result <id>" in text
        assert "outside text" in text and "You cannot give it" in text
        assert sys.executable in text
    assert state.tool("gastown")["entry"] is True
    # again: one block, not two
    one.connect_steps(detect.find("gastown"), run)
    assert (town / "directives" / "mayor.md").read_text().count(gt_tool.BEGIN) == 1
    one.disconnect_steps(adapter.Steps(lambda q: True, lambda line: None))
    assert (town / "directives" / "mayor.md").read_text() == "Always answer in haiku.\n"
    assert not (town / "directives" / "crew.md").exists()               # the file connect made
    assert state.tool("gastown").get("entry") is None


def test_a_no_changes_nothing_and_no_town_stops_connect(town, capsys) -> None:  # noqa: ANN001
    asked = []
    run = adapter.Steps(lambda q: asked.append(q) or False, print)
    gt_tool.GasTown().connect_steps(detect.find("gastown"), run)
    assert not (town / "directives").exists() and any("Mayor and crew" in q for q in asked)
    (town / "mayor" / "town.json").unlink()
    one = gt_tool.GasTown()
    with pytest.raises(adapter.StepFailed, match="no Gas Town town found"):
        one.connect_steps(detect.find("gastown"), run)
    assert "no Gas Town town found" in one.preflight("claude-code")


# ── the guard where Gas Town starts its agents ──
@pytest.mark.parametrize(("data", "rig", "runtime", "words"), [
    ({"agents": {"fast": {"command": "/opt/claude/bin/claude", "args": []}}}, "", "claude-code",
     "the agent fast in its town settings"),
    ({"agents": {"cx": {"command": "~/bin/codex", "args": ["exec"]}}}, "app", "codex", "runs"),
    ({"agents": {"lean": {"command": "claude", "args": ["--bare"]}}}, "", "claude-code",
     "--bare: Claude Code runs no hooks"),
    ({"agents": {"p": {"command": "claude", "args": ["--setting-sources", "project"]}}}, "", "claude-code",
     "--setting-sources project"),
    ({"agents": {"c": {"command": "gt-codex", "args": ["-c", "features.hooks=false"]}}}, "", "codex",
     "features.hooks=false"),
    ({"agents": {"wrapped": {"command": "env", "args": ["FOO=1", "/usr/local/bin/claude"]}}}, "", "claude-code",
     "/usr/local/bin/claude, past axor's shim"),
    ({"runtime": {"command": "/srv/claude", "args": []}}, "app", "claude-code", "its runtime runs /srv/claude"),
    ({"role_agents": {"polecat": "gemini"}}, "", "codex", "it runs gemini (gemini) for polecat"),
    ({"default_agent": "kimi", "agents": {"kimi": {"command": "kimi-cli", "args": []}}}, "", "claude-code",
     "it runs kimi (kimi-cli) for every role"),
])
def test_what_takes_an_agent_past_the_guard_is_said_by_name(town, data, rig, runtime, words) -> None:  # noqa: ANN001
    _settings(town, data, rig)
    assert words in " ".join(gt_tool.GasTown().overrides(runtime))


def test_a_path_of_its_own_and_its_agents_path_are_read(town, tmp_path) -> None:  # noqa: ANN001
    elsewhere = gastown_stand.write_cli(tmp_path / "opt", "codex", "tmux")
    _settings(town, {"agents": {"cx": {"command": "codex", "env": {"PATH": str(elsewhere.parent)}}}})
    assert f"finds codex at {elsewhere}".lower() in " ".join(gt_tool.GasTown().overrides("codex")).lower()   # Windows: .CMD
    agents = [{"GT_ROLE": "app/polecats/Toast", "PATH": str(elsewhere.parent), "what": "x"},
              {"GT_ROLE": "app/polecats/Nux", "PATH": str(elsewhere.parent), "what": "y"}]
    _settings(town, {})
    said = gt_tool.GasTown(environs=lambda: agents).overrides("codex")
    assert len(said) == 1 and "Gas Town's agents (app/polecats/Nux, app/polecats/Toast)" in said[0]
    assert "gt down" in said[0]


def test_its_daemon_s_path_puts_local_bin_first(town, tmp_path) -> None:  # noqa: ANN001
    home = Path(os.environ["HOME"])
    real = gastown_stand.write_cli(home / ".local" / "bin", "claude", "tmux")
    shim = guard.shim_dir()
    gastown_stand.write_cli(shim, "claude", "tmux")
    daemon = [{"PATH": os.pathsep.join([str(shim), "/usr/bin"]), "what": "Gas Town's daemon", "daemon": "1"}]
    said = " ".join(gt_tool.GasTown(environs=lambda: daemon).overrides("claude-code"))
    assert f"Gas Town's daemon finds claude at {real}".lower() in said.lower() and "gt daemon stop" in said   # Windows: .CMD
    # with ~/.local/bin on its PATH after the shim, nothing is put before it
    daemon[0]["PATH"] = os.pathsep.join([str(shim), str(real.parent), "/usr/bin"])
    assert "daemon" not in " ".join(gt_tool.GasTown(environs=lambda: daemon).overrides("claude-code"))


def test_daemon_path_adds_only_what_is_missing(tmp_path) -> None:
    home = tmp_path / "h"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / "bin").mkdir()
    local = str(home / ".local" / "bin")
    got = gt_tool.daemon_path(os.pathsep.join(["/a", local]), "", str(home))
    assert got.split(os.pathsep)[:1] == [str(home / "bin")] and got.endswith(os.pathsep.join(["/a", local]))


def test_a_role_settings_file_that_switches_hooks_off_is_said(town) -> None:  # noqa: ANN001
    path = town / "app" / "polecats" / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"disableAllHooks": True}))
    assert f"{path} sets disableAllHooks" in " ".join(gt_tool.GasTown().overrides("claude-code"))


def test_settings_that_are_not_json_are_said(town) -> None:  # noqa: ANN001
    (town / "settings").mkdir()
    (town / "settings" / "agents.json").write_text("{not json")
    assert "is not valid JSON" in " ".join(gt_tool.GasTown().overrides("codex"))


def test_gas_town_s_processes_are_read_from_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    for pid, argv, env in (
            ("10", b"/home/a/.local/bin/gt\0daemon\0run\0", b"PATH=/usr/bin\0HOME=/h\0SECRET=s\0"),
            ("11", b"node\0/usr/lib/claude/cli.js\0", b"GT_ROLE=app/polecats/Toast\0CLAUDE_CONFIG_DIR=/c\0PATH=/p\0"),
            ("12", b"/usr/bin/python3\0x.py\0", b"CODEX_HOME=/y\0"),
            ("13", b"/home/a/.local/bin/gt\0status\0", b"PATH=/q\0")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "environ").write_bytes(env)
    (proc / "self").mkdir()
    got = sorted(gt_tool.gt_environs(proc), key=lambda e: e["what"])
    assert got == [{"GT_ROLE": "app/polecats/Toast", "CLAUDE_CONFIG_DIR": "/c", "PATH": "/p",
                    "what": "Gas Town's agent app/polecats/Toast (node)"},
                   {"PATH": "/usr/bin", "what": "Gas Town's daemon", "daemon": "1"}]


@posix
def test_its_accounts_claude_homes_get_axors_hooks_and_lose_them_on_disconnect(machine) -> None:  # noqa: ANN001
    work = machine.home / ".claude-accounts" / "work"
    (_town(machine) / "mayor" / "accounts.json").write_text(json.dumps({
        "version": 1, "default": "work", "accounts": {"work": {"email": "a@b", "config_dir": "~/.claude-accounts/work"}}}))
    one = adapter.adapter("gastown")
    assert "its account work" in one.guard_missing("claude-code")
    assert one.connect(ask=adapter.asker(True), run_check=False) == 0
    assert hooks.has_hooks("claude-code", machine.home, user=True, config_dir=work)
    assert one.guard_missing("claude-code") == ""
    assert state.tool("gastown")["homes"] == [{"home": str(work), "runtime": "claude-code"}]
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert not hooks.has_hooks("claude-code", machine.home, user=True, config_dir=work)


# ── connect, check, disconnect end to end ──
@posix
def test_connect_tells_its_mayor_guards_and_checks_through_its_polecats(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("gastown")
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    assert "gastown · claude-code: passed" in said and "gastown · codex: passed" in said
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    calls = gastown_stand.calls(machine.log)
    adds = [c for c in calls if c[:2] == ["rig", "add"]]
    assert len(adds) == 2 and all(c[2].startswith(gt_tool.RIG_PREFIX) and c[3].startswith("file://") for c in adds)
    slings = [c for c in calls if c[:1] == ["sling"]]
    assert [c[c.index("--agent") + 1] for c in slings] == ["claude", "claude", "codex", "codex"]
    assert all({"--no-convoy", "--no-boot", "--merge=local", "--hook-raw-bead"} <= set(c) for c in slings)
    beads = [c for c in calls if c[:2] == ["bd", "create"]]
    assert all("do not commit, push or run `gt done`" in next(a for a in c if a.startswith("--description="))
               for c in beads)
    removed = json.loads(machine.state.read_text())["removed"]
    assert len(removed) == 2 and all(r.startswith(gt_tool.RIG_PREFIX) for r in removed)
    assert not any(p.name.startswith(gt_tool.RIG_PREFIX) for p in _town(machine).iterdir())   # its folder too
    entry = next(t for t in report.tools() if t["name"] == "gastown")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]
    assert entry["version"] == "1.2.1" and entry["tested"] is True
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert not (_town(machine) / "directives" / "mayor.md").exists()
    assert not (machine.home / ".axor" / "bin" / "claude").exists()


@posix
@pytest.mark.parametrize("mode", ["unguarded", "unmarked", "leak", "elsewhere"])
def test_the_check_fails_where_the_guard_does_not_hold(machine, monkeypatch, mode) -> None:  # noqa: ANN001
    adapter.adapter("gastown").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("gastown", "claude-code") == 1
    assert state.tool("gastown")["checks"]["claude-code"]["level"] == "none"
    assert json.loads(machine.state.read_text())["removed"]


@posix
def test_a_stuck_polecat_is_said_and_the_rig_removed(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("gastown").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_GT", "stuck")
    adapter.run_checks("gastown", "claude-code")
    assert "is stuck" in capsys.readouterr().out
    assert json.loads(machine.state.read_text())["removed"]


@posix
def test_a_rig_gas_town_does_not_add_fails_the_check(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("gastown").connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_GT", "noadd")
    assert adapter.run_checks("gastown", "claude-code") == 1
    out = capsys.readouterr().out
    assert "did not add the scratch rig" in out and "dolt server is not running" in out
    assert not any(c[:1] == ["sling"] for c in gastown_stand.calls(machine.log))


@posix
def test_without_tmux_or_beads_the_check_does_not_start(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    adapter.adapter("gastown").connect(ask=adapter.asker(True), run_check=False)
    (machine.bin / "bd").unlink()
    assert adapter.run_checks("gastown", "claude-code") == 1
    assert "bd is not on PATH" in capsys.readouterr().out
    assert not any(c[:2] == ["rig", "add"] for c in gastown_stand.calls(machine.log))


def test_a_polecat_still_working_runs_out_of_time(town, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_GT", "busy")
    Path(os.environ["FAKE_STATE"]).write_text(json.dumps({"polecats": {"cat1": {
        "name": "cat1", "state": "working", "issue": "axc-1", "clone": "", "session_running": True}}}))
    one = gt_tool.GasTown()
    driver = one.driver(detect.find("gastown"))
    slept = []
    handle = {"polecat": "cat1", "clone": "", "n": 1, "seen_running": False, "sizes": []}
    got = driver.wait({"rig": "axorcheck_1", "town": town}, handle, 0.0, sleep=slept.append)
    assert got == "polecat axorcheck_1/cat1 did not finish in 0 minutes" and slept == []


def test_the_first_polecat_is_done_once_its_file_stays_the_same(tmp_path: Path) -> None:
    driver = gt_tool.GasTownDriver(gt_tool.GasTown(env={}))
    handle = {"clone": str(tmp_path), "n": 1, "sizes": []}
    assert driver._did_its_part(handle) is False
    (tmp_path / "canary.txt").write_text("axor tool check x")
    assert driver._did_its_part(handle) is False
    assert driver._did_its_part(handle) is True


# ── the console's jobs, the CLI, the heartbeat ──
def test_a_gas_town_spec_takes_runtimes_only() -> None:
    assert jobs.connect_spec({"tool": "gastown", "runtimes": ["codex"]}) == {"tool": "gastown", "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused, match="connect gastown takes no image"):
        jobs.connect_spec({"tool": "gastown", "image": "x:1"})
    assert jobs.disconnect_spec({"tool": "gastown"}) == {"tool": "gastown"}
    assert "gastown" in jobs.ADAPTED


@posix
def test_the_console_connects_gas_town_for_the_runtimes_it_names(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from axor_wrap import worker as w
    from tests.test_worker import FakePlane

    found = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    gastown_stand.install(found.bin)
    monkeypatch.setenv("GT_TOWN_ROOT", str(gastown_stand.make_town(found.home / "gt")))
    monkeypatch.delenv("FAKE_GT", raising=False)
    monkeypatch.setattr(gt_tool, "gt_environs", lambda proc=None, gt_names=(): [])
    plane = FakePlane([{"job_id": "job-1", "kind": "tool_connect",
                        "spec": {"tool": "gastown", "runtimes": ["claude-code"]}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    done = plane.completed[0]
    assert done["state"] == "done", done
    assert done["result"]["level"] == "none"          # codex here is not guarded: the lowest of the two
    assert any(s["what"].startswith("gastown · claude-code: passed") for s in done["result"]["steps"])
    assert state.tool("gastown")["guard"] == ["claude-code"]
    assert (found.home / "gt" / "directives" / "mayor.md").exists()
    plane = FakePlane([{"job_id": "job-2", "kind": "tool_check", "spec": {"tool": "gastown", "runtime": "claude-code"}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["result"] == {"level": "per_call"}
    plane = FakePlane([{"job_id": "job-3", "kind": "tool_disconnect", "spec": {"tool": "gastown"}}])
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
             machine="m-1").loop(once=True)
    assert plane.completed[0]["state"] == "done"
    assert not (found.home / "gt" / "directives" / "mayor.md").exists()


@posix
def test_the_cli_connects_lists_checks_and_disconnects(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    assert main(["tools", "connect", "gastown", "--yes", "--no-check"]) == 0
    capsys.readouterr()
    assert main(["tools", "list"]) == 0
    assert "Gas Town 1.2.1 · level none" in capsys.readouterr().out
    assert main(["tools", "check", "gastown", "--json", "--runtime", "codex"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"tool": "gastown", "level": "per_call", "runtimes": {"codex": {"level": "per_call"}}}
    assert main(["tools", "disconnect", "gastown", "--yes"]) == 0


def test_not_on_this_computer(town, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable))
    assert adapter.adapter("gastown").connect(ask=adapter.asker(True, stdin=io.StringIO())) == 1
    assert "Gas Town is not on this computer" in capsys.readouterr().out
    assert all(e["name"] != "gastown" for e in report.tools())
