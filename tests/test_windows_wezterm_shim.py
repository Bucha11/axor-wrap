"""Windows beyond ``axor-wrap session``: agents in WezTerm typed into through
``wezterm.exe cli``.

Most run everywhere with the Windows branch switched on; those marked
``on_windows`` need the real thing (the CI's windows-latest job)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap import windows
from axor_wrap.agents.events import HookEvent
from axor_wrap.remote import registry, terminal
from axor_wrap.remote.host import Host
from axor_wrap.remote.terminal import AGENT_ANCHOR, Pane

on_windows = pytest.mark.skipif(not windows.IS_WINDOWS, reason="needs native Windows")
WEZ = r"C:\Program Files\WezTerm\wezterm.exe"


# ── WezTerm on Windows ───────────────────────────────────────────────────────

class _Runner:
    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, argv: list[str], env: dict | None = None) -> str:
        self.calls.append(list(argv))
        return self.answers.get(argv[2], "") if len(argv) > 2 else ""


def test_wezterm_is_found_on_path_else_where_its_installer_puts_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows.shutil, "which", lambda name: r"D:\scoop\shims\wezterm.exe")
    assert windows.wezterm_binary() == r"D:\scoop\shims\wezterm.exe"
    monkeypatch.setattr(windows.shutil, "which", lambda name: None)
    exe = tmp_path / "WezTerm" / "wezterm.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert windows.wezterm_binary() == str(exe)
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "nowhere"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert windows.wezterm_binary() == "wezterm"


def test_wezterm_cli_output_is_read_as_utf8_with_no_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess:
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(terminal.subprocess, "run", run)
    assert terminal.default_runner([WEZ, "cli", "get-text"]) == "ok"
    assert seen["argv"] == [WEZ, "cli", "get-text"]                 # no cmd.exe, no shell
    assert (seen["encoding"], seen["errors"]) == ("utf-8", "replace")
    assert seen["creationflags"] & windows.CREATE_NO_WINDOW
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    seen.clear()
    terminal.default_runner(["wezterm", "cli", "get-text"])
    assert "encoding" not in seen and "creationflags" not in seen   # elsewhere as before


def test_a_windows_pane_is_the_agent_while_the_hooks_process_runs(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """No tty there to ask ps about: the process the hook named is asked
    whether it still runs — never `ps`."""
    run = _Runner()
    wez = terminal.WezTerm(run, binary=WEZ)
    pane = wez.detect({"WEZTERM_PANE": "3", "WEZTERM_UNIX_SOCKET": r"C:\Users\ada\gui-sock-1",
                       AGENT_ANCHOR: "4242:133:claude.exe"})
    assert pane is not None and pane.agent == "4242:133:claude.exe"
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    running = {"4242:133:claude.exe": "claude.exe"}
    monkeypatch.setattr(windows, "process_running", lambda tag: running.get(tag, ""))
    assert Host._agent_runs(wez, pane)                                # noqa: SLF001
    running.clear()                                                   # the agent exited
    assert not Host._agent_runs(wez, pane)                            # noqa: SLF001
    assert not Host._agent_runs(wez, Pane("wezterm", "3"))            # noqa: SLF001  nothing named
    assert run.calls == []
    wez.send_text(pane, 'fix "it" & 100% — готово')
    assert run.calls == [[WEZ, "cli", "send-text", "--pane-id", "3", "--",
                          'fix "it" & 100% — готово']]


def test_a_windows_wezterm_session_opens_without_env1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(windows, "cli_argv", lambda argv: [r"C:\npm\node.exe", "cli.js", *argv[1:]])
    run = _Runner({"spawn": "9\n"})
    wez = terminal.WezTerm(run, binary=WEZ)
    assert wez.spawn(r"C:\work\api", ["claude", "add a test"], {}).ref == "9"
    assert run.calls[-1] == [WEZ, "cli", "spawn", "--cwd", r"C:\work\api", "--",
                             r"C:\npm\node.exe", "cli.js", "add a test"]
    wez.spawn(r"C:\work\api", ["claude"], {"CLAUDE_CONFIG_DIR": r"C:\Users\ada\.claude-work"})
    prog = run.calls[-1][run.calls[-1].index("--") + 1:]
    assert "env" not in prog and prog[0] == sys.executable
    assert prog[prog.index("--", 3) - 1:] == [r"CLAUDE_CONFIG_DIR=C:\Users\ada\.claude-work", "--",
                                             r"C:\npm\node.exe", "cli.js"]


def test_the_env_helper_starts_the_program_with_the_environment(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    argv = windows.with_env([sys.executable, "-c",
                             "import os,sys;open(sys.argv[1],'w').write(os.environ['AXOR_T'])",
                             str(out)], {"AXOR_T": "a=b c"})
    assert subprocess.run(argv, timeout=30).returncode == 0
    assert out.read_text() == "a=b c"


def test_a_windows_hook_in_wezterm_names_its_agent(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "agent_process", lambda: "4242:133:claude.exe")
    event = HookEvent(agent="claude-code", kind="session_start", session_id="s1", cwd=r"C:\w")
    env = {"WEZTERM_PANE": "3", "WEZTERM_UNIX_SOCKET": r"C:\Users\ada\gui-sock-1"}

    monkeypatch.setattr(registry, "IS_WINDOWS", False)                # elsewhere: as before
    rec = json.loads(registry.record(event, env).read_text(encoding="utf-8"))
    assert AGENT_ANCHOR not in rec["terminal"]
    monkeypatch.setattr(registry, "IS_WINDOWS", True)
    rec = json.loads(registry.record(event, {"WT_SESSION": "x"}).read_text(encoding="utf-8"))
    assert AGENT_ANCHOR not in rec["terminal"]                        # not in WezTerm: no need
    rec = json.loads(registry.record(event, env).read_text(encoding="utf-8"))
    assert rec["terminal"][AGENT_ANCHOR] == "4242:133:claude.exe"


@on_windows
def test_the_agent_process_is_the_nearest_that_is_not_python_or_a_shell(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    probe = tmp_path / "probe.py"
    probe.write_text("from axor_wrap.windows import agent_process, process_running\n"
                     "tag = agent_process(); print(tag); print(process_running(tag))\n",
                     encoding="utf-8")
    # node (the agent) -> cmd.exe (a shell) -> python (the hook)
    js = ("const r=require('child_process').spawnSync(process.env.SHELL_CMD,"
          "['/d','/c',process.env.PY,process.env.PROBE],{encoding:'utf8'});"
          "process.stdout.write(r.stdout)")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "SHELL_CMD": "cmd.exe", "PY": sys.executable,
                              "PROBE": str(probe)}).stdout.split()
    tag, running = out[0], out[1]
    assert tag.lower().endswith(":node.exe") and running.lower() == "node.exe"
    assert windows.process_running(tag) == ""                         # node has exited
    assert windows.process_running("not a tag") == ""
