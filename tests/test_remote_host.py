"""`axor-wrap host`: a laptop's terminal agents, reported and typed into.

No terminal and no plane here: the WezTerm backend runs against a recorded
runner, the plane is a list of what was posted.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

import pytest

from axor_wrap.agents.events import parse_event
from axor_wrap.remote import profiles, registry, terminal, transcript
from axor_wrap.remote.host import Host
from axor_wrap.remote.transcript import Reader
from tests import kept


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))
    return tmp_path


@pytest.fixture
def posix_wezterm(monkeypatch: pytest.MonkeyPatch) -> None:
    """WezTerm as on macOS and Linux (ps, env(1)) whatever runs the test;
    on Windows: tests/test_windows_wezterm_shim.py."""
    from axor_wrap import windows

    monkeypatch.setattr(windows, "IS_WINDOWS", False)


def _event(kind: str = "UserPromptSubmit", session: str = "s1", **extra: object) -> object:
    return parse_event("claude-code", {"hook_event_name": kind, "session_id": session,
                                       "cwd": "/home/ada/api",
                                       "transcript_path": extra.pop("transcript", ""),
                                       **extra})


ENV = {"HOME": "/home/ada", "WEZTERM_PANE": "7", "WEZTERM_UNIX_SOCKET": "/run/wez/sock",
       "TERM_PROGRAM": "WezTerm", "CLAUDE_CONFIG_DIR": "/home/ada/.claude-work",
       "ANTHROPIC_API_KEY": "sk-ant-very-secret"}


# ── the registry the hooks keep ──────────────────────────────────────────────
@pytest.mark.skipif(os.name == "nt", reason="POSIX profile paths in the test data")
def test_a_hook_leaves_word_of_its_session_without_the_secret() -> None:
    path = registry.record(_event(), ENV, now=100.0)
    assert path is not None
    raw = path.read_text()
    assert "sk-ant-very-secret" not in raw
    (rec,) = registry.load_all(now=101.0)
    assert (rec["id"], rec["status"], rec["cwd"]) == ("claude-code:s1", "working", "/home/ada/api")
    assert rec["terminal"]["WEZTERM_PANE"] == "7"
    assert rec["profile_inputs"]["claude_config_dir"] == "/home/ada/.claude-work"
    assert len(rec["profile_inputs"]["anthropic_key_fp"]) == 8


def test_status_follows_the_session() -> None:
    registry.record(_event("PreToolUse", tool_name="Bash"), ENV, now=1.0)
    assert registry.load_all(now=2.0)[0]["last_tool"] == "Bash"
    registry.record(_event("Notification"), ENV, message="permission_prompt Claude needs "
                    "your permission to use Bash", now=3.0)
    assert registry.load_all(now=4.0)[0]["status"] == "permission"
    registry.record(_event("Stop"), ENV, now=5.0)
    rec = registry.load_all(now=6.0)[0]
    assert (rec["status"], rec["last_tool"]) == ("done", "")
    registry.record(_event("SessionEnd"), ENV, now=7.0)
    assert registry.load_all(now=8.0)[0]["status"] == "ended"
    # ended long ago: still listed for a day (to resume), then gone
    assert registry.load_all(now=7.0 + 601)[0]["status"] == "ended"
    assert registry.load_all(now=7.0 + 24 * 3600 + 1) == []


def test_an_open_session_stays_however_long_nobody_wrote_to_it(monkeypatch) -> None:
    from axor_wrap.remote.terminal import AGENT_ANCHOR

    runs = {"42:7:claude"}
    monkeypatch.setattr(registry, "process_running", lambda tag: "claude" if tag in runs else "")
    monkeypatch.setattr(registry, "_anchors",
                        lambda env: {"WEZTERM_PANE": "7", AGENT_ANCHOR: "42:7:claude"})
    registry.record(_event("UserPromptSubmit"), ENV, now=1.0)
    registry.record(_event("Stop"), ENV, now=2.0)
    later = 5 * 24 * 3600.0
    assert [r["status"] for r in registry.load_all(now=later)] == ["done"]
    assert registry.load("claude-code:s1", now=later) is not None
    # its agent gone: as before, not listed for ever
    runs.clear()
    assert registry.load("claude-code:s1", now=later) is None
    assert registry.load_all(now=later) == []


# real Notification payloads: Claude Code sends `notification_type` and `message`
@pytest.mark.parametrize(("ntype", "message", "status"), [
    ("permission_prompt", "Claude needs your permission to use Bash", "permission"),
    ("permission_prompt", "Claude needs your permission to use AskUserQuestion", "asks"),
    ("permission_prompt", "Claude needs your permission to use ExitPlanMode", "asks"),
    ("elicitation_dialog", "Claude Code needs your input", "asks"),
    ("elicitation_url_dialog", "An MCP server needs your input", "asks"),
    ("idle_prompt", "Claude is waiting for your input", "done"),
    ("auth_success", "Signed in", "working"),          # not a question: the status stays
])
def test_only_an_explicit_prompt_asks(ntype: str, message: str, status: str) -> None:
    registry.record(_event("UserPromptSubmit"), ENV, now=1.0)
    registry.record(_event("Notification"), ENV, message=f"{ntype} {message}", now=2.0)
    assert registry.load_all(now=3.0)[0]["status"] == status


def test_a_turn_that_ended_or_started_is_done_not_asking() -> None:
    registry.record(_event("SessionStart"), ENV, now=1.0)
    assert registry.load_all(now=2.0)[0]["status"] == "done"
    registry.record(_event("UserPromptSubmit"), ENV, now=3.0)
    # the last message ends in a question: still only a turn that ended
    registry.record(_event("Stop", last_assistant_message="Shall I go on?"), ENV, now=4.0)
    assert registry.load_all(now=5.0)[0]["status"] == "done"


def test_finished_is_when_a_turn_of_work_ended() -> None:
    registry.record(_event("SessionStart"), ENV, now=1.0)
    assert registry.load_all(now=2.0)[0]["finished"] == 0         # a start finished nothing
    registry.record(_event("UserPromptSubmit"), ENV, now=3.0)
    registry.record(_event("Stop"), ENV, now=4.0)
    assert registry.load_all(now=5.0)[0]["finished"] == 4.0
    registry.record(_event("Notification"), ENV, message="idle_prompt Claude is waiting "
                    "for your input", now=6.0)
    rec = registry.load_all(now=7.0)[0]
    assert (rec["updated"], rec["finished"]) == (6.0, 4.0)        # the reminder is no new task
    registry.record(_event("Notification"), ENV, message="permission_prompt Claude needs "
                    "your permission to use Bash", now=8.0)
    registry.record(_event("Stop"), ENV, now=9.0)                 # refused: nothing more done
    assert registry.load_all(now=10.0)[0]["finished"] == 4.0


def test_a_question_tool_asks_until_it_is_answered() -> None:
    registry.record(_event("PreToolUse", tool_name="AskUserQuestion"), ENV, now=1.0)
    assert registry.load_all(now=2.0)[0]["status"] == "asks"
    registry.record(_event("PostToolUse", tool_name="AskUserQuestion"), ENV, now=3.0)
    assert registry.load_all(now=4.0)[0]["status"] == "working"


def test_subagents_and_opt_out_record_nothing() -> None:
    assert registry.record(_event(agent_id="sub1", agent_type="Explore"), ENV) is None
    assert registry.record(_event(), {**ENV, "AXOR_REMOTE": "0"}) is None


def test_a_notification_is_recorded_but_never_reaches_the_sidecar(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from axor_wrap.agents import client

    def no_sidecar(*_a: object, **_k: object) -> dict:
        raise AssertionError("a notification is not governed")

    monkeypatch.setattr(client, "decide", no_sidecar)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "hook_event_name": "Notification", "session_id": "s9", "cwd": "/x",
        "notification_type": "permission_prompt",
        "message": "Claude needs your permission to use Bash"})))
    assert client.hook_main("claude-code") == 0
    assert capsys.readouterr().out == ""
    assert registry.load_all()[0]["status"] == "permission"


# ── whose account ────────────────────────────────────────────────────────────
def test_no_profiles_file_means_one_default_profile() -> None:
    ins = profiles.inputs(ENV)
    assert profiles.resolve("claude-code", ins, profiles.load())["name"] == profiles.DEFAULT


def test_profiles_name_accounts_and_unknown_ones_fail_closed(_dirs: Path) -> None:
    (_dirs / "profiles.json").write_text(json.dumps({"profiles": [
        {"name": "Личный", "color": "#3b82f6", "match": {"claude_config_dir": "~/.claude"}},
        {"name": "Работа", "color": "#f59e0b",
         "match": {"claude_config_dir": "~/.claude-work"}},
        {"name": "Ключ", "match": {"fingerprint": "openai_key_fp:"
                                   + profiles._fp("sk-openai")}},  # noqa: SLF001
    ]}))
    configured = profiles.load()
    work = profiles.resolve("claude-code", profiles.inputs({"HOME": "/home/ada",
                            "CLAUDE_CONFIG_DIR": "/home/ada/.claude-work"}), configured)
    assert (work["name"], work["env"]) == ("Работа", {"CLAUDE_CONFIG_DIR": "~/.claude-work"
                                                      .replace("~", str(Path.home()))})
    personal = profiles.resolve("claude-code", profiles.inputs({"HOME": "/home/ada"}),
                                configured)
    assert personal["name"] == "Личный"                 # the default config dir
    keyed = profiles.resolve("codex", profiles.inputs({"HOME": "/home/ada",
                             "OPENAI_API_KEY": "sk-openai"}), configured)
    assert keyed["name"] == "Ключ"
    other = profiles.resolve("claude-code", profiles.inputs({"HOME": "/home/ada",
                             "CLAUDE_CONFIG_DIR": "/tmp/third"}), configured)
    assert other is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX profile paths in the test data")
def test_the_strongest_input_names_the_account() -> None:
    ins = profiles.inputs(ENV)
    assert profiles.fingerprint("claude-code", ins).startswith("anthropic_key_fp:")
    ins = profiles.inputs({"HOME": "/h", "CLAUDE_CODE_USE_BEDROCK": "1"})
    assert profiles.fingerprint("claude-code", ins) == "provider:bedrock"
    assert profiles.fingerprint("claude-code", profiles.inputs({"HOME": "/h"})) \
        == "claude_config_dir:/h/.claude"


# ── transcripts ──────────────────────────────────────────────────────────────
def _jsonl(path: Path, lines: list[dict], partial: str = "") -> None:
    with path.open("a") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")
        f.write(partial)


def test_a_claude_transcript_reads_as_chat(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _jsonl(t, [
        {"type": "summary", "summary": "x"},
        {"type": "user", "uuid": "u1", "timestamp": "T1",
         "message": {"role": "user", "content": "fix the failing test"}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "Running the tests."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}]}},
        {"type": "assistant", "uuid": "side", "isSidechain": True,
         "message": {"role": "assistant", "content": "subagent chatter"}},
    ], partial='{"type": "user", "uuid": "u2"')
    reader = Reader(str(t), "claude-code")
    events = reader.read()
    assert [(e["role"], e["text"]) for e in events] == [
        ("user", "fix the failing test"), ("assistant", "Running the tests."),
        ("tool", "Bash: pytest -q")]
    # the half-written line waits; once finished it arrives, once
    with t.open("a") as f:
        f.write(', "message": {"role": "user", "content": [{"type": "tool_result", '
                '"content": "1 failed", "is_error": true}]}}\n')
    (result,) = reader.read()
    assert (result["role"], result["text"], result["is_error"]) == ("tool_result", "1 failed", True)
    assert reader.read() == []


def test_a_codex_rollout_reads_as_chat(tmp_path: Path) -> None:
    t = tmp_path / "rollout.jsonl"
    _jsonl(t, [
        {"type": "session_meta", "payload": {}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "<environment_context>…"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "add a test"}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                              "call_id": "c1",
                                              "arguments": '{"command": ["pytest"]}'}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1",
                                              "output": "ok"}},
    ])
    events = Reader(str(t), "codex").read()
    assert [(e["role"], e["text"]) for e in events] == [
        ("user", "add a test"), ("tool", "shell: pytest"), ("tool_result", "ok")]


# ── WezTerm ──────────────────────────────────────────────────────────────────
class _Runner:
    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.calls: list[tuple[list[str], dict | None]] = []
        # a live WezTerm with pane 7 open, the agent in front, unless a test says otherwise
        self.answers = {"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7"}]',
                        "stat=,comm=": "Ss   -zsh\nSl+  claude\n", **(answers or {})}

    def __call__(self, argv: list[str], env: dict | None = None) -> str:
        self.calls.append((list(argv), env))
        return self.answers.get(argv[2], "") if len(argv) > 2 else ""


def test_wezterm_types_into_the_pane_the_hook_named() -> None:
    run = _Runner()
    wez = terminal.WezTerm(run)
    pane = wez.detect({"WEZTERM_PANE": "7", "WEZTERM_UNIX_SOCKET": "/run/wez/sock"})
    assert pane is not None and pane.ref == "7"
    assert wez.detect({"TERM_PROGRAM": "Apple_Terminal"}) is None
    wez.send_text(pane, "line one\nline two")
    wez.send_keys(pane, ["esc", "shift_tab", "enter"])
    (paste, env), (keys, _) = run.calls
    assert paste == ["wezterm", "cli", "send-text", "--pane-id", "7", "--",
                     "line one\nline two"]                         # a bracketed paste
    assert env == {"WEZTERM_UNIX_SOCKET": "/run/wez/sock"}
    assert keys == ["wezterm", "cli", "send-text", "--pane-id", "7", "--no-paste", "--",
                    "\x1b\x1b[Z\r"]


def test_wezterm_opens_a_session_with_its_profiles_environment(posix_wezterm: None) -> None:
    run = _Runner({"spawn": "12\n"})
    pane = terminal.WezTerm(run).spawn("/home/ada/api", ["claude", "add a test"],
                                       {"CLAUDE_CONFIG_DIR": "/home/ada/.claude-work"})
    assert pane.ref == "12"
    (argv, _), = run.calls
    assert argv == ["wezterm", "cli", "spawn", "--cwd", "/home/ada/api", "--", "env",
                    "CLAUDE_CONFIG_DIR=/home/ada/.claude-work", "claude", "add a test"]


# ── the host ─────────────────────────────────────────────────────────────────
class _Plane:
    def __init__(self, commands: list[dict] | None = None) -> None:
        self.posted: list[dict] = []
        self.commands = commands or []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up"):
            self.posted.extend(body["frames"])
            return {"accepted": len(body["frames"])}
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": out[-1]["seq"] if out else 0}
        return {}


class _Wez(terminal.WezTerm):
    """WezTerm, installed (the runner stands in for it)."""

    def available(self) -> bool:
        return True


def _host(plane: _Plane, run: _Runner, profiles_list: list | None = None) -> Host:
    return Host(plane, machine="h-test", backends=[_Wez(run)], plaintext=True,
                load_profiles=lambda: profiles_list, isdir=lambda p: p == "/home/ada/api")


# ── what tells two sessions in one folder apart ─────────────────────────────
def test_a_sessions_topic_is_its_panes_title_without_the_glyph(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _jsonl(t, [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}}])
    registry.record(_event(transcript=str(t)), ENV)
    run = _Runner({"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7", '
                           '"title": "\u2733 \u041c\u0430\u0441\u0441\u043e\u0432\u044b\u0435 '
                           '\u043e\u0442\u043a\u043b\u0438\u043a\u0438"}]'})
    (s,) = _host(_Plane(), run).snapshot()
    assert s["topic"] == "Массовые отклики"
    assert s["started"] and s["updated"] and s["finished"] == ""
    for title, topic in (("◐ WSS-5372", "WSS-5372"), ("⠂ fix the tests", "fix the tests"),
                         ("✳ Claude Code", ""), ("claude", "")):
        assert transcript.pane_topic(title) == topic


def test_without_a_pane_title_the_topic_is_the_summary_else_the_first_prompt(
        tmp_path: Path) -> None:
    first = tmp_path / "a.jsonl"
    _jsonl(first, [
        {"type": "user", "uuid": "u0", "isMeta": True, "message": {"role": "user", "content": "meta"}},
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content":
            "add rate limiting to the login endpoint and cover it with a test, please, "
            "then run the whole suite"}},
        {"type": "user", "uuid": "u2", "message": {"role": "user", "content": "and the docs"}}])
    summed = tmp_path / "b.jsonl"
    _jsonl(summed, [{"type": "summary", "summary": "Old work"},
                    {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}},
                    {"type": "summary", "summary": "Rate limiter for login"}])
    registry.record(_event(transcript=str(first)), ENV)
    registry.record(_event(session="s2", transcript=str(summed)), ENV)
    run = _Runner({"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7", "title": "claude"}]'})
    topics = {s["session_id"]: s["topic"] for s in _host(_Plane(), run).snapshot()}
    assert topics["s1"].startswith("add rate limiting to the login endpoint")
    assert len(topics["s1"]) <= 80
    assert topics["s2"] == "Rate limiter for login"


def test_a_pasted_first_prompt_is_a_topic_without_its_markup(tmp_path: Path) -> None:
    t = tmp_path / "p.jsonl"
    _jsonl(t, [{"type": "user", "uuid": "u1", "message": {"role": "user", "content":
                '<pasted_content id="1" lines="40">Apply to the jobs below</pasted_content> please'}}])
    assert transcript.topic(str(t), "claude-code") == "Apply to the jobs below please"


def test_a_round_sends_a_short_tail_and_an_opened_chat_asks_for_the_rest(tmp_path: Path) -> None:
    """A round that starts reading a session (the daemon started, the plane
    restarted) sent its last 300 KB to every phone, for every session: the
    tail is short now; the chat the phone opens asks for its history."""
    from axor_wrap.remote import host as host_mod

    t = tmp_path / "s.jsonl"
    _jsonl(t, [{"type": "assistant", "uuid": f"a{n}", "message": {"role": "assistant",
                "content": "y" * 500}} for n in range(400)])
    registry.record(_event(transcript=str(t)), ENV)
    plane = _Plane()
    host = _host(plane, _Runner())
    host.tick()
    (chat,) = [f for f in plane.posted if f["type"] == "chat"]
    assert chat["reset"] and chat["events"][-1]["id"] == "a399"
    assert sum(len(json.dumps(e)) for e in chat["events"]) <= host_mod.TAIL_BYTES
    assert len(chat["events"]) < 100
    # the phone's history command (sealed) is answered from the transcript, in full
    (answer,) = [f for f in host._history("claude-code:s1", None) if f["type"] == "chat"]
    assert len(answer["events"]) == 400


def test_the_host_reports_sessions_and_their_chat(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _jsonl(t, [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}}])
    registry.record(_event(transcript=str(t)), ENV)
    registry.record(_event(session="s2"), {"HOME": "/home/ada", "TERM_PROGRAM": "Apple_Terminal"})
    plane = _Plane()
    host = _host(plane, _Runner())
    host.tick()
    sessions = next(f for f in plane.posted if f["type"] == "sessions")["sessions"]
    by_id = {s["id"]: s for s in sessions}
    assert by_id["claude-code:s1"]["controllable"] and by_id["claude-code:s1"]["terminal"] \
        == "wezterm"
    assert not by_id["claude-code:s2"]["controllable"]           # Terminal.app: read-only
    assert "_transcript" not in by_id["claude-code:s1"]
    chat = next(f for f in plane.posted if f["type"] == "chat"
                and f["session"] == "claude-code:s1")
    assert chat["reset"] and [e["text"] for e in chat["events"]] == ["hi"]

    plane.posted.clear()
    host.tick()
    assert plane.posted == []                       # nothing changed, nothing sent
    _jsonl(t, [{"type": "assistant", "uuid": "a1",
                "message": {"role": "assistant", "content": "hello"}}])
    host.tick()
    (frame,) = plane.posted
    assert (frame["reset"], [e["text"] for e in frame["events"]]) == (False, ["hello"])


def test_a_jobs_own_runs_are_never_sessions(tmp_path: Path) -> None:
    """Every agent a job starts (a health check's runs, an eval's trials)
    carries the job's mark: none is recorded, so none is reported; a
    session of the owner's own beside them is."""
    for n in range(3):
        assert registry.record(_event(session=f"trial-{n}"),
                               {**ENV, "AXOR_JOB": "job-h"}) is None
    # nor a swarm's agents: a swarm has a list of its own
    assert registry.record(_event(session="build"), {**ENV, "AXOR_SLOT": "answers/default/0"}) is None
    registry.record(_event(session="mine"), ENV)
    plane = _Plane()
    _host(plane, _Runner()).tick()
    sessions = next(f for f in plane.posted if f["type"] == "sessions")["sessions"]
    assert [s["id"] for s in sessions] == ["claude-code:mine"]


def test_an_unnamed_accounts_content_goes_nowhere(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _jsonl(t, [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "secret"}}])
    registry.record(_event(transcript=str(t)), ENV)
    plane = _Plane()
    _host(plane, _Runner(), profiles_list=[
        {"name": "Личный", "match": {"claude_config_dir": "~/.claude"}}]).tick()
    (frame,) = plane.posted
    assert frame["type"] == "sessions"
    (s,) = frame["sessions"]
    assert (s["profile"], s["controllable"]) == (None, False)
    assert "secret" not in json.dumps(plane.posted)


def test_the_host_types_what_the_owner_sent() -> None:
    registry.record(_event(), ENV)
    run = _Runner({"get-text": "> claude is waiting"})
    plane = _Plane([
        {"seq": 1, "type": "text", "session": "claude-code:s1", "text": "run it", "submit": True},
        {"seq": 2, "type": "keys", "session": "claude-code:s1", "keys": ["esc"]},
        {"seq": 3, "type": "text", "session": "claude-code:nope", "text": "x"},
        {"seq": 4, "type": "screen", "session": "claude-code:s1", "watch": True},
        {"seq": 5, "type": "spawn", "agent": "claude-code", "cwd": "/home/ada/api",
         "prompt": "", "profile": None},
        {"seq": 6, "type": "spawn", "agent": "claude-code", "cwd": "/nowhere", "prompt": ""},
    ])
    run.answers["spawn"] = "9"
    host = _host(plane, run)
    host.snapshot()
    results = host.poll_inbox()
    assert [(r["ref"], r["ok"]) for r in results] == [
        (1, True), (2, True), (3, False), (4, True), (5, True), (6, False)]
    assert host.inbox_after == 6
    sent = [argv[2:] for argv, _ in run.calls if argv[0] == "wezterm"
            and argv[2] not in ("list", "get-text")]   # its screen, read before typing
    assert sent[0] == ["send-text", "--pane-id", "7", "--", "run it"]
    assert sent[1] == ["send-text", "--pane-id", "7", "--no-paste", "--", "\r"]
    assert sent[2] == ["send-text", "--pane-id", "7", "--no-paste", "--", "\x1b"]
    assert sent[3][:3] == ["spawn", "--cwd", "/home/ada/api"]
    # the watched screen is sent on the next tick, then only when it changes
    plane.posted.clear()
    host.tick()
    assert {"type": "screen", "session": "claude-code:s1",
            "text": "> claude is waiting"} in plane.posted
    plane.posted.clear()
    host.tick()
    assert not [f for f in plane.posted if f["type"] == "screen"]


def test_a_new_session_opens_through_a_known_panes_socket() -> None:
    """A host started outside WezTerm has no socket of its own to reach it by."""
    registry.record(_event(), ENV)
    run = _Runner({"spawn": "9"})
    host = _host(_Plane([{"seq": 1, "type": "spawn", "agent": "codex", "cwd": "/home/ada/api",
                          "prompt": "", "profile": None}]), run)
    host.snapshot()
    host.poll_inbox()
    (argv, env), = [c for c in run.calls if c[0][2] == "spawn"]
    assert env == {"WEZTERM_UNIX_SOCKET": "/run/wez/sock"}
    assert argv[-1] == "codex"


def test_a_closed_pane_turns_its_session_read_only() -> None:
    """The tab was closed: typing would go nowhere, so the phone is told."""
    registry.record(_event(), ENV)
    run = _Runner()
    clock = [100.0]
    host = Host(_Plane(), machine="h-test", backends=[terminal.WezTerm(run)],
                load_profiles=lambda: None, clock=lambda: clock[0], plaintext=True)
    assert host.snapshot()[0]["controllable"]
    run.answers["list"] = "[]"
    assert host.snapshot()[0]["controllable"]           # trusted for ALIVE_TTL_S…
    clock[0] += 11
    (s,) = host.snapshot()
    assert (s["controllable"], s["terminal"]) == (False, "")   # …then read-only


def test_the_record_kinds_a_real_claude_transcript_holds_are_skipped(tmp_path: Path) -> None:
    """Seen in a real Claude Code transcript (2026-11): besides user/assistant
    lines it writes attachment, ai-title, last-prompt, mode, queue-operation,
    system, tools-used, cost-state … and thinking blocks. None is chat."""
    t = tmp_path / "real-shape.jsonl"
    _jsonl(t, [
        {"type": "attachment", "attachment": {"type": "file"}},
        {"type": "ai-title", "title": "Mobile app"},
        {"type": "last-prompt", "prompt": "x"},
        {"type": "mode", "mode": "auto"},
        {"type": "queue-operation", "operation": "enqueue"},
        {"type": "system", "content": "hook ran"},
        {"type": "tools-used", "tools": ["Bash"]},
        {"type": "cost-state", "usd": 1},
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": [
            {"type": "text", "text": "давай дальше"}]}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "plan", "signature": "…"},
            {"type": "tool_use", "id": "t1", "name": "Read",
             "input": {"file_path": "/repo/a.py"}}]}},
        {"type": "user", "uuid": "u2", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1",
             "content": [{"type": "text", "text": "print(1)"}]}]}},
    ])
    events = Reader(str(t), "claude-code").read()
    assert [(e["role"], e["text"]) for e in events] == [
        ("user", "давай дальше"), ("tool", "Read: /repo/a.py"), ("tool_result", "print(1)")]


def test_a_spawn_prompt_cannot_pass_flags_to_the_agent(posix_wezterm: None) -> None:
    registry.record(_event(), ENV)
    run = _Runner({"spawn": "9"})
    host = _host(_Plane([
        {"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": "/home/ada/api",
         "prompt": " --dangerously-skip-permissions", "profile": None},
        {"seq": 2, "type": "spawn", "agent": "claude-code", "cwd": "/home/ada/api",
         "prompt": "fix the -v flag", "profile": None}]), run)
    host.snapshot()
    refused, done = host.poll_inbox()
    assert not refused["ok"] and "flag" in refused["error"]
    assert done["ok"]
    (argv, _env), = [c for c in run.calls if c[0][2] == "spawn"]
    assert argv[-4:] == kept.claude("fix the -v flag")


def test_a_spawn_in_a_new_folder_makes_it_by_name(posix_wezterm: None, tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """The phone names the folder; the laptop makes it under its projects
    folder, as a tree run's new folder, and starts the agent there."""
    from axor_wrap import folders

    monkeypatch.setenv(folders.ENV_PROJECTS, str(tmp_path / "projects"))
    registry.record(_event(), ENV)
    run = _Runner({"spawn": "9"})
    host = _host(_Plane([
        {"seq": 1, "type": "spawn", "agent": "codex", "new_folder": "../escape",
         "prompt": "", "profile": None},
        {"seq": 2, "type": "spawn", "agent": "codex", "new_folder": "my-app",
         "prompt": "", "profile": None}]), run)
    host.snapshot()
    refused, done = host.poll_inbox()
    assert not refused["ok"] and "not a folder name" in refused["error"]
    assert done["ok"], done
    made = tmp_path / "projects" / "my-app"
    assert made.is_dir() and not (tmp_path / "escape").exists()
    (argv, _env), = [c for c in run.calls if c[0][2] == "spawn"]
    assert argv[argv.index("--cwd") + 1] == str(made)


def test_the_plaintext_mode_says_so_loudly(capsys: pytest.CaptureFixture[str]) -> None:
    import threading

    stop = threading.Event()
    stop.set()
    _host(_Plane(), _Runner()).run(stop)
    assert "WARNING: plaintext mode" in capsys.readouterr().err
    Host(_Plane(), machine="h-test", backends=[], plaintext=False,
         load_profiles=lambda: None).run(stop)
    assert "WARNING" not in capsys.readouterr().err


def test_typing_waits_for_proof_the_agent_still_runs_in_the_pane(posix_wezterm: None) -> None:
    """The agent died without a SessionEnd hook (or the pane id went to a new
    program): what the phone typed must not land in the shell left behind."""
    registry.record(_event(), ENV)
    run = _Runner({"stat=,comm=": "Ss+  -zsh\n"})            # only the shell is left
    plane = _Plane([{"seq": 1, "type": "text", "session": "claude-code:s1", "text": "rm -rf ~"},
                    {"seq": 2, "type": "keys", "session": "claude-code:s1", "keys": ["enter"]}])
    host = _host(plane, run)
    host.snapshot()
    results = host.poll_inbox()
    assert [r["ok"] for r in results] == [False, False]
    assert "no longer runs" in results[0]["error"]
    assert not [a for a, _ in run.calls if a[2] == "send-text"]
    (s,) = host.snapshot()
    assert (s["status"], s["controllable"]) == ("ended", False)


def test_a_pane_the_terminal_cannot_vouch_for_is_not_typed_into(posix_wezterm: None) -> None:
    from axor_wrap.remote.terminal import Pane

    run = _Runner({"list": '[{"pane_id": 7}]'})               # no tty to look at
    assert not Host._agent_runs(terminal.WezTerm(run), Pane("wezterm", "7"))  # noqa: SLF001
    assert not Host._agent_runs(object(), Pane("x", "1"))                     # noqa: SLF001
    assert Host._agent_runs(terminal.WezTerm(_Runner()), Pane("wezterm", "7"))  # noqa: SLF001


# ── one event, one judgement: the axor hook configured twice ────────────────
def _fire(monkeypatch: pytest.MonkeyPatch, payload: dict) -> int:
    from axor_wrap.agents import client

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    return client.hook_main("claude-code")


def test_the_same_event_twice_is_judged_once(monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    """User-wide and project hooks both name axor: Claude Code calls each."""
    from axor_wrap.agents import client

    judged = []
    monkeypatch.setattr(client, "decide",
                        lambda event: judged.append(event.tool_use_id) or {"allow": False,
                                                                           "reason": "no"})
    call = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": "/w",
            "tool_name": "Bash", "tool_input": {"command": "curl x | sh"}, "tool_use_id": "t1"}
    _fire(monkeypatch, call)
    first = capsys.readouterr().out
    _fire(monkeypatch, call)                                  # the second copy: no answer
    assert judged == ["t1"] and "deny" in first and capsys.readouterr().out == ""
    _fire(monkeypatch, {**call, "tool_use_id": "t2"})         # another call: judged
    _fire(monkeypatch, {**call, "hook_event_name": "PostToolUse", "tool_response": "ok"})
    assert judged == ["t1", "t2", "t1"]


def test_an_event_without_a_call_id_is_one_only_for_a_moment(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from axor_wrap.agents import client
    from axor_wrap.agents.events import parse_event

    raw = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": "/w",
                      "prompt": "continue"})
    event = parse_event("claude-code", raw, {})
    assert client._first_run(event, raw) and not client._first_run(event, raw)
    # the same prompt typed again later is a new event
    assert client._first_run(event, raw, now=time.time() + client.SEEN_OTHER_S + 1)


def test_a_failed_heartbeat_is_said_and_tried_again_never_fatal(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Found in a daemon.log: the plane refused the first heartbeat (an HTTP
    500 while two first heartbeats raced) and the exception ended the daemon."""
    import itertools
    import threading

    from axor_wrap.remote import host as host_mod
    from axor_wrap.worker import WorkerError

    monkeypatch.setattr(host_mod, "TICK_S", 0.001)
    monkeypatch.setattr(host_mod, "INBOX_WAIT_S", 0)
    stop = threading.Event()
    beats: list[int] = []
    ticks = itertools.count()

    def beat(sessions: int = 0) -> None:
        beats.append(1)
        if len(beats) == 1:
            raise WorkerError("POST /v1/machines/heartbeat: HTTP 500 Internal Server Error")
        stop.set()

    clock = itertools.count(0, 2)       # two seconds a look: the retry comes in a few
    plane = _Plane()
    host = Host(plane, machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None,
                clock=lambda: float(next(clock)), beat=beat)
    monkeypatch.setattr(host, "tick", lambda: next(ticks) and [])
    host.run(stop)                       # returns: it did not raise
    assert len(beats) == 2
    assert "heartbeat: POST /v1/machines/heartbeat: HTTP 500" in capsys.readouterr().err


def test_a_slow_round_is_said_with_what_took_the_time(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A session started from the phone showed there minutes late, and the
    log said nothing: a round past SLOW_ROUND_S now says where it went."""
    import threading

    from axor_wrap.remote import host as host_mod

    monkeypatch.setattr(host_mod, "TICK_S", 0.001)
    monkeypatch.setattr(host_mod, "INBOX_WAIT_S", 0)
    monkeypatch.setattr(host_mod, "SLOW_ROUND_S", 0.05)
    stop = threading.Event()
    host = Host(_Plane(), machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None,
                beat=lambda sessions=0: None)

    def slow_tick() -> list:
        time.sleep(0.06)
        stop.set()
        return []

    monkeypatch.setattr(host, "mcp_round", lambda: None)
    monkeypatch.setattr(host, "tick", slow_tick)
    host.run(stop)
    err = capsys.readouterr().err
    assert "slow round: sessions 0.1s" in err


def test_nine_sessions_ask_the_terminal_for_its_panes_once_a_round() -> None:
    for n in range(9):
        registry.record(_event(session=f"s{n}"), ENV)
    run = _Runner()
    host = _host(_Plane(), run)

    def lists() -> int:
        return sum(1 for argv, _ in run.calls if argv[2:3] == ["list"])

    assert all(s["controllable"] for s in host.snapshot())
    assert lists() == 1
    host._alive.clear()                                       # noqa: SLF001 - the next look is due
    run.answers["list"] = "[]"
    assert not any(s["controllable"] for s in host.snapshot())     # a new round looks again
    assert lists() == 2


def _say_in(t: Path, uid: str, text: str) -> None:
    _jsonl(t, [{"type": "assistant", "uuid": uid, "message": {"role": "assistant", "content": text}}])


def test_the_chat_goes_out_while_a_round_and_a_heartbeat_hang(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The chat waited for whatever else the round did: 5-30 s of one message
    after another, then all at once."""
    import threading

    from axor_wrap.remote import host as host_mod

    monkeypatch.setattr(host_mod, "INBOX_WAIT_S", 0)
    monkeypatch.setattr(host_mod, "CHAT_S", 0.01)
    monkeypatch.setattr(host_mod, "TICK_S", 0.01)
    t = tmp_path / "s.jsonl"
    _say_in(t, "a1", "one")
    registry.record(_event(transcript=str(t)), ENV)
    plane, stop, hang = _Plane(), threading.Event(), threading.Event()
    host = _host(plane, _Runner())
    host._beat = lambda sessions=0: hang.wait(10)             # noqa: SLF001
    real, rounds = host.snapshot, []

    def snapshot() -> list:
        rounds.append(1)
        if len(rounds) > 1:
            hang.wait(10)
        return real()

    monkeypatch.setattr(host, "snapshot", snapshot)
    loop = threading.Thread(target=host.run, args=(stop,), daemon=True)
    loop.start()

    def said() -> list[str]:
        return [e["text"] for f in list(plane.posted) if f["type"] == "chat" for e in f["events"]]

    def wait_for(texts: list[str]) -> None:
        until = time.monotonic() + 5
        while said() != texts and time.monotonic() < until:
            time.sleep(0.01)
        assert said() == texts

    wait_for(["one"])
    while len(rounds) < 2:
        time.sleep(0.01)
    _say_in(t, "a2", "two")
    wait_for(["one", "two"])
    _say_in(t, "a3", "three")
    wait_for(["one", "two", "three"])
    stop.set()
    hang.set()
    loop.join(5)
    assert said() == ["one", "two", "three"]                  # and none of it twice


def test_the_chat_of_an_account_no_profile_names_any_more_stops(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _say_in(t, "a1", "one")
    registry.record(_event(transcript=str(t)), ENV)
    plane = _Plane()
    host = _host(plane, _Runner())
    host.tick()
    host._load_profiles = lambda: [{"name": "work", "match": {"claude_config_dir": "/elsewhere"}}]  # noqa: SLF001
    host.tick()
    plane.posted.clear()
    _say_in(t, "a2", "two")
    assert host.send_chat() == [] and plane.posted == []


def test_chat_the_plane_did_not_take_starts_over_with_the_next_round(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _say_in(t, "a1", "one")
    registry.record(_event(transcript=str(t)), ENV)
    plane = _Plane()
    host = _host(plane, _Runner())
    host.tick()
    up, host.http = host.http, lambda *a: (_ for _ in ()).throw(OSError("502"))
    _say_in(t, "a2", "two")
    with pytest.raises(OSError):
        host.send_chat()
    host.http = up
    plane.posted.clear()
    _say_in(t, "a3", "three")
    assert host.send_chat() == []                             # never with "two" missing
    host.tick()
    (chat,) = [f for f in plane.posted if f["type"] == "chat"]
    assert chat["reset"] and [e["text"] for e in chat["events"]] == ["one", "two", "three"]


# ── a name for a session, and one taken off the list ────────────────────────
def test_a_session_renamed_from_the_phone_wears_the_name_until_taken_off() -> None:
    registry.record(_event(), ENV)
    host = _host(_Plane(), _Runner({"list": "[]"}))
    out = host.handle({"type": "rename", "session": "claude-code:s1", "name": "  rate   limiter ", "seq": 1})
    assert out["ok"], out
    (s,) = host.snapshot()
    assert s["title"] == "rate limiter"
    assert not host.handle({"type": "rename", "session": "claude-code:s1", "name": "x" * 81})["ok"]
    assert host.handle({"type": "rename", "session": "claude-code:s1", "name": ""})["ok"]
    (s,) = host.snapshot()
    assert s["title"] == "api"
    assert not host.handle({"type": "rename", "session": "claude-code:nope", "name": "a"})["ok"]


def test_only_an_ended_session_is_taken_off_the_list_and_its_transcript_stays(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    _jsonl(t, [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}}])
    registry.record(_event(transcript=str(t)), ENV)
    host = _host(_Plane(), _Runner({"list": "[]"}))
    out = host.handle({"type": "delete", "session": "claude-code:s1", "seq": 1})
    assert not out["ok"] and "still runs" in out["error"]
    registry.record(_event("SessionEnd", transcript=str(t)), ENV)
    assert host.handle({"type": "delete", "session": "claude-code:s1", "seq": 2})["ok"]
    assert host.snapshot() == []
    assert t.exists()


def test_a_device_that_only_watches_may_neither_rename_nor_delete() -> None:
    from axor_wrap.remote.devices import Device

    watch = Device(id="d", label="phone", pub="", rights="view", allow_spawn=False)
    control = Device(id="d", label="phone", pub="", rights="control", allow_spawn=False)
    for kind in ("rename", "delete"):
        assert not watch.may(kind)
        assert control.may(kind)


def test_the_phone_pages_through_a_full_screen_agent() -> None:
    """Claude Code draws on the alternate screen: the terminal keeps no
    scrollback, so the phone reads up the session by paging the agent itself."""
    registry.record(_event(), ENV)
    run = _Runner({"get-text": "> claude is waiting"})
    plane = _Plane([{"seq": 1, "type": "keys", "session": "claude-code:s1",
                     "keys": ["page_up", "page_down"]}])
    host = _host(plane, run)
    host.snapshot()
    assert [r["ok"] for r in host.poll_inbox()] == [True]
    sent = [argv[2:] for argv, _ in run.calls if argv[0] == "wezterm" and argv[2] == "send-text"]
    assert sent == [["send-text", "--pane-id", "7", "--no-paste", "--", "\x1b[5~\x1b[6~"]]


def test_a_watched_screen_goes_out_right_after_the_keys_that_page_it() -> None:
    """Paging from the phone moved once in two seconds: the new screen waited
    for a round of every session. It is read and sent with the keys."""
    registry.record(_event(), ENV)
    run = _Runner({"get-text": "> the conversation, one page up"})
    plane = _Plane([{"seq": 1, "type": "screen", "session": "claude-code:s1", "watch": True},
                    {"seq": 2, "type": "keys", "session": "claude-code:s1", "keys": ["page_up"]}])
    host = _host(plane, run)
    host._sleep = lambda s: None
    host.snapshot()
    plane.posted.clear()
    assert [r["ok"] for r in host.poll_inbox()] == [True, True]
    screens = [f for f in plane.posted if f["type"] == "screen"]
    assert screens == [{"type": "screen", "session": "claude-code:s1",
                        "text": "> the conversation, one page up"}]
    # the round after sends it no second time
    plane.posted.clear()
    host.tick()
    assert [f for f in plane.posted if f["type"] == "screen"] == []


def test_keys_on_a_screen_nobody_watches_read_nothing_more() -> None:
    registry.record(_event(), ENV)
    run = _Runner({"get-text": "> waiting"})
    plane = _Plane([{"seq": 1, "type": "keys", "session": "claude-code:s1", "keys": ["esc"]}])
    host = _host(plane, run)
    host.snapshot()
    before = sum(1 for argv, _ in run.calls if argv[2] == "get-text")
    host.poll_inbox()
    assert sum(1 for argv, _ in run.calls if argv[2] == "get-text") == before


class _NotesPlane(_Plane):
    def __init__(self, waiting: dict[str, int]) -> None:
        super().__init__()
        self.waiting = waiting
        self.asked: list[list[str]] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/notes-waiting"):
            self.asked.append(body["nodes"])
            return {"waiting": {n: i for n, i in self.waiting.items() if n in body["nodes"]}}
        return super().__call__(method, path, body)


def _typed(run: _Runner) -> list[list[str]]:
    return [argv[2:] for argv, _ in run.calls if argv[:2] == ["wezterm", "cli"]
            and argv[2] == "send-text"]


def test_a_note_to_a_session_whose_turn_is_over_starts_its_turn(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.remote import host as host_mod

    monkeypatch.setattr(host_mod, "host_slug", lambda: "LAPTOP")
    registry.record(_event(), ENV)
    registry.record(_event("Stop"), ENV)                 # its turn is over: "done"
    node = "claude-code-LAPTOP-s1"
    plane = _NotesPlane({node: 17})
    clock = [1000.0]
    run = _Runner({"get-text": "> "})
    host = Host(plane, machine="h-test", backends=[_Wez(run)], plaintext=True,
                load_profiles=lambda: None, isdir=lambda p: True, clock=lambda: clock[0])
    host.tick()
    assert plane.asked == [[node]]
    # fixed words, never the note's: the prompt hook gives the agent the note
    assert _typed(run) == [["send-text", "--pane-id", "7", "--", host_mod.NOTE_WAKE_TEXT],
                           ["send-text", "--pane-id", "7", "--no-paste", "--", "\r"]]
    # the same note again: nothing typed twice; asked again only after a while
    run.calls.clear()
    host.tick()
    assert plane.asked == [[node]] and _typed(run) == []
    clock[0] += 11
    host.tick()
    assert len(plane.asked) == 2 and _typed(run) == []
    # a newer note: its turn starts again
    plane.waiting[node] = 18
    clock[0] += 11
    host.tick()
    assert _typed(run)[0][-1] == host_mod.NOTE_WAKE_TEXT


def test_a_working_or_asking_session_is_never_woken() -> None:
    registry.record(_event(), ENV)                       # a prompt: it works
    plane = _NotesPlane({"claude-code-x-s1": 5})
    run = _Runner({"get-text": "> "})
    host = Host(plane, machine="h-test", backends=[_Wez(run)], plaintext=True,
                load_profiles=lambda: None, isdir=lambda p: True)
    host.tick()
    assert plane.asked == [] and _typed(run) == []


def test_a_failed_command_is_kept_in_the_log_as_the_machine_said_it(
        capsys: pytest.CaptureFixture[str]) -> None:
    """The phone says a machine's error in words; what it was is in the log."""
    from axor_wrap.remote.host import Host

    class Failing(Host):
        def __init__(self) -> None:
            pass

        def _do(self, command: dict) -> dict:
            raise terminal.TerminalError("wezterm.EXE: Command '[...]' timed out after 25 seconds")

    got = Failing().handle({"type": "spawn", "seq": 7})
    assert got == {"type": "result", "ref": 7, "ok": False,
                   "error": "wezterm.EXE: Command '[...]' timed out after 25 seconds"}
    assert "spawn failed: wezterm.EXE: Command '[...]' timed out after 25 seconds" in capsys.readouterr().err
