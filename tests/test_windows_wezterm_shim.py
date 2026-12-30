"""Windows beyond ``axor-wrap session``: agents in WezTerm typed into through
``wezterm.exe cli``, and the ``claude.exe`` / ``codex.exe`` shim on the user's
PATH. Registry writes are never real here except under a scratch key a test
makes and deletes; the user's PATH is not touched.

Most run everywhere with the Windows branch switched on; those marked
``on_windows`` need the real thing (the CI's windows-latest job)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

from axor_wrap import cli, windows
from axor_wrap.agents.events import HookEvent
from axor_wrap.remote import registry, session, shim, terminal
from axor_wrap.remote.host import Host
from axor_wrap.remote.terminal import AGENT_ANCHOR, Pane
from tests import kept

on_windows = pytest.mark.skipif(not windows.IS_WINDOWS, reason="needs native Windows")
SLOW = 180      # seconds: the first start of a program on a CI runner took 43 once, and over 60 twice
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
    assert seen["argv"] == [WEZ, "cli", "--no-auto-start", "get-text"]   # no cmd.exe, no shell
    assert (seen["encoding"], seen["errors"]) == ("utf-8", "replace")
    assert seen["creationflags"] & windows.CREATE_NO_WINDOW
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    seen.clear()
    terminal.default_runner(["wezterm", "cli", "get-text"])
    assert "encoding" not in seen and "creationflags" not in seen   # elsewhere as before



def test_wezterm_cli_never_starts_a_mux_server_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pane's socket from before WezTerm was restarted names no server:
    `wezterm cli` would start one, which holds the call's pipes open (on
    Windows the call then never returns, and the host stops answering)."""
    seen: list = []

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(terminal.subprocess, "run", run)
    for windows_host in (True, False):
        monkeypatch.setattr(windows, "IS_WINDOWS", windows_host)
        terminal.default_runner([WEZ, "cli", "list", "--format", "json"], {"WEZTERM_UNIX_SOCKET": "C:/gone"})
        terminal.default_runner(["wezterm", "cli", "--no-auto-start", "list"])
        terminal.default_runner(["tmux", "list-panes"])
    assert seen[:3] == [[WEZ, "cli", "--no-auto-start", "list", "--format", "json"],
                        ["wezterm", "cli", "--no-auto-start", "list"], ["tmux", "list-panes"]]
    assert seen[3:] == seen[:3]


def test_outside_a_pane_wezterm_is_told_its_gui_socket(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon started at logon is in no WezTerm pane: wezterm.exe then
    follows the ``sock`` link to a bare name and connects to it relative to
    its own folder, which fails. The running GUI's socket is named in full."""
    folder = tmp_path / ".local" / "share" / "wezterm"
    folder.mkdir(parents=True)
    for name in ("sock", "gui-sock-111", "gui-sock-222", "gui-sock-x", "log"):
        (folder / name).write_bytes(b"")
    os.utime(folder / "gui-sock-111", (2_000_000_000, 2_000_000_000))   # newest, but its GUI is gone
    assert windows.wezterm_socket(folder, alive=lambda pid: pid == 222) == str(folder / "gui-sock-222")
    assert windows.wezterm_socket(folder, alive=lambda pid: False) == ""
    assert windows.wezterm_socket(tmp_path / "none", alive=lambda pid: True) == ""

    seen: dict = {}

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess:
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    monkeypatch.setattr(terminal.subprocess, "run", run)
    monkeypatch.setattr(windows, "wezterm_socket", lambda: str(folder / "gui-sock-222"))
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET", raising=False)
    terminal.default_runner([WEZ, "cli", "list"])
    assert seen["env"]["WEZTERM_UNIX_SOCKET"] == str(folder / "gui-sock-222")
    terminal.default_runner([WEZ, "cli", "list"], {"WEZTERM_UNIX_SOCKET": "C:/pane/own"})
    assert seen["env"]["WEZTERM_UNIX_SOCKET"] == "C:/pane/own"      # a pane's own socket wins
    terminal.default_runner(["tmux", "list-panes"])
    assert "WEZTERM_UNIX_SOCKET" not in seen["env"]                 # only for wezterm
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    terminal.default_runner(["wezterm", "cli", "list"])
    assert "WEZTERM_UNIX_SOCKET" not in seen["env"]                 # elsewhere it finds its own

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
    monkeypatch.setattr(registry, "in_wsl", lambda: False)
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
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=SLOW,
                         env={**os.environ, "SHELL_CMD": "cmd.exe", "PY": sys.executable,
                              "PROBE": str(probe)}).stdout.split()
    tag, running = out[0], out[1]
    assert tag.lower().endswith(":node.exe") and running.lower() == "node.exe"
    assert windows.process_running(tag) == ""                         # node has exited
    assert windows.process_running("not a tag") == ""


# ── the user's PATH in the registry ──────────────────────────────────────────

@pytest.fixture
def user_env(monkeypatch: pytest.MonkeyPatch) -> dict:
    """HKCU\\Environment, faked: what was read and written, and broadcasts."""
    reg: dict = {"Path": (r"C:\tools;%USERPROFILE%\go\bin;;D:\x", 2), "broadcasts": 0}

    def read(key: str) -> tuple:
        assert key == "Environment"
        return reg.get("Path") or (None, 2)

    def write(key: str, value: str | None, kind: int) -> None:
        assert key == "Environment"
        if value is None:
            reg.pop("Path", None)
        else:
            reg["Path"] = (value, kind)

    monkeypatch.setattr(windows, "_read_user_path", read)
    monkeypatch.setattr(windows, "_write_user_path", write)
    monkeypatch.setattr(windows, "_broadcast", lambda: reg.__setitem__("broadcasts", reg["broadcasts"] + 1))
    return reg


def test_the_shim_folder_goes_first_on_the_user_path_and_leaves_it_alone(user_env: dict) -> None:
    folder = r"C:\Users\ada\.axor\bin"
    assert windows.user_path_prepend(folder)
    assert user_env["Path"] == (folder + r";C:\tools;%USERPROFILE%\go\bin;;D:\x", 2)
    assert not windows.user_path_prepend(folder.upper() + "\\")      # already first: no write
    assert user_env["broadcasts"] == 1
    user_env["Path"] = (r"C:\tools;c:\users\ada\.axor\bin;D:\x", 1)  # somewhere else: moved
    assert windows.user_path_prepend(folder)
    assert user_env["Path"] == (folder + r";C:\tools;D:\x", 1)
    assert windows.user_path_remove(folder)
    assert user_env["Path"] == (r"C:\tools;D:\x", 1)
    assert not windows.user_path_remove(folder)
    user_env.pop("Path")                                             # no user PATH at all
    assert windows.user_path_prepend(folder) and user_env["Path"] == (folder, 2)
    assert windows.user_path_remove(folder) and "Path" not in user_env


@on_windows
def test_the_user_path_is_read_and_written_in_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Against a scratch key under HKCU made for this test and deleted after
    — never the real Environment."""
    import winreg

    key = rf"Software\axor-wrap-test-{uuid.uuid4().hex}"
    monkeypatch.setattr(windows, "_broadcast", lambda: None)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, r"%USERPROFILE%\bin;C:\tools")
    try:
        assert windows.user_path_prepend(r"C:\Users\ada\.axor\bin", key=key)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            assert winreg.QueryValueEx(k, "Path") == (
                r"C:\Users\ada\.axor\bin;%USERPROFILE%\bin;C:\tools", winreg.REG_EXPAND_SZ)
        assert windows.user_path_remove(r"C:\Users\ada\.axor\bin", key=key)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            assert winreg.QueryValueEx(k, "Path") == (r"%USERPROFILE%\bin;C:\tools",
                                                      winreg.REG_EXPAND_SZ)
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


# ── the shim: claude.exe / codex.exe ─────────────────────────────────────────

def _launcher(path: Path, script: str = "from axor_wrap.cli import main\nmain()\n") -> Path:
    """A console-script launcher as pip and uv make them: an exe stub, then a
    zip whose __main__.py runs the entry point."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"MZ launcher stub\n#!python.exe\n")
        with zipfile.ZipFile(f, "a") as zf:
            zf.writestr("__main__.py", script)
    return path


def test_the_shim_is_a_copy_of_the_axor_wrap_launcher_and_goes_with_its_path(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_env: dict) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(shim, "IS_WINDOWS", True)
    monkeypatch.setattr(shim, "_launcher", lambda: _launcher(tmp_path / "Scripts" / "axor-wrap.exe"))
    bin_dir = home / ".axor" / "bin"
    done = shim.install("claude-code", home=home)
    assert done["shim"] == bin_dir / "claude.exe" and done["path"]
    assert done["shim"].read_bytes() == (tmp_path / "Scripts" / "axor-wrap.exe").read_bytes()
    assert user_env["Path"][0].startswith(str(bin_dir) + ";C:\\tools")
    assert not shim.install("claude-code", home=home)["path"]       # again: nothing more
    shim.install("codex", home=home)
    assert shim.uninstall("claude-code", home=home)["path"] is False  # codex.exe still there
    assert not (bin_dir / "claude.exe").exists()
    assert user_env["Path"][0].startswith(str(bin_dir))
    gone = shim.uninstall("codex", home=home)
    assert gone["shim"] == bin_dir / "codex.exe" and gone["path"]
    assert user_env["Path"] == (r"C:\tools;%USERPROFILE%\go\bin;;D:\x", 2)
    assert not (bin_dir / "codex.exe").exists()


def test_a_foreign_claude_exe_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                            user_env: dict) -> None:
    monkeypatch.setattr(shim, "IS_WINDOWS", True)
    monkeypatch.setattr(shim, "_launcher", lambda: _launcher(tmp_path / "axor-wrap.exe"))
    theirs = _launcher(tmp_path / ".axor" / "bin" / "claude.exe", "print('mine')\n")
    with pytest.raises(FileExistsError):
        shim.install("claude-code", home=tmp_path)
    assert shim.uninstall("claude-code", home=tmp_path)["shim"] is None
    assert theirs.exists() and user_env["broadcasts"] == 0


def test_the_launcher_is_the_axor_wrap_exe_this_ran_from(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _launcher(tmp_path / "Scripts" / "axor-wrap.exe")
    monkeypatch.setattr(sys, "argv", [str(exe)[:-4], "agents", "install"])  # as the launcher sets it
    assert shim._launcher() == exe                                    # noqa: SLF001
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "cli.py")])
    monkeypatch.setattr(sys, "executable", str(tmp_path / "nowhere" / "python.exe"))
    monkeypatch.setattr("sysconfig.get_path", lambda *a: str(tmp_path / "nowhere"))
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(FileNotFoundError):
        shim._launcher()                                              # noqa: SLF001


class _Tty:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(("env", "tty", "wrapped"), [
    ({}, True, True),                                  # a person at a terminal
    ({}, False, False),                                # claude -p … | jq
    ({"WEZTERM_PANE": "3"}, True, False),              # the host types into WezTerm itself
    ({"AXOR_SESSION": "x"}, True, False),              # already wrapped
    ({"AXOR_SHIM": "0"}, True, False),                 # off for one command
])
def test_the_shim_wraps_an_interactive_agent_and_steps_aside_otherwise(
        env: dict, tty: bool, wrapped: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir, npm = str(tmp_path / ".axor" / "bin"), str(tmp_path / "npm")
    monkeypatch.setattr(shim, "shim_dir", lambda: Path(bin_dir))
    for name in ("WEZTERM_PANE", "AXOR_SESSION", "AXOR_SHIM", "TMUX_PANE"):
        monkeypatch.delenv(name, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PATH", os.pathsep.join([bin_dir, npm]))
    monkeypatch.setattr(sys, "stdin", _Tty(tty))
    monkeypatch.setattr(sys, "stdout", _Tty(tty))
    ran: list = []
    monkeypatch.setattr(session, "main", lambda agent, args: ran.append(("session", agent, args)) or 0)
    monkeypatch.setattr(session, "_plainly", lambda argv: ran.append(("plain", argv)) or 3)
    monkeypatch.setattr(session, "real_binary", lambda name: rf"C:\npm\{name}.exe")
    monkeypatch.setattr(windows, "cli_argv", lambda argv: argv)
    monkeypatch.setattr(session, "cli_argv", lambda argv: argv)
    args = ["-p", 'say "hi" & del * | 100%', ""]
    code = shim.run("claude", args)
    if wrapped:
        assert (code, ran) == (0, [("session", "claude-code", args)])
    else:
        off = env.get("AXOR_SHIM") == "0"
        assert (code, ran) == (3, [("plain", [r"C:\npm\claude.exe",
                                              *([] if off else kept.on()), *args])])
        if off:
            assert os.environ["PATH"] == npm                         # the shim is off PATH


def test_the_launcher_named_claude_is_the_shim_on_windows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list = []
    monkeypatch.setattr(shim, "run", lambda binary, args: ran.append((binary, args)) or 7)
    monkeypatch.setattr(sys, "argv", ["C:/Users/ada/.axor/bin/codex", "exec", "a b"])
    monkeypatch.setattr(windows, "IS_WINDOWS", True)
    assert cli.main() == 7 and ran == [("codex", ["exec", "a b"])]
    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    with pytest.raises(SystemExit):                       # elsewhere: an unknown command
        cli.main()


@on_windows
def test_the_installed_shim_passes_the_arguments_through_untouched(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_env: dict) -> None:
    """The real thing: the installer's axor-wrap.exe copied as claude.exe,
    run with a prompt cmd.exe would have mangled, reaches the agent (npm's
    claude.cmd, run as its node script) byte for byte."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    try:
        shim._launcher()                                              # noqa: SLF001
    except FileNotFoundError:
        pytest.skip("axor-wrap is not installed with a launcher here")
    home = tmp_path / "home"
    done = shim.install("claude-code", home=home)
    npm = tmp_path / "npm"
    script = npm / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text("require('fs').writeFileSync(process.env.OUT, JSON.stringify("
                      "{argv: process.argv.slice(2), session: process.env.AXOR_SESSION || ''}))",
                      encoding="utf-8")
    # the line of npm's shim cli_argv reads (it is never run through cmd.exe)
    (npm / "claude.cmd").write_text(
        '"%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n',
        encoding="utf-8")
    out = tmp_path / "out.json"
    path = os.pathsep.join([str(done["shim"].parent), str(npm), os.path.dirname(node),
                            os.environ.get("SystemRoot", r"C:\Windows") + r"\System32"])
    args = ["-p", 'say "hi" & del * | 100% ^ <x> — готово', "", "a\\\\\"b"]
    env = {**os.environ, "PATH": path, "OUT": str(out), "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("WEZTERM_PANE", None)
    env.pop("AXOR_SESSION", None)
    r = subprocess.run([str(done["shim"]), *args], env=env, capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(out.read_text(encoding="utf-8"))
    # after what keeps its hooks on (a file: no quotes for a terminal to lose)
    flag, file, *rest = got["argv"]
    assert flag == "--settings"
    assert json.loads(Path(file).read_text(encoding="utf-8")) == {"disableAllHooks": False}
    assert (rest, got["session"]) == (args, "")


def test_a_new_tab_is_waited_for_longer_and_a_late_wezterm_is_said_in_words(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A busy WezTerm took over 10 s to open a tab: the session was not started,
    and the phone showed the whole command line."""
    waits: list = []

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess:
        waits.append(kw["timeout"])
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    monkeypatch.setattr(terminal.subprocess, "run", run)
    with pytest.raises(terminal.TerminalError, match=r"^WezTerm did not answer in 25 s — try again$"):
        terminal.default_runner([WEZ, "cli", "spawn", "--", "wsl.exe", "--exec", "claude"])
    with pytest.raises(terminal.TerminalError, match=r"^WezTerm did not answer in 10 s"):
        terminal.default_runner([WEZ, "cli", "list"])
    with pytest.raises(terminal.TerminalError, match="tmux"):
        terminal.default_runner(["tmux", "new-window"])
    assert waits == [terminal.SPAWN_WAIT_S, 10, 10]
