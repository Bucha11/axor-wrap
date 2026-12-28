"""`axor-wrap tools connect|check|disconnect symphony` against a stand-in
`symphony` and `codex app-server` (Symphony 0.0.3 at be10a1b; tests/symphony_stand.py)."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import factory_settings as fs
from axor_wrap.agents import install as hooks
from axor_wrap.agents.events import launcher_of
from axor_wrap.remote import shim
from axor_wrap.tools import adapter, detect, jobs, report, state
from axor_wrap.tools import symphony as sy
from tests import symphony_stand, tools_machine

posix = pytest.mark.skipif(os.name == "nt", reason="Symphony runs on macOS and Linux; POSIX stand-ins")

THEIRS = """---
tracker:
  kind: linear
  project_slug: "shop-1a2b"   # the board
workspace:
  root: ~/code/workspaces
hooks:
  after_create: |
    git clone --depth 1 git@github.com:acme/shop.git .
agent:
  max_turns: 20
codex:
  command: codex --config 'model="gpt-5.5"' app-server
  approval_policy: never
---

You are working on {{ issue.identifier }}.
"""


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    one = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude", "codex"))
    symphony_stand.install(one.bin, "codex")
    symphony_stand.install(one.bin, "symphony")
    monkeypatch.delenv("FAKE_SYMPHONY", raising=False)
    monkeypatch.setattr(sy, "version_of", lambda exe: ("0.0.3+be10a1b", ""))
    monkeypatch.setattr(sy, "symphony_processes", lambda proc=None: [])
    monkeypatch.setattr(sy, "login_codex", lambda env: _login(one))
    monkeypatch.setattr(sy, "POLL_S", 0.05)
    monkeypatch.chdir(tmp_path)
    return one


def _login(machine: tools_machine.Machine) -> tuple[str, str]:
    """A login bash: the shim when a login file has its PATH line, else the codex on PATH."""
    for name in sy.LOGIN_FILES:
        path = machine.home / name
        if path.exists() and shim.MARK_BEGIN in path.read_text():
            return str(machine.home / ".axor" / "bin" / "codex"), ""
    return str(machine.bin / "codex"), ""


def _flow(tmp_path: Path, text: str = THEIRS, name: str = "shop") -> Path:
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    path = folder / "WORKFLOW.md"
    path.write_text(text)
    path.chmod(0o640)
    return path


def _command(path: Path) -> str:
    return sy.Workflow(path).command()[0]


# ── what Symphony is here ──
@posix
def test_symphony_is_found_by_its_warning_and_another_symphony_is_not_it(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    found = detect.find("symphony")
    assert found.version == "0.0.3+be10a1b" and found.tested and found.command == (str(machine.bin / "symphony"),)
    assert ["symphony"] in machine.calls()                  # run bare: its warning, nothing started
    other = tmp_path / "other"
    other.mkdir()
    (other / "symphony").write_text("#!/bin/sh\necho 'symphony 2.1 (music player)'\n")
    (other / "symphony").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
    assert detect.find("symphony") is None


def test_symphony_is_not_looked_for_on_windows(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(detect.sys, "platform", "win32")
    monkeypatch.setattr(detect, "run", lambda *a, **k: pytest.fail("nothing is run"))
    assert detect.symphony({"PATH": ""}) is None


@pytest.mark.parametrize(("name", "version"), [
    ("symphony-v0.0.3-linux_x86_64", "0.0.3"), ("symphony-v0.1.0-rc.1-macos_arm64", "0.1.0-rc.1"),
    ("symphony-nightly-linux_arm64", "nightly"), ("symphony-be10a1b-macos_x86_64", "be10a1b")])
def test_a_release_says_its_version_in_its_name(tmp_path, name, version) -> None:  # noqa: ANN001
    exe = tmp_path / name
    exe.write_text("")
    assert sy.version_of(str(exe)) == (version, "")


@posix
def test_the_escript_says_its_project_s_version_and_commit(tmp_path) -> None:  # noqa: ANN001
    project = tmp_path / "symphony" / "elixir"
    (project / "bin").mkdir(parents=True)
    (project / "mix.exs").write_text('defmodule X do\n  def project do\n    [\n      app: :symphony_elixir,\n'
                                     '      version: "0.0.3",\n    ]\n  end\nend\n')
    (project / "bin" / "symphony").write_text("")
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(project), "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    sha = subprocess.run(["git", "-C", str(project), "rev-parse", "--short=7", "HEAD"], capture_output=True,
                         text=True, check=True).stdout.strip()
    link = tmp_path / "symphony-link"
    link.symlink_to(project / "bin" / "symphony")
    assert sy.version_of(str(link)) == (f"0.0.3+{sha}", "")
    alone = tmp_path / "bin" / "symphony"
    alone.parent.mkdir()
    alone.write_text("")
    assert sy.version_of(str(alone))[0] == "" and "did not say its version" in sy.version_of(str(alone))[1]


# ── connect ──
@posix
def test_connect_marks_the_workflow_guards_codex_and_checks_through_symphony(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    text = path.read_text()
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    command = _command(path)
    assert command == ("env AXOR_LAUNCHER=symphony codex"
                       f" --config 'mcp_servers.axor_work.command={json.dumps(sys.executable)}'"
                       " --config 'mcp_servers.axor_work.args=[\"-P\", \"-m\", \"axor_wrap.cli\", \"work\", \"mcp\","
                       " \"--from\", \"symphony\"]' --config 'model=\"gpt-5.5\"' app-server")
    # every other line as it was
    assert [x for x in text.splitlines() if "command:" not in x] == [x for x in THEIRS.splitlines()
                                                                     if "command:" not in x]
    assert "axor_wrap.cli hook" in (machine.home / ".codex" / "hooks.json").read_text()
    assert (machine.home / ".axor" / "bin" / "codex").exists()
    assert shim.MARK_BEGIN in (machine.home / ".profile").read_text()      # a login bash finds the shim
    assert not (machine.home / ".axor" / "bin" / "claude").exists()          # Symphony starts no Claude
    # checked through Symphony itself: its own workflow, the codex.command connect wrote, two issues
    starts = [c for c in machine.calls() if c[:2] == ["symphony", sy.ACK]]
    assert len(starts) == 1
    servers = [c for c in machine.calls() if c[:1] == ["codex"] and "app-server" in c]
    assert len(servers) == 2 and all(c[c.index("app-server") - 1] == "model=\"gpt-5.5\"" for c in servers)
    assert "symphony · codex: passed — level per_call" in said
    entry = next(t for t in report.tools() if t["name"] == "symphony")
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"] and entry["tested"]


@posix
def test_connecting_again_changes_nothing_and_disconnect_leaves_the_file_as_it_was(machine, tmp_path) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    once = path.read_text()
    again = adapter.adapter("symphony")
    again.given_workflows([path])
    again.connect(ask=adapter.asker(True), run_check=False)
    assert path.read_text() == once
    assert adapter.adapter("symphony").disconnect(ask=adapter.asker(True)) == 0
    assert path.read_text() == THEIRS
    assert oct(path.stat().st_mode & 0o777) == "0o640"
    assert not (machine.home / ".axor" / "bin" / "codex").exists()
    assert not (machine.home / ".profile").exists()                # the login file connect made is gone
    assert set(state.tool("symphony")) <= {"checks", "checked_ts"}


@posix
@pytest.mark.parametrize("codex", ["", "codex:\n  approval_policy: never\n"])
def test_a_workflow_without_a_command_gets_one_and_loses_it_again(machine, tmp_path, codex) -> None:  # noqa: ANN001
    text = f"---\ntracker:\n  kind: linear\n{codex}---\nDo it.\n"
    path = _flow(tmp_path, text)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    assert _command(path).startswith("env AXOR_LAUNCHER=symphony codex --config") and \
        _command(path).endswith(" app-server")
    assert sy.Workflow(path).config()["tracker"] == {"kind": "linear"}
    adapter.adapter("symphony").disconnect(ask=adapter.asker(True))
    assert path.read_text() == text


@posix
def test_a_change_of_theirs_since_is_kept_when_axors_words_go(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    flow = sy.Workflow(path)
    flow.set_command(_command(path).replace("gpt-5.5", "gpt-6"))
    flow.write()
    adapter.adapter("symphony").disconnect(ask=adapter.asker(True))
    assert _command(path) == "codex --config 'model=\"gpt-6\"' app-server"
    assert "but for your own change" in capsys.readouterr().out


@posix
def test_each_step_is_asked_and_a_no_changes_nothing(machine, tmp_path) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    asked: list[str] = []
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    assert one.connect(ask=lambda q: asked.append(q) or False, run_check=False) == 0
    assert path.read_text() == THEIRS
    assert any("AXOR_LAUNCHER=symphony" in q for q in asked) and any("axor_work" in q for q in asked)
    assert any("guard for Codex" in q for q in asked)
    assert state.tool("symphony").get("entry") is None and not state.tool("symphony").get("guard")


@posix
def test_marking_only_puts_the_launcher_in(machine, tmp_path) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=lambda q: "axor_work" not in q, run_check=False)
    assert _command(path) == "env AXOR_LAUNCHER=symphony codex --config 'model=\"gpt-5.5\"' app-server"
    assert one.connected() == ["entry", "guard"]


@posix
def test_a_file_that_is_not_symphonys_stops_connect(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    path = _flow(tmp_path, "# Our workflow\n\nHow we work.\n")
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    assert one.connect(ask=adapter.asker(True), run_check=False) == 1
    assert "not a Symphony workflow" in capsys.readouterr().out
    assert path.read_text() == "# Our workflow\n\nHow we work.\n"


@posix
def test_workflows_are_found_where_symphony_runs_and_here(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    running = _flow(tmp_path, name="running")
    here = _flow(tmp_path, name="here")
    _flow(tmp_path, "---\ntitle: notes\n---\nnot Symphony's\n", name="notes")
    monkeypatch.setattr(sy, "symphony_processes", lambda proc=None: [{"workflow": running, "env": {}}])
    monkeypatch.chdir(here.parent)
    one = adapter.adapter("symphony")
    assert one.workflows() == [running.resolve(), here.resolve()]
    one.look_in([tmp_path / "notes"])
    assert one.workflows() == [running.resolve(), here.resolve()]
    one.connect(ask=adapter.asker(True), run_check=False)
    assert sy.is_marked(_command(running)) and sy.is_marked(_command(here))


@posix
def test_no_workflow_found_is_said_and_the_guard_still_goes_in(machine, capsys) -> None:  # noqa: ANN001
    assert adapter.adapter("symphony").connect(ask=adapter.asker(True), run_check=False) == 0
    assert "no workflow of it found" in capsys.readouterr().out
    assert (machine.home / ".axor" / "bin" / "codex").exists()


def test_the_line_is_read_as_the_shell_reads_it() -> None:
    assert sy.program("codex app-server")[2:] == ("codex", [])
    assert sy.program("env A=1 -u B CODEX_HOME=~/c codex app-server")[2:] == ("codex", ["env", "A=1", "-u", "B",
                                                                                           "CODEX_HOME=~/c"])
    assert sy.program("'/opt/my codex' app-server")[2] == "/opt/my codex"
    assert sy.program("cd x && codex app-server") is None and sy.program("codex app-server | tee x") is None
    marked = sy.mark("$CODEX_BIN --config 'model=\"x\"' app-server", launcher=True, mcp=True)
    assert marked.startswith(sy.MARK + "$CODEX_BIN --config 'mcp_servers.axor_work.command=")
    assert sy.unmark(marked) == "$CODEX_BIN --config 'model=\"x\"' app-server"


# ── the guard where Symphony starts its agents ──
@posix
@pytest.mark.parametrize(("command", "words"), [
    ("/opt/codex/bin/codex app-server", "starts /opt/codex/bin/codex, past axor's shim"),
    ("$CODEX_BIN app-server", "starts the program in $CODEX_BIN"),
    ("npx @openai/codex app-server", "starts npx, not codex"),
    ("codex -c features.hooks=false app-server", "features.hooks=false: Codex runs no hooks"),
    ("env -i codex app-server", "env -i in codex.command"),
    ("cd ~/src && codex app-server", "is more than one command"),
])
def test_what_takes_an_agent_past_the_guard_is_said_by_name(machine, tmp_path, command, words) -> None:  # noqa: ANN001
    path = _flow(tmp_path, THEIRS.replace("codex --config 'model=\"gpt-5.5\"' app-server", command))
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    why = one.guard_missing("codex")
    assert words in why
    level, note = one.level(one.found())
    assert level == "none" and words in note


@posix
def test_agents_on_other_computers_are_said(machine, tmp_path) -> None:  # noqa: ANN001
    path = _flow(tmp_path, THEIRS.replace("agent:\n", "worker:\n  ssh_hosts: [build-1, build-2]\nagent:\n"))
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    assert "worker.ssh_hosts in" in one.guard_missing("codex") and "build-1, build-2" in one.guard_missing("codex")


@posix
@pytest.mark.parametrize("where", ["line", "process"])
def test_a_codex_home_of_symphony_gets_axors_hooks_and_loses_them(machine, monkeypatch, tmp_path, where) -> None:  # noqa: ANN001
    home = machine.home / "codex-work"
    command = "CODEX_HOME=~/codex-work codex app-server" if where == "line" else "codex app-server"
    path = _flow(tmp_path, THEIRS.replace("codex --config 'model=\"gpt-5.5\"' app-server", f"env {command}"))
    if where == "process":
        monkeypatch.setattr(sy, "symphony_processes", lambda proc=None: [{"workflow": path, "env": {
            "CODEX_HOME": str(home)}}])
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    assert f"is {home}, where axor's hooks are not" in one.guard_missing("codex")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert hooks.has_hooks("codex", machine.home, user=True, config_dir=home)
    assert adapter.adapter("symphony").guard_missing("codex") == ""
    adapter.adapter("symphony").disconnect(ask=adapter.asker(True))
    assert not hooks.has_hooks("codex", machine.home, user=True, config_dir=home)


@posix
def test_a_login_bash_that_finds_another_codex_is_said_and_fixed_in_its_own_file(machine, tmp_path) -> None:  # noqa: ANN001
    (machine.home / ".bash_login").write_text("export EDITOR=vi\n")
    one = adapter.adapter("symphony")
    assert f"a login bash (Symphony starts codex with bash -lc) finds codex at {machine.bin / 'codex'}" in \
        one.guard_missing("codex")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert shim.MARK_BEGIN in (machine.home / ".bash_login").read_text()
    assert not (machine.home / ".profile").exists()
    assert "login bash" not in adapter.adapter("symphony").guard_missing("codex")
    adapter.adapter("symphony").disconnect(ask=adapter.asker(True))
    assert (machine.home / ".bash_login").read_text() == "export EDITOR=vi\n"


@posix
@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_a_login_bash_is_asked_where_codex_is(tmp_path) -> None:  # noqa: ANN001
    home, folder = tmp_path / "home", tmp_path / "agents"
    home.mkdir()
    symphony_stand.install(folder, "codex")
    (home / ".bash_profile").write_text(f'export PATH="{folder}:$PATH"\n')
    sy.forget_login()
    where, why = sy.login_codex({"HOME": str(home), "PATH": "/usr/bin:/bin"})
    assert why == "" and where == str(folder / "codex")
    sy.forget_login()


@posix
def test_symphony_processes_are_read_from_proc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    flows = tmp_path / "flows"
    flows.mkdir()
    for pid, argv, env in (
            ("10", f"/usr/lib/erlang/bin/beam.smp\0-extra\0/opt/symphony/bin/symphony\0{sy.ACK}\0--logs-root\0"
                   "x.md\0./WORKFLOW.custom.md\0", b"CODEX_HOME=/cx\0LINEAR_API_KEY=lin_x\0"),
            ("11", f"/home/a/symphony-v0.0.3-linux_x86_64\0{sy.ACK}\0", b"HOME=/h\0"),
            ("12", "/usr/bin/python3\0x.py\0WORKFLOW.md\0", b"CODEX_HOME=/y\0")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(argv.encode())
        (proc / pid / "environ").write_bytes(env)
        (proc / pid / "cwd").symlink_to(flows)
    got = sorted(sy.symphony_processes(proc), key=lambda p: str(p["workflow"]))
    assert got == [{"workflow": flows / "WORKFLOW.custom.md", "env": {"CODEX_HOME": "/cx"}},
                   {"workflow": flows / "WORKFLOW.md", "env": {}}]


# ── the check ──
@posix
def test_a_check_without_the_mark_fails_before_symphony_starts(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=lambda q: "AXOR_LAUNCHER" not in q, run_check=False)
    assert adapter.run_checks("symphony", "codex") == 1
    assert "has AXOR_LAUNCHER=symphony in its codex.command" in capsys.readouterr().out
    assert not any(c[:2] == ["symphony", sy.ACK] for c in machine.calls())
    assert state.tool("symphony")["checks"]["codex"]["ok"] is False


@posix
def test_claude_code_is_not_checked_through_symphony(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    assert adapter.run_checks("symphony", "claude-code") == 1
    assert "Symphony starts Codex only" in capsys.readouterr().out


@posix
@pytest.mark.parametrize("mode", ["unguarded", "unmarked", "leak", "elsewhere"])
def test_the_check_fails_where_the_guard_does_not_hold(machine, monkeypatch, tmp_path, mode) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("symphony", "codex") == 1
    assert state.tool("symphony")["checks"]["codex"]["level"] == "none"


@posix
def test_symphony_that_stops_at_start_is_said(machine, monkeypatch, tmp_path, capsys) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    one = adapter.adapter("symphony")
    one.given_workflows([path])
    one.connect(ask=adapter.asker(True), run_check=False)
    monkeypatch.setenv("FAKE_SYMPHONY", "fails")
    assert adapter.run_checks("symphony", "codex") == 1
    out = capsys.readouterr().out
    assert "Symphony stopped (exit 1) before AXC-1 was done" in out and "invalid_workflow_config" in out


@posix
def test_an_issue_still_running_runs_out_of_time(machine, tmp_path) -> None:  # noqa: ANN001
    class Running:
        def poll(self) -> None:
            return None

    tracker = sy.Tracker(tmp_path)
    try:
        driver = sy.SymphonyDriver(adapter.adapter("symphony"), detect.Found("symphony", ("symphony",), "", False))
        slept: list[float] = []
        got = driver.wait({"tracker": tracker, "proc": Running(), "folder": tmp_path}, {"issue": "AXC-1"}, 0.0,
                          sleep=slept.append)
        assert got == "issue AXC-1 did not finish in 0 minutes" and slept == []
    finally:
        tracker.close()


def test_the_checks_tracker_answers_as_linear_and_lets_a_finished_issue_rest(tmp_path) -> None:  # noqa: ANN001
    tracker = sy.Tracker(tmp_path)
    try:
        tracker.add(1, "the task")
        poll = {"query": "query SymphonyLinearPoll($x: Int) { … }", "variables": {"stateNames": ["Todo"]}}
        node = tracker.answer(poll)["data"]["issues"]["nodes"][0]
        assert node["identifier"] == "AXC-1" and node["description"] == "the task" and node["state"]["name"] == "Todo"
        assert tracker.answer(poll)["data"]["issues"]["pageInfo"] == {"hasNextPage": False, "endCursor": None}
        (tmp_path / "done-AXC-1").write_text("")
        assert tracker.answer(poll)["data"]["issues"]["nodes"] == []
        byid = tracker.answer({"query": "query SymphonyLinearIssuesById { … }",
                               "variables": {"ids": ["axor-check-1"]}})
        assert byid["data"]["issues"]["nodes"][0]["state"]["name"] == "Human Review"
        assert "errors" in tracker.answer({"query": "mutation { issueUpdate }"})
        assert tracker.url.startswith("http://127.0.0.1:")
    finally:
        tracker.close()


@posix
def test_the_checks_workflow_is_its_own(machine, tmp_path) -> None:  # noqa: ANN001
    tracker = sy.Tracker(tmp_path)
    try:
        text = sy.SymphonyDriver(adapter.adapter("symphony"), detect.Found("symphony", ("s",), "", False)).workflow(
            tmp_path / "repo", tmp_path / "ctl", tracker, "env AXOR_LAUNCHER=symphony codex app-server")
        flow = json.loads(text.split("\n")[1])
        assert flow["tracker"]["endpoint"] == tracker.url and flow["tracker"]["api_key"] == "axor-check"
        assert flow["codex"]["command"] == "env AXOR_LAUNCHER=symphony codex app-server"
        assert flow["agent"] == {"max_concurrent_agents": 1, "max_turns": 1}
        assert flow["observability"] == {"dashboard_enabled": False}
        assert text.endswith("---\n{{ issue.description }}\n")
    finally:
        tracker.close()


# ── level, launcher, settings ──
@posix
def test_without_codex_its_level_is_none_and_says_why(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    machine = tools_machine.make(tmp_path, monkeypatch, runtimes=("claude",))
    symphony_stand.install(machine.bin, "symphony")
    monkeypatch.setattr(sy, "version_of", lambda exe: ("0.0.3+be10a1b", ""))
    one = adapter.adapter("symphony")
    assert one.level(one.found()) == ("none", "codex is not on this computer: Symphony starts Codex only")
    assert one.connect(ask=adapter.asker(True), run_check=False, runtimes=["claude-code"]) == 1


def test_symphony_is_a_launcher_and_a_tool_the_settings_may_name() -> None:
    assert launcher_of({"AXOR_LAUNCHER": "symphony"}) == "symphony"
    assert fs._outside({"from": ["symphony"]})["from"] == ["symphony"]


# ── the console's jobs, the CLI ──
@posix
def test_the_console_connects_symphony_in_the_repositories_it_serves(machine, tmp_path) -> None:  # noqa: ANN001
    path = _flow(tmp_path)
    done = jobs.run_connect({"spec": {"tool": "symphony", "runtimes": ["codex"]}}, folders=[path.parent],
                            say=lambda line: None)
    assert sy.is_marked(_command(path)) and done["level"] == "per_call", done
    assert any(s["what"].startswith("symphony · codex: passed") for s in done["steps"])
    with pytest.raises(jobs.Refused, match="Symphony starts Codex only"):
        jobs.run_connect({"spec": {"tool": "symphony", "runtimes": ["claude-code"]}}, say=lambda line: None)
    jobs.run_disconnect({"spec": {"tool": "symphony"}}, say=lambda line: None)
    assert path.read_text() == THEIRS
    assert jobs.connect_spec({"tool": "symphony", "runtimes": ["codex"]}) == {"tool": "symphony",
                                                                               "runtimes": ["codex"]}
    with pytest.raises(jobs.Refused, match="connect symphony takes no image"):
        jobs.connect_spec({"tool": "symphony", "image": "x:1"})


@posix
def test_the_cli_connects_lists_checks_and_disconnects(machine, tmp_path, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    path = _flow(tmp_path)
    assert main(["tools", "connect", "symphony", "--yes", "--no-check", "--workflow", str(path)]) == 0
    capsys.readouterr()
    assert main(["tools", "list"]) == 0
    assert "Symphony 0.0.3+be10a1b · level none" in capsys.readouterr().out
    assert main(["tools", "check", "symphony", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"tool": "symphony", "level": "per_call",
                                                   "runtimes": {"codex": {"level": "per_call"}}}
    assert main(["tools", "disconnect", "symphony", "--yes"]) == 0
    assert path.read_text() == THEIRS
    assert main(["tools", "connect", "t3code", "--yes", "--workflow", str(path)]) == 2


@posix
def test_not_on_this_computer(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    tools_machine.make(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    assert adapter.adapter("symphony").connect(ask=adapter.asker(True, stdin=io.StringIO())) == 1
    assert "Symphony is not on this computer" in capsys.readouterr().out
