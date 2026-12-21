"""Resume a session from the phone (`resume`).

A session that ended, or one that runs in a terminal Axor cannot type into,
is continued in a new pane: the agent's own resume — ``claude --resume <id>``,
``codex resume <id>``, ``qwen --resume <id>`` — in its folder, with its
account. All three keep the session id and append to the same transcript
(checked against each CLI: Claude Code 2.1, Codex 0.170, Qwen Code 0.29), so
the phone's row comes back to life with its chat. Never while the agent still
runs in its pane: two agents would write one history.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from axor_wrap.agents.events import parse_event
from axor_wrap.remote import accounts, profiles, providers, registry, terminal
from axor_wrap.remote.devices import Device, HostKey
from axor_wrap.remote.host import Host
from tests import kept
from tests.test_providers import (  # noqa: F401 - fixtures
    ACCOUNT_ID,
    KEY,
    MACHINE,
    _account,
    host_key,
)

DEEPSEEK = "https://api.deepseek.com/anthropic"


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))


@pytest.fixture(autouse=True)
def _posix(monkeypatch: pytest.MonkeyPatch) -> None:
    """WezTerm through ps and env(1), anchors as a hook reports them on macOS
    and Linux — whatever runs the test (on WSL a hook names the agent's process too)."""
    from axor_wrap import windows

    monkeypatch.setattr(windows, "IS_WINDOWS", False)
    monkeypatch.setattr(registry, "IS_WINDOWS", False)
    monkeypatch.setattr(registry, "in_wsl", lambda: False)


ENV = {"HOME": "/home/ada", "WEZTERM_PANE": "7", "WEZTERM_UNIX_SOCKET": "/run/wez/sock",
       "TERM_PROGRAM": "WezTerm", "CLAUDE_CONFIG_DIR": "/home/ada/.claude-work"}
# a terminal Axor cannot type into: the session is read-only on the phone
VSCODE = {"HOME": "/home/ada", "TERM_PROGRAM": "vscode"}


def _hook(kind: str, env: dict, agent: str = "claude-code", session: str = "s1",
          now: float | None = None) -> None:
    registry.record(parse_event(agent, {"hook_event_name": kind, "session_id": session,
                                        "cwd": "/home/ada/api", "transcript_path": ""}),
                    env, now=now)


class _Runner:
    """The wezterm CLI: panes 7 and 12 open, the agent in front of each."""

    def __init__(self, front: str = "Sl+  claude\n") -> None:
        self.calls: list[list[str]] = []
        self.answers = {"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7"}, '
                                '{"pane_id": 12, "tty_name": "/dev/pts/12"}]',
                        "stat=,comm=": "Ss   -zsh\n" + front, "spawn": "12\n"}

    def __call__(self, argv: list[str], env: dict | None = None) -> str:
        self.calls.append(list(argv))
        return self.answers.get(argv[2], "") if len(argv) > 2 else ""

    def spawned(self) -> list[list[str]]:
        return [a for a in self.calls if a[2] == "spawn"]


class _Wez(terminal.WezTerm):
    def available(self) -> bool:
        return True


class _Plane:
    def __init__(self, accounts_: list[dict] | None = None, policy: dict | None = None) -> None:
        self.commands: list[dict] = []
        self.accounts, self.policy = accounts_ or [], policy

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/heartbeat"):
            return {"provider_rev": "r1"}
        if path.endswith("/provider-accounts"):
            return {"accounts": self.accounts}
        if path == "/v1/coding/policy":
            return self.policy or {}
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": out[-1]["seq"] if out else 0}
        return {}


class _Spawner:
    """An opener's window: no pane to name."""
    conf: dict = {}

    def __init__(self) -> None:
        self.spawned: list[tuple] = []

    def choose(self, asked: object, recent: object) -> str:
        return "ghostty"

    def spawn(self, name: str, agent: str, cwd: str, argv: list, env: dict,
              panes: list) -> None:
        self.spawned.append((agent, cwd, argv, env))


def _host(plane: _Plane, run: _Runner | None = None, spawner: _Spawner | None = None,
          **more: object) -> Host:
    return Host(plane, machine=MACHINE, backends=[_Wez(run or _Runner())], plaintext=True,
                load_profiles=more.pop("load_profiles", lambda: None),
                load_accounts=lambda: [], isdir=lambda p: p == "/home/ada/api",
                spawner=spawner, **more)


def _resume(host: Host, plane: _Plane, session: str = "claude-code:s1",
            seq: int = 1) -> dict:
    plane.commands = [{"seq": seq, "type": "resume", "session": session}]
    host.snapshot()
    (result,) = host.poll_inbox()
    return result


# ── an ended session ─────────────────────────────────────────────────────────
def test_an_ended_session_resumes_in_a_new_pane_in_its_folder_with_its_account() -> None:
    _hook("UserPromptSubmit", ENV)
    _hook("SessionEnd", ENV)
    run, plane = _Runner(), _Plane()
    host = _host(plane, run)
    assert _resume(host, plane)["ok"]
    (argv,) = run.spawned()
    assert argv == ["wezterm", "cli", "spawn", "--cwd", "/home/ada/api", "--", "env",
                    # a recorded folder is a path of the machine's own: \ on Windows
                    f"CLAUDE_CONFIG_DIR={os.path.normpath('/home/ada/.claude-work')}",
                    *kept.claude("--resume", "s1")]
    # the same row, live again: found in its new pane before the agent's first hook
    (s,) = host.snapshot()
    assert (s["id"], s["status"], s["controllable"]) == ("claude-code:s1", "done", True)
    assert registry.load("claude-code:s1")["terminal"] == {"WEZTERM_PANE": "12"}
    # and now its agent runs there: not resumed twice
    again = _resume(host, plane, seq=2)
    assert not again["ok"] and "still runs in its wezterm pane" in again["error"]
    assert len(run.spawned()) == 1


def test_a_session_ended_long_ago_stays_listed_for_a_day_without_its_chat(
        tmp_path: Path) -> None:
    """The phone lists it under "Ended — last 24 h" and resumes it from there;
    its chat no longer changes, so no tick sends it (a phone asks for it)."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_bytes(b'{"type": "user", "uuid": "u1", "message": '
                           b'{"role": "user", "content": "hi"}}\n')
    ended = time.time() - 700
    for kind, at in (("UserPromptSubmit", ended - 1), ("SessionEnd", ended)):
        registry.record(parse_event("claude-code", {
            "hook_event_name": kind, "session_id": "s1", "cwd": "/home/ada/api",
            "transcript_path": str(transcript)}), ENV, now=at)
    assert [r["status"] for r in registry.load_all()] == ["ended"]
    assert registry.load("claude-code:s1", now=ended + 24 * 3600 + 1) is None
    assert registry.load("claude-code:nope") is None
    assert registry.load("nonsense") is None
    plane, spawner = _Plane(), _Spawner()
    host = _host(plane, spawner=spawner)
    frames = host.tick()
    (listed,) = next(f for f in frames if f["type"] == "sessions")["sessions"]
    assert (listed["id"], listed["status"]) == ("claude-code:s1", "ended")
    assert not [f for f in frames if f["type"] == "chat"]
    history = host._history("claude-code:s1")  # noqa: SLF001 - what a phone that opens it gets
    assert [e["text"] for e in history[0]["events"]] == ["hi"]
    assert _resume(host, plane)["ok"]
    assert [argv for _, _, argv, _ in spawner.spawned] == [kept.claude("--resume", "s1")]
    gone = _resume(host, plane, session="claude-code:other", seq=2)
    assert not gone["ok"] and "no longer has that session" in gone["error"]


# ── a session that still runs ────────────────────────────────────────────────
def test_a_session_whose_agent_still_runs_in_its_pane_is_not_resumed() -> None:
    _hook("Stop", ENV)
    run, plane = _Runner(), _Plane()
    host = _host(plane, run)
    result = _resume(host, plane)
    assert not result["ok"] and "still runs in its wezterm pane" in result["error"]
    assert run.spawned() == []


def test_a_pane_left_with_only_its_shell_is_resumed() -> None:
    _hook("Stop", ENV)
    run, plane = _Runner(front=""), _Plane()         # the agent died without a SessionEnd
    host = _host(plane, run)
    assert _resume(host, plane)["ok"]
    assert run.spawned()[0][-5:] == kept.claude("--resume", "s1")


# ── a read-only session (a terminal Axor cannot type into) ───────────────────
def test_a_read_only_session_resumes_once_its_turn_is_over() -> None:
    _hook("UserPromptSubmit", VSCODE)
    run, plane = _Runner(), _Plane()
    host = _host(plane, run)
    (s,) = host.snapshot()
    assert s["controllable"] is False
    working = _resume(host, plane)
    assert not working["ok"] and "close it there first" in working["error"]
    _hook("Stop", VSCODE)
    assert _resume(host, plane, seq=2)["ok"]
    (argv,) = run.spawned()
    # its own account's folder: nothing to name
    assert argv == ["wezterm", "cli", "spawn", "--cwd", "/home/ada/api", "--",
                    *kept.claude("--resume", "s1")]


def test_one_tap_opens_one_pane_while_it_starts() -> None:
    _hook("Stop", VSCODE)
    plane, spawner = _Plane(), _Spawner()
    host = _host(plane, spawner=spawner)
    assert _resume(host, plane)["ok"]
    twice = _resume(host, plane, seq=2)
    assert not twice["ok"] and "being resumed already" in twice["error"]
    assert len(spawner.spawned) == 1


def test_a_session_of_a_profile_not_recognized_here_is_not_resumed(tmp_path: Path) -> None:
    _hook("Stop", VSCODE)
    plane, spawner = _Plane(), _Spawner()
    only_work = [{"name": "work", "match": {"claude_config_dir": "/home/ada/.claude-work"}}]
    host = _host(plane, spawner=spawner, load_profiles=lambda: only_work)
    result = _resume(host, plane)
    assert not result["ok"] and "profile is not recognized" in result["error"]
    assert spawner.spawned == []


# ── each agent's own resume ──────────────────────────────────────────────────
@pytest.mark.parametrize(("agent", "argv"), [
    ("codex", ["codex", "resume", "s1"]),
    ("qwen-code", ["qwen", "--resume", "s1"]),
])
def test_each_agent_resumes_by_its_own_command(agent: str, argv: list[str]) -> None:
    _hook("UserPromptSubmit", VSCODE, agent=agent)
    _hook("SessionEnd", VSCODE, agent=agent)
    plane, spawner = _Plane(), _Spawner()
    host = _host(plane, spawner=spawner)
    assert _resume(host, plane, session=f"{agent}:s1")["ok"]
    assert [(a, cwd, got) for a, cwd, got, _ in spawner.spawned] == [(agent, "/home/ada/api", argv)]
    # an opener names no pane: the row waits for the agent's own hooks, not ended
    assert registry.load(f"{agent}:s1")["status"] == "done"


def test_a_session_id_that_reads_as_a_flag_is_not_resumed() -> None:
    _hook("SessionEnd", VSCODE, session="--dangerously-skip-permissions")
    plane, spawner = _Plane(), _Spawner()
    host = _host(plane, spawner=spawner)
    result = _resume(host, plane, session="claude-code:--dangerously-skip-permissions")
    assert not result["ok"] and "cannot be resumed" in result["error"]
    assert spawner.spawned == []


# ── a provider account: its key sealed as New session has it, its policy ─────
def test_a_provider_sessions_resume_carries_its_key_sealed_and_obeys_the_policy(
        host_key: HostKey, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)
    _hook("UserPromptSubmit", {**VSCODE, "ANTHROPIC_BASE_URL": DEEPSEEK})
    _hook("SessionEnd", VSCODE)
    plane, spawner = _Plane([_account(host_key)]), _Spawner()
    host = _host(plane, spawner=spawner, host_key=host_key)
    host.heartbeat()
    (s,) = host.snapshot()
    assert s["account"] == ACCOUNT_ID
    assert _resume(host, plane)["ok"]
    ((_, _, argv, env),) = spawner.spawned
    assert argv == kept.claude("--resume", "s1")
    assert env["ANTHROPIC_BASE_URL"] == DEEPSEEK and env[providers.ENV_NAME] == ACCOUNT_ID
    assert KEY not in json.dumps(spawner.spawned)
    # the team turned China's providers off: not resumed on it
    registry.end("claude-code", "s1")
    plane.policy = {"providers": {"off": [], "regions_off": ["cn"]}}
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001
    host._resuming.clear()  # noqa: SLF001
    refused = _resume(host, plane, seq=2)
    assert not refused["ok"] and "China (CN) provider" in refused["error"]
    assert len(spawner.spawned) == 1
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001


# ── who may ──────────────────────────────────────────────────────────────────
def test_resuming_takes_the_right_to_start_sessions() -> None:
    def device(rights: str, allow_spawn: bool) -> Device:
        return Device("d-0000000000000000", "phone", "pub", rights, allow_spawn)

    assert device("control", True).may("resume")
    assert not device("control", False).may("resume")
    assert not device("view", True).may("resume")


def test_a_hand_started_sessions_own_folder_goes_with_it() -> None:
    work = profiles.inputs({"HOME": "/home/ada", "CLAUDE_CONFIG_DIR": "/home/ada/.claude-x"})
    own = profiles.inputs({"HOME": "/home/ada"})
    assert accounts.folder_env("claude-code", work) == {
        "CLAUDE_CONFIG_DIR": os.path.normpath("/home/ada/.claude-x")}
    assert accounts.folder_env("claude-code", own) == {}
    assert accounts.folder_env("codex", work) == {}


def test_a_pane_just_opened_is_found_again_by_its_anchors() -> None:
    from axor_wrap.remote.term_iterm import ITerm2
    from axor_wrap.remote.term_kitty import Kitty
    from axor_wrap.remote.term_tmux import Tmux
    from axor_wrap.remote.terminal import Pane, anchors_of

    for backend, pane in (
            (terminal.WezTerm(_Runner()), Pane("wezterm", "12", (("WEZTERM_UNIX_SOCKET", "/s"),))),
            (Tmux(_Runner()), Pane("tmux", "%4", (("TMUX_SOCKET", "/tmp/tmux-1/default"),))),
            (Kitty(_Runner()), Pane("kitty", "3", (("KITTY_LISTEN_ON", "unix:/k"),))),
            (ITerm2(_Runner()), Pane("iterm2", "0F6B3E4A-1C2D-4E5F-8A9B-0C1D2E3F4A5B"))):
        assert backend.detect(anchors_of(pane)) == pane
    assert anchors_of(Pane("pty", "/run/s.sock")) == {}


# ── its pane did not answer, yet its agent still runs there ──────────────────
def _quiet_pane_agent_alive(monkeypatch: pytest.MonkeyPatch) -> _Runner:
    """WSL driving the Windows WezTerm: the hook named the agent's process,
    which still runs; ``wezterm cli list`` did not answer this once."""
    from axor_wrap import windows
    from axor_wrap.remote import host as host_mod

    monkeypatch.setattr(registry, "in_wsl", lambda: True)
    monkeypatch.setattr(registry, "agent_process", lambda: "5689:27593:claude")
    monkeypatch.setattr(windows, "process_running", lambda tag: "claude" if tag.startswith("5689:") else "")
    monkeypatch.setattr(host_mod, "_agent_gone", lambda anchors: False)
    run = _Runner()
    run.answers["list"] = ""            # no pane listed: it did not answer
    return run


def test_a_done_session_whose_pane_did_not_answer_but_whose_agent_runs_is_not_resumed(
        monkeypatch: pytest.MonkeyPatch) -> None:
    run = _quiet_pane_agent_alive(monkeypatch)
    _hook("Stop", ENV)
    plane = _Plane()
    host = _host(plane, run)
    (s,) = host.snapshot()
    # said as running there, so the phone offers no Resume
    assert s["controllable"] is False and s["runs_there"] is True
    result = _resume(host, plane)
    assert not result["ok"] and "still runs in a terminal on this machine" in result["error"]
    assert run.spawned() == []


def test_once_its_agent_is_gone_it_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import windows

    run = _quiet_pane_agent_alive(monkeypatch)
    _hook("Stop", ENV)
    monkeypatch.setattr(windows, "process_running", lambda tag: "")
    plane = _Plane()
    host = _host(plane, run)
    (s,) = host.snapshot()
    assert "runs_there" not in s
    assert _resume(host, plane)["ok"]


def test_a_claude_conversation_running_anywhere_on_this_machine_is_not_resumed(
        tmp_path: Path) -> None:
    """Claude Code's own running-session file names it: never a second agent
    on one conversation, whatever Axor's record says of its pane."""
    config = tmp_path / ".claude"
    (config / "sessions").mkdir(parents=True)
    (config / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "s1"}))
    transcript = config / "projects" / "-home-ada-api" / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("")
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": "/home/ada/api",
                                                "transcript_path": str(transcript)}), VSCODE)
    plane, spawner = _Plane(), _Spawner()
    host = _host(plane, spawner=spawner)
    result = _resume(host, plane)
    assert not result["ok"] and "still runs in a terminal on this machine" in result["error"]
    assert spawner.spawned == []


def test_it_resumes_in_the_folder_its_conversation_started_in(tmp_path: Path) -> None:
    """Its hooks saw it last in a subfolder it went to: the conversation is
    kept under the folder it started in, and resumes there."""
    transcript = tmp_path / ".claude" / "projects" / "-home-ada-api" / "s1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("\n".join(json.dumps(x) for x in [
        {"type": "summary"}, {"type": "user", "cwd": "/home/ada/api"},
        {"type": "user", "cwd": "/home/ada/api/infra"}]) + "\n")
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": "/home/ada/api/infra",
                                                "transcript_path": str(transcript)}), VSCODE)
    plane, spawner = _Plane(), _Spawner()
    host = Host(plane, machine=MACHINE, backends=[_Wez(_Runner())], plaintext=True,
                load_profiles=lambda: None, load_accounts=lambda: [],
                isdir=lambda p: p in ("/home/ada/api", "/home/ada/api/infra"), spawner=spawner)
    assert _resume(host, plane)["ok"]
    ((_, cwd, argv, _),) = spawner.spawned
    assert cwd == "/home/ada/api" and argv[-2:] == ["--resume", "s1"]


def test_its_name_is_the_folder_it_started_in_wherever_its_agent_went(tmp_path: Path) -> None:
    """A session's row is named by its folder: the one it started in, not
    the subfolder its agent cd'd to last — the same name every time."""
    for cwd in ("/home/ada/api", "/home/ada/api/infra/cdk", "/home/ada/api/infra"):
        registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                    "cwd": cwd, "transcript_path": ""}), VSCODE)
    plane = _Plane()
    (s,) = _host(plane).snapshot()
    assert s["title"] == "api" and s["cwd"] == "/home/ada/api/infra"


def test_a_session_recorded_before_takes_its_name_from_its_transcript(tmp_path: Path) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text(json.dumps({"type": "user", "cwd": "/home/ada/api"}) + "\n")
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": "/home/ada/api/infra",
                                                "transcript_path": str(transcript)}), VSCODE)
    path = next((tmp_path / "host").rglob("*.json"))
    rec = json.loads(path.read_text())
    rec.pop("home")                                  # as one recorded by an older axor-wrap
    path.write_text(json.dumps(rec))
    (s,) = _host(_Plane()).snapshot()
    assert s["title"] == "api"
