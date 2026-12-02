"""Terminal backends beyond WezTerm: tmux, kitty, iTerm2 and the level-B openers.

Each backend runs against a recorded runner (exact argv, no terminal
installed). tmux also gets a real contract test against a private server.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from axor_wrap.remote import terminal
from axor_wrap.remote.term_iterm import (CD_EXEC, CONTENTS_SCRIPT, PASTE_END, PASTE_START,
                                         SPAWN_SCRIPT, WRITE_SCRIPT, ITerm2)
from axor_wrap.remote.term_kitty import Kitty
from axor_wrap.remote.term_spawners import Alacritty, CustomCommand, Ghostty, TerminalApp
from axor_wrap.remote.term_tmux import Tmux
from axor_wrap.remote.terminal import Pane, TerminalError


class _Runner:
    """Records argv; answers from a list (str, or an exception to raise)."""

    def __init__(self, *answers: object) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self._answers = list(answers)

    def __call__(self, argv: Sequence[str], env: dict[str, str] | None = None) -> str:
        self.calls.append(list(argv))
        self.envs.append(env)
        ans = self._answers.pop(0) if self._answers else ""
        if isinstance(ans, BaseException):
            raise ans
        return str(ans)


class _Popen:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], env: dict[str, str] | None = None) -> None:
        self.calls.append(list(argv))


SOCK = "/tmp/tmux-501/default"
TMUX_ANCHORS = {"TMUX": f"{SOCK},4242,0", "TMUX_PANE": "%3", "TERM_PROGRAM": "tmux"}
KEYS = ["esc", "shift_tab", "enter"]
PROMPT = "fix it; rm -rf ~ $(whoami) \"q\" 'a'\nline two \\e"


# ── tmux ─────────────────────────────────────────────────────────────────────
def test_tmux_detects_its_pane_and_server_socket() -> None:
    pane = Tmux(_Runner()).detect(TMUX_ANCHORS)
    assert pane == Pane("tmux", "%3", (("TMUX_SOCKET", SOCK),))
    assert Tmux(_Runner()).detect({"TMUX_PANE": "%7"}) == Pane("tmux", "%7")
    for bad in ({}, {"TMUX_PANE": "3"}, {"TMUX_PANE": "%x"}, {"WEZTERM_PANE": "1"}):
        assert Tmux(_Runner()).detect(bad) is None


def test_tmux_text_is_one_bracketed_paste_and_keys_are_exact_bytes() -> None:
    run = _Runner()
    tmux = Tmux(run)
    pane = tmux.detect(TMUX_ANCHORS)
    assert pane is not None
    tmux.send_text(pane, PROMPT)
    tmux.send_keys(pane, KEYS)
    assert tmux.screen(pane) == ""
    assert run.calls == [
        ["tmux", "-S", SOCK, "set-buffer", "-b", "axor-3", "--", PROMPT],
        ["tmux", "-S", SOCK, "paste-buffer", "-p", "-d", "-b", "axor-3", "-t", "%3"],
        ["tmux", "-S", SOCK, "send-keys", "-t", "%3", "-H",
         "1b", "1b", "5b", "5a", "0d"],
        ["tmux", "-S", SOCK, "capture-pane", "-p", "-t", "%3"],
    ]


def test_tmux_alive() -> None:
    pane = Pane("tmux", "%3", (("TMUX_SOCKET", SOCK),))
    run = _Runner("%3\n")
    assert Tmux(run).alive(pane)
    assert run.calls == [["tmux", "-S", SOCK, "display-message", "-p", "-t", "%3", "#{pane_id}"]]
    assert not Tmux(_Runner(TerminalError("can't find pane"))).alive(pane)


def test_tmux_spawns_a_window_on_the_known_server_with_env() -> None:
    via = Pane("tmux", "%3", (("TMUX_SOCKET", SOCK),))
    run = _Runner("%9\n")
    pane = Tmux(run).spawn("/home/ada/my api", ["claude", "--resume", "x"],
                           {"CLAUDE_CONFIG_DIR": "/home/ada/.c w"}, via=via)
    assert pane == Pane("tmux", "%9", (("TMUX_SOCKET", SOCK),))
    assert run.calls == [["tmux", "-S", SOCK, "new-window", "-P", "-F", "#{pane_id}",
                          "-c", "/home/ada/my api", "-e", "CLAUDE_CONFIG_DIR=/home/ada/.c w",
                          "--", "claude", "--resume", "x"]]


def test_tmux_spawn_without_a_server_starts_a_session() -> None:
    run = _Runner(TerminalError("no server running"), "%0\n")
    pane = Tmux(run).spawn("/w", ["codex"], {})
    assert pane == Pane("tmux", "%0")
    assert run.calls == [
        ["tmux", "new-window", "-P", "-F", "#{pane_id}", "-c", "/w", "--", "codex"],
        ["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}", "-c", "/w", "--", "codex"],
    ]
    with pytest.raises(TerminalError):
        Tmux(_Runner("oops")).spawn("/w", ["codex"], {})


# ── kitty ────────────────────────────────────────────────────────────────────
LISTEN = "unix:/tmp/kitty-ada"
KITTY_ANCHORS = {"KITTY_WINDOW_ID": "4", "KITTY_LISTEN_ON": LISTEN}


def test_kitty_detects_only_a_reachable_window() -> None:
    assert Kitty(_Runner()).detect(KITTY_ANCHORS) == Pane("kitty", "4", (("KITTY_LISTEN_ON", LISTEN),))
    assert Kitty(_Runner()).detect({"KITTY_WINDOW_ID": "4"}) is None    # no listen_on
    assert Kitty(_Runner()).detect({"KITTY_LISTEN_ON": LISTEN}) is None
    assert Kitty(_Runner()).detect({"KITTY_WINDOW_ID": "x", "KITTY_LISTEN_ON": LISTEN}) is None


def test_kitty_text_keys_screen() -> None:
    run = _Runner("", "", "the screen")
    kitty = Kitty(run)
    pane = kitty.detect(KITTY_ANCHORS)
    assert pane is not None
    kitty.send_text(pane, "a\\nb; rm -rf ~")
    kitty.send_keys(pane, KEYS)
    assert kitty.screen(pane) == "the screen"
    at = ["kitten", "@", "--to", LISTEN]
    assert run.calls == [
        # backslashes doubled: send-text interprets escapes, the user's text must not be
        [*at, "send-text", "--match", "id:4", "--bracketed-paste", "enable", "--",
         "a\\\\nb; rm -rf ~"],
        [*at, "send-text", "--match", "id:4", "--", "\x1b\x1b[Z\r"],
        [*at, "get-text", "--match", "id:4"],
    ]


def test_kitty_spawns_through_a_known_window_only() -> None:
    via = Pane("kitty", "4", (("KITTY_LISTEN_ON", LISTEN),))
    run = _Runner("12\n")
    pane = Kitty(run).spawn("/w d", ["claude"], {"A": "1", "B": "x y"}, via=via)
    assert pane == Pane("kitty", "12", via.env)
    assert run.calls == [["kitten", "@", "--to", LISTEN, "launch", "--type=tab", "--cwd", "/w d",
                          "--env", "A=1", "--env", "B=x y", "--", "claude"]]
    with pytest.raises(TerminalError):
        Kitty(_Runner("12")).spawn("/w", ["claude"], {})
    with pytest.raises(TerminalError):
        Kitty(_Runner("not an id")).spawn("/w", ["claude"], {}, via=via)


# ── iTerm2 ───────────────────────────────────────────────────────────────────
UUID = "0F5D3C1A-9B2E-4C7D-8E6F-1A2B3C4D5E6F"


def _script(lines: Sequence[str]) -> list[str]:
    return [a for ln in lines for a in ("-e", ln)]


def test_iterm_detects_the_session_uuid() -> None:
    it = ITerm2(_Runner())
    assert it.detect({"ITERM_SESSION_ID": f"w0t1p0:{UUID}"}) == Pane("iterm2", UUID)
    assert it.detect({"ITERM_SESSION_ID": UUID}) == Pane("iterm2", UUID)
    for bad in ({}, {"ITERM_SESSION_ID": "w0t1p0:"}, {"ITERM_SESSION_ID": "w0t1p0:nope"}):
        assert it.detect(bad) is None


def test_iterm_user_text_travels_only_as_argv() -> None:
    run = _Runner("", "", "screen text\n")
    it = ITerm2(run)
    pane = Pane("iterm2", UUID)
    it.send_text(pane, PROMPT)
    it.send_keys(pane, KEYS)
    assert it.screen(pane) == "screen text\n"
    assert run.calls == [
        ["osascript", *_script(WRITE_SCRIPT), UUID, PASTE_START + PROMPT + PASTE_END],
        ["osascript", *_script(WRITE_SCRIPT), UUID, "\x1b\x1b[Z\r"],
        ["osascript", *_script(CONTENTS_SCRIPT), UUID],
    ]
    for call in run.calls:
        source = [call[i + 1] for i, a in enumerate(call) if a == "-e"]
        assert not any("rm -rf" in ln or "\x1b" in ln for ln in source)
    assert any("item 2 of argv" in ln for ln in WRITE_SCRIPT)


def test_iterm_spawn_quotes_everything_into_one_command() -> None:
    run = _Runner(f"{UUID}\n")
    cwd, argv = "/Users/ada/my 'api'", ["claude", "do x; rm -rf ~"]
    pane = ITerm2(run).spawn(cwd, argv, {"CLAUDE_CONFIG_DIR": "/Users/ada/.c $HOME"})
    assert pane == Pane("iterm2", UUID)
    (call,) = run.calls
    assert call[:-1] == ["osascript", *_script(SPAWN_SCRIPT)]
    import shlex
    assert shlex.split(call[-1]) == ["/bin/sh", "-c", CD_EXEC, "sh", cwd, "env",
                                     "CLAUDE_CONFIG_DIR=/Users/ada/.c $HOME", *argv]
    with pytest.raises(TerminalError):
        ITerm2(_Runner("missing value")).spawn("/w", ["claude"], {})


@pytest.mark.skipif(os.name == "nt", reason="remote sessions from the phone are not on Windows yet (/bin/sh)")
def test_iterm_cd_exec_wrapper_really_runs_in_cwd(tmp_path: Path) -> None:
    import shlex
    d = tmp_path / "a dir; echo pwned"
    d.mkdir()
    from axor_wrap.remote.term_iterm import spawn_command
    cmd = spawn_command(str(d), ["sh", "-c", 'pwd; echo "$X"'], {"X": "v; rm -rf ~"})
    out = subprocess.run(shlex.split(cmd), capture_output=True, text=True, check=True).stdout
    assert out.splitlines() == [str(d), "v; rm -rf ~"]


# ── level-B openers ──────────────────────────────────────────────────────────
def test_terminal_app_runs_one_quoted_line() -> None:
    import shlex
    run = _Runner()
    TerminalApp(run).open("/Users/ada/my api", ["claude", "x; rm -rf ~"], {"A": "1 2"})
    (call,) = run.calls
    assert call[:-1] == ["osascript", *_script(TerminalApp.SCRIPT)]
    line = call[-1]
    assert line.startswith("cd ")
    assert shlex.split(line) == ["cd", "/Users/ada/my api", "&&", "exec", "env", "A=1 2",
                                 "claude", "x; rm -rf ~"]


def test_ghostty_per_platform() -> None:
    run, popen = _Runner(), _Popen()
    Ghostty(run, popen, platform="darwin").open("/w d", ["claude"], {"A": "1"})
    assert run.calls == [["open", "-na", "Ghostty", "--args", "--working-directory=/w d", "-e",
                          "env", "A=1", "claude"]]
    Ghostty(run, popen, platform="linux").open("/w d", ["claude"], {})
    assert popen.calls == [["ghostty", "--working-directory=/w d", "-e", "claude"]]
    assert len(run.calls) == 1


def test_alacritty_uses_ipc_then_falls_back_to_a_new_instance() -> None:
    run, popen = _Runner(), _Popen()
    Alacritty(run, popen).open("/w", ["claude"], {"A": "1"})
    assert run.calls == [["alacritty", "msg", "create-window", "--working-directory", "/w",
                          "-e", "env", "A=1", "claude"]]
    assert popen.calls == []
    run = _Runner(TerminalError("no socket"))
    Alacritty(run, popen).open("/w", ["claude"], {})
    assert popen.calls == [["alacritty", "--working-directory", "/w", "-e", "claude"]]


def test_custom_command_never_reparses_values() -> None:
    popen = _Popen()
    cmd = CustomCommand("my-term --title 'axor agent' --cwd={cwd} -e {argv}", popen)
    cwd = "/home/ada/my project; echo"
    cmd.open(cwd, ["claude", "fix; rm -rf ~"], {"K": "v w"})
    assert popen.calls == [["my-term", "--title", "axor agent", f"--cwd={cwd}", "-e",
                            "env", "K=v w", "claude", "fix; rm -rf ~"]]
    assert CustomCommand("x-term --cwd {cwd}", popen).argv("/a b", ["claude"], {}) == [
        "x-term", "--cwd", "/a b", "claude"]
    with pytest.raises(TerminalError):
        CustomCommand("x -e={argv}")
    with pytest.raises(TerminalError):
        CustomCommand("")


# ── tmux contract: a real server ─────────────────────────────────────────────
def _until(pred, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_tmux_contract_against_a_real_server(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    sock = str(tmp_path / "sock")
    base = ["tmux", "-S", sock]
    env = {"TMUX": "", "TMUX_PANE": ""}   # the test itself may run inside tmux
    subprocess.run([*base, "-f", "/dev/null", "new-session", "-d", "-x", "120", "-y", "30",
                    "--", "sh"], check=True, env={**__import__("os").environ, **env})
    request.addfinalizer(lambda: subprocess.run([*base, "kill-server"], capture_output=True))
    pid = subprocess.run([*base, "display-message", "-p", "#{pid}"], capture_output=True,
                         text=True, check=True).stdout.strip()
    first = subprocess.run([*base, "display-message", "-p", "#{pane_id}"], capture_output=True,
                           text=True, check=True).stdout.strip()

    tmux = Tmux(terminal.default_runner)
    pane = tmux.detect({"TMUX": f"{sock},{pid},0", "TMUX_PANE": first})
    assert pane == Pane("tmux", first, (("TMUX_SOCKET", sock),))
    assert tmux.alive(pane)

    tmux.send_text(pane, "echo hello-axor")
    tmux.send_keys(pane, ["enter"])
    assert _until(lambda: tmux.screen(pane).count("hello-axor") >= 2), tmux.screen(pane)

    new = tmux.spawn(str(tmp_path), ["sh", "-c", 'echo "spawned-ok $AXOR_T in $(pwd)"; sleep 5'],
                     {"AXOR_T": "v w"}, via=pane)
    assert new.ref != pane.ref and tmux.alive(new)
    assert new.env == pane.env
    want = f"spawned-ok v w in {tmp_path}"
    assert _until(lambda: want in tmux.screen(new)), tmux.screen(new)
    assert not tmux.alive(Pane("tmux", "%999", pane.env))
    assert terminal.is_shell(tmux.foreground(pane))      # sh in front: no agent there


def test_tmux_keeps_a_trailing_semicolon() -> None:
    """tmux 3.x reads `hello;` as `hello` and the end of a command."""
    run = _Runner("", "", "%9\n")
    tmux = Tmux(run)
    tmux.send_text(Pane("tmux", "%3"), "hello;")
    tmux.spawn("/w;", ["claude", "do it;"], {"A": "b;"})
    assert run.calls[0] == ["tmux", "set-buffer", "-b", "axor-3", "--", "hello\\;"]
    assert run.calls[2] == ["tmux", "new-window", "-P", "-F", "#{pane_id}", "-c", "/w\\;",
                            "-e", "A=b\\;", "--", "claude", "do it\\;"]


def test_each_backend_names_the_program_in_front_of_its_pane() -> None:
    assert terminal.is_shell("-zsh") and terminal.is_shell("/bin/bash")
    assert not terminal.is_shell("claude") and not terminal.is_shell("2.0.14")
    ps = "Ss   -zsh\nSl+  claude\n"
    assert terminal.foreground_on_tty(_Runner(ps), "/dev/pts/3") == "claude"
    assert terminal.foreground_on_tty(_Runner("Ss -zsh\n"), "/dev/pts/3") == ""

    run = _Runner("node\n")
    assert Tmux(run).foreground(Pane("tmux", "%3", (("TMUX_SOCKET", SOCK),))) == "node"
    assert run.calls == [["tmux", "-S", SOCK, "display-message", "-p", "-t", "%3",
                          "#{pane_current_command}"]]

    tree = [{"tabs": [{"windows": [
        {"id": 3, "foreground_processes": [{"cmdline": ["/bin/zsh", "-l"]}]},
        {"id": 4, "foreground_processes": [{"cmdline": ["claude", "--resume"]}]}]}]}]
    run = _Runner(json.dumps(tree))
    assert Kitty(run).foreground(Pane("kitty", "4", (("KITTY_LISTEN_ON", LISTEN),))) == "claude"
    assert run.calls == [["kitten", "@", "--to", LISTEN, "ls", "--match", "id:4"]]

    run = _Runner("/dev/ttys003\n", ps)
    assert ITerm2(run).foreground(Pane("iterm2", UUID)) == "claude"
    assert run.calls[1] == ["ps", "-o", "stat=,comm=", "-t", "/dev/ttys003"]
