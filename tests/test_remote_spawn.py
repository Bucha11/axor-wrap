"""Where a session started from the phone opens (axor_wrap.remote.spawn)."""
from __future__ import annotations

import sys

import pytest

from axor_wrap.remote import spawn, terminal
from axor_wrap.remote.terminal import Pane


class _Native:
    def __init__(self, name: str, here: bool = True) -> None:
        self.name, self.here = name, here
        self.spawned: list[tuple] = []

    def available(self) -> bool:
        return self.here

    def spawn(self, cwd: str, argv: list[str], env: dict, via: Pane | None = None) -> Pane:
        self.spawned.append((cwd, argv, env, via))
        return Pane(self.name, "1")


class _Opener:
    def __init__(self, here: bool = True) -> None:
        self.here = here
        self.opened: list[tuple] = []

    def available(self) -> bool:
        return self.here

    def open(self, cwd: str, argv: list[str], env: dict) -> None:
        self.opened.append((cwd, argv, env))


def _spawner(natives: list, openers: dict | None = None, conf: dict | None = None
             ) -> spawn.Spawner:
    return spawn.Spawner(natives, conf or {}, openers if openers is not None else {})


def test_the_phones_choice_then_the_config_wins() -> None:
    wez, ghost = _Native("wezterm"), _Opener()
    s = _spawner([wez], {"ghostty": ghost}, conf={"terminal": "ghostty"})
    assert s.choose(None, []) == "ghostty"
    assert s.choose("wezterm", []) == "wezterm"
    with pytest.raises(terminal.TerminalError, match="not available"):
        s.choose("kitty", [])


def test_a_new_session_opens_where_the_last_one_runs() -> None:
    wez, tmux = _Native("wezterm"), _Native("tmux")
    s = _spawner([wez, tmux], {"terminal_app": _Opener()})
    recent = [(Pane("tmux", "%3", (("TMUX_SOCKET", "/s"),)), {"TMUX_PANE": "%3"}),
              (Pane("wezterm", "7"), {"WEZTERM_PANE": "7"})]
    assert s.choose(None, recent) == "tmux"
    # a wrapped session in Terminal.app: open the next one in Terminal.app too
    recent = [(Pane("pty", "/x.sock"), {"TERM_PROGRAM": "Apple_Terminal", "AXOR_SESSION": "/x"})]
    assert s.choose(None, recent) == "terminal_app"


class _Tmux(_Native):
    """tmux whose server has (or has not) a terminal attached."""

    def __init__(self, attached: bool) -> None:
        super().__init__("tmux")
        self.attached = attached

    def seen(self, pane: Pane | None = None) -> bool:
        return self.attached


def test_a_tmux_nobody_is_attached_to_is_the_last_choice() -> None:
    # the last session runs in a tmux no terminal shows: a resume or a new
    # session there would run where nobody at the computer sees it
    recent = [(Pane("tmux", "%1", (("TMUX_SOCKET", "/s"),)), {"TMUX_PANE": "%1"}),
              (Pane("wezterm", "3"), {"WEZTERM_PANE": "3"})]
    assert _spawner([_Native("wezterm"), _Tmux(False)]).choose(None, recent) == "wezterm"
    assert _spawner([_Tmux(False), _Native("wezterm")]).choose(None, []) == "wezterm"
    assert _spawner([_Tmux(False)], {"alacritty": _Opener()}).choose(None, []) == "alacritty"
    # attached, it is where the last one runs; with nothing else, it still opens there
    assert _spawner([_Native("wezterm"), _Tmux(True)]).choose(None, recent) == "tmux"
    assert _spawner([_Tmux(False)]).choose(None, recent) == "tmux"
    # asked for by name, it is taken as asked
    assert _spawner([_Native("wezterm"), _Tmux(False)]).choose("tmux", recent) == "tmux"


def test_tmux_is_seen_when_a_client_is_attached() -> None:
    from axor_wrap.remote.term_tmux import Tmux

    calls: list[list[str]] = []

    def run(argv: list[str], _stdin: object) -> str:
        calls.append(argv)
        return answer

    answer = ""
    assert Tmux(run).seen(Pane("tmux", "%1", (("TMUX_SOCKET", "/s"),))) is False
    assert calls[-1] == ["tmux", "-S", "/s", "list-clients", "-F", "#{client_name}"]
    answer = "/dev/pts/3\n"
    assert Tmux(run).seen() is True

    def down(argv: list[str], _stdin: object) -> str:
        raise terminal.TerminalError("no server running")

    assert Tmux(down).seen() is False


def test_with_nothing_to_go_by_a_native_backend_then_an_opener() -> None:
    assert _spawner([_Native("kitty"), _Native("wezterm")]).choose(None, []) == "wezterm"
    s = _spawner([_Native("kitty")], {"ghostty": _Opener(False), "alacritty": _Opener()})
    assert s.choose(None, []) == "alacritty"        # kitty cannot open a tab on its own
    with pytest.raises(terminal.TerminalError, match="host.json"):
        _spawner([], {"ghostty": _Opener(False)}).choose(None, [])


def test_an_opener_runs_the_agent_inside_the_wrapper() -> None:
    ghost = _Opener()
    s = _spawner([], {"ghostty": ghost})
    s.spawn("ghostty", "claude-code", "/home/ada/api", ["claude", "add a test"],
            {"CLAUDE_CONFIG_DIR": "/c"}, [])
    ((cwd, argv, env),) = ghost.opened
    assert (cwd, env) == ("/home/ada/api", {"CLAUDE_CONFIG_DIR": "/c"})
    assert argv == [sys.executable, "-P", "-m", "axor_wrap.cli", "session", "claude-code", "--",
                    "add a test"]


def test_a_native_backend_runs_the_agent_as_is_next_to_a_known_pane() -> None:
    tmux = _Native("tmux")
    pane = Pane("tmux", "%3", (("TMUX_SOCKET", "/s"),))
    _spawner([tmux]).spawn("tmux", "codex", "/w", ["codex"], {}, [Pane("wezterm", "1"), pane])
    assert tmux.spawned == [("/w", ["codex"], {}, pane)]
    with pytest.raises(terminal.TerminalError, match="kitty"):
        _spawner([_Native("kitty")]).spawn("kitty", "codex", "/w", ["codex"], {}, [])


def test_the_phone_is_offered_what_can_open_now() -> None:
    natives = [terminal.Pty(), _Native("kitty"), _Native("wezterm"), _Native("tmux", False)]
    names = spawn.available(natives, {}, panes=[])
    assert "pty" not in names and "kitty" not in names and "wezterm" in names
    assert "kitty" in spawn.available(natives, {}, panes=[Pane("kitty", "2")])


class _ClosedWezTerm(_Native):
    """WezTerm installed, none running: `wezterm cli spawn` cannot connect."""

    def __init__(self, error: str) -> None:
        super().__init__("wezterm")
        self.error = error
        self.started: list[tuple] = []

    def spawn(self, cwd: str, argv: list[str], env: dict, via: Pane | None = None) -> Pane:
        raise terminal.TerminalError(self.error)

    def start(self, cwd: str, argv: list[str], env: dict) -> None:
        self.started.append((cwd, argv, env))


def test_with_wezterm_closed_a_session_starts_wezterm_with_the_agent_in_the_wrapper() -> None:
    wez = _ClosedWezTerm(f"{terminal.WEZTERM_DOWN} — open it, then try again")
    s = _spawner([wez])
    assert s.spawn("wezterm", "claude-code", "/w", ["claude", "--resume", "abc"], {"K": "v"}, []) is None
    assert wez.started == [("/w", spawn.wrapped("claude-code", ["claude", "--resume", "abc"]), {"K": "v"})]


def test_another_wezterm_failure_is_said_as_it_is() -> None:
    wez = _ClosedWezTerm("wezterm cli spawn: no such cwd")
    with pytest.raises(terminal.TerminalError, match="no such cwd"):
        _spawner([wez]).spawn("wezterm", "claude-code", "/w", ["claude"], {}, [])
    assert wez.started == []


def test_wezterm_not_running_is_said_in_words_not_its_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Out:
        returncode, stdout = 1, ""
        stderr = ('23:06:13.959 ERROR wezterm > failed to connect to Socket("C:\\\\Users\\\\a\\\\sock"): '
                  "connecting to C:\\Users\\a\\sock; terminating")

    monkeypatch.setattr(terminal.subprocess, "run", lambda *a, **k: _Out())
    with pytest.raises(terminal.TerminalError) as got:
        terminal.default_runner(["wezterm", "cli", "spawn", "--", "claude"])
    assert str(got.value) == f"{terminal.WEZTERM_DOWN} — open it, then try again"
    assert terminal.wezterm_down(got.value)


def test_wezterm_start_opens_its_first_window_on_the_program() -> None:
    seen: dict = {}

    def popen(argv: list[str], **kw: object) -> None:
        seen["argv"], seen["env"] = argv, kw["env"]

    terminal.WezTerm(binary="wezterm").start("/w", ["py", "-m", "axor_wrap.cli"], {"K": "v"}, popen=popen)
    assert seen["argv"] == ["wezterm", "start", "--cwd", "/w", "--", "py", "-m", "axor_wrap.cli"]
    assert seen["env"]["K"] == "v"
