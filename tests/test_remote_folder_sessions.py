"""A folder's earlier sessions, from each agent's own history (`folder_sessions`),
and one tap that goes on with one of them (`resume` by agent, id, folder, account).

The transcripts here are written as each CLI writes them (checked against
Claude Code 2.1.337, Codex 0.170.0 and Qwen Code 0.29.5 in a throwaway HOME):
the lines and fields the reader looks at, in their order and spelling.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from axor_wrap.remote import past, profiles, providers, registry
from axor_wrap.remote.devices import Device, Devices, HostKey
from axor_wrap.remote.host import Host
from tests import kept
from tests.test_providers import (  # noqa: F401 - fixtures
    ACCOUNT_ID,
    KEY,
    MACHINE,
    _account,
    host_key,
)
from tests.test_remote_e2e import Phone, Plane
from tests.test_remote_resume import _posix, _Runner, _Spawner, _Wez  # noqa: F401 - fixture

S1, S2, S3 = ("8626c3c0-4124-43f0-9f49-a571608c6aa1", "d0950393-f8e5-458b-96bd-fc5c06e718bd",
              "60b6da33-5832-4e25-89f4-4ced6f835c48")


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()


@pytest.fixture
def folder(tmp_path: Path) -> str:
    path = tmp_path / "work" / "my_app.v2"
    path.mkdir(parents=True)
    return str(path)


# ── Claude Code ──────────────────────────────────────────────────────────────
def _claude_lines(sid: str, cwd: str, prompt: str, *more: dict) -> list[dict]:
    """A session as Claude Code 2.1 writes it: bookkeeping lines around the
    prompt and the answer (which carries the model)."""
    common = {"isSidechain": False, "userType": "external", "entrypoint": "cli", "cwd": cwd,
              "sessionId": sid, "version": "2.1.337", "gitBranch": "main"}
    return [
        {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-12-07T12:00:21.693Z",
         "sessionId": sid, "content": prompt},
        {"parentUuid": None, **common, "promptId": "p1", "type": "user", "uuid": "u1",
         "timestamp": "2026-12-07T12:00:21.773Z", "permissionMode": "default",
         "message": {"role": "user", "content": prompt}},
        {"parentUuid": "u1", **common, "type": "attachment", "uuid": "a1",
         "timestamp": "2026-12-07T12:00:21.771Z", "attachment": {"type": "skill_listing"}},
        {"type": "api-request-blob", "sessionId": sid, "hash": "56cd",
         "message": {"role": "user", "content": [{"type": "text", "text": "<system-reminder>x"}]}},
        {"parentUuid": "a1", **common, "type": "assistant", "uuid": "r1",
         "timestamp": "2026-12-07T12:00:21.885Z", "requestedModel": "claude-opus-5-5",
         "message": {"id": "msg_1", "type": "message", "role": "assistant",
                     "model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}]}},
        {"type": "last-prompt", "lastPrompt": prompt, "leafUuid": "r1", "sessionId": sid},
        *more,
    ]


def _write(path: Path, lines: list[dict], mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(json.dumps(ln, separators=(",", ":")).encode() + b"\n"
                              for ln in lines))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _claude(base: Path, folder: str, sid: str, prompt: str, *more: dict,
            mtime: float | None = None, cwd: str | None = None) -> Path:
    return _write(base / "projects" / past.claude_name(folder) / f"{sid}.jsonl",
                  _claude_lines(sid, cwd or folder, prompt, *more), mtime)


def test_claude_codes_folder_name_is_its_path_with_every_other_character_a_dash() -> None:
    assert past.claude_name("/home/ada/My Folder.v2_x") == "-home-ada-My-Folder-v2-x"
    assert past.claude_name("C:\\Users\\ada\\api") == "C--Users-ada-api"


def test_claude_sessions_newest_first_titled_as_its_own_picker_titles_them(
        tmp_path: Path, folder: str) -> None:
    base, now = tmp_path / "cfg", time.time()
    _claude(base, folder, S1, "first question about the parser", mtime=now - 7200)
    _claude(base, folder, S2, "second one", {"type": "ai-title", "aiTitle": "Parser cleanup",
                                             "sessionId": S2}, mtime=now - 60)
    _claude(base, folder, S3, "x" * 200,
            {"type": "ai-title", "aiTitle": "An AI title", "sessionId": S3},
            {"type": "custom-title", "customTitle": "Renamed by me", "sessionId": S3},
            mtime=now - 600)
    got = past.sessions("claude-code", folder, base)
    assert [(s["session_id"], s["title"]) for s in got] == [
        (S2, "Parser cleanup"), (S3, "Renamed by me"), (S1, "first question about the parser")]
    assert got[0] == {"session_id": S2, "title": "Parser cleanup",
                      "updated": got[0]["updated"], "turns": 1, "turns_more": False,
                      "model": "claude-opus-5-5", "_path": got[0]["_path"]}
    assert got[0]["updated"].endswith("Z")


def test_claude_titles_skip_what_the_person_did_not_type(tmp_path: Path, folder: str) -> None:
    """A meta line, a sidechain's, a compact summary, a slash command, a
    system reminder: none is the title, and none counts as a turn."""
    base = tmp_path / "cfg"
    lines = _claude_lines(S1, folder, "the real question")
    common = {k: lines[1][k] for k in ("cwd", "sessionId", "version")}
    noise = [
        {**common, "type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
        {**common, "type": "user", "isSidechain": True,
         "message": {"role": "user", "content": "sidechain"}},
        {**common, "type": "user", "isCompactSummary": True,
         "message": {"role": "user", "content": "This session is being continued…"}},
        {**common, "type": "user",
         "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
        {**common, "type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>be brief</system-reminder>"}]}},
        {**common, "type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "file body"}]}},
    ]
    _write(base / "projects" / past.claude_name(folder) / f"{S1}.jsonl", noise + lines
           + [{**common, "type": "user", "message": {"role": "user", "content": [
               {"type": "text", "text": "and a second\n  question"}]}}])
    (got,) = past.sessions("claude-code", folder, base)
    assert (got["title"], got["turns"]) == ("the real question", 2)


def test_claude_lists_no_session_nothing_was_asked_in_nor_another_folders(
        tmp_path: Path, folder: str) -> None:
    """Two folders can make one name (`a/b-c` and `a/b/c`): the cwd its
    lines carry tells them apart."""
    base = tmp_path / "cfg"
    _claude(base, folder, S1, "mine")
    _claude(base, folder, S2, "elsewhere", cwd=folder.replace("my_app.v2", "my/app/v2"))
    empty = base / "projects" / past.claude_name(folder) / f"{S3}.jsonl"
    _write(empty, [{"type": "queue-operation", "operation": "enqueue", "sessionId": S3}])
    _write(base / "projects" / past.claude_name(folder) / "not an id.jsonl",
           _claude_lines("x", folder, "odd"))
    assert [s["session_id"] for s in past.sessions("claude-code", folder, base)] == [S1]
    assert past.sessions("claude-code", folder + "-other", base) == []


def test_claude_names_past_200_characters_are_cut_and_hashed(tmp_path: Path) -> None:
    deep = tmp_path / ("a" * 120) / ("b" * 120)
    deep.mkdir(parents=True)
    base, name = tmp_path / "cfg", past.claude_name(str(deep))
    assert len(name) > 200
    _write(base / "projects" / f"{name[:200]}-1k2j3h" / f"{S1}.jsonl",
           _claude_lines(S1, str(deep), "deep"))
    assert [s["title"] for s in past.sessions("claude-code", str(deep), base)] == ["deep"]


def test_a_big_transcript_is_read_at_its_head_and_tail_only(tmp_path: Path, folder: str) -> None:
    base = tmp_path / "cfg"
    lines = _claude_lines(S1, folder, "the first prompt")
    filler = {**lines[1], "message": {"role": "user", "content": "later " + "y" * 2000}}
    path = _claude(base, folder, S1, "the first prompt")
    with path.open("ab") as f:
        for _ in range(1500):                        # ~3 MB of turns
            f.write(json.dumps(filler, separators=(",", ":")).encode() + b"\n")
        f.write(b'{"type":"custom-title","customTitle":"named at the end","sessionId":"'
                + S1.encode() + b'"}\n')
    (got,) = past.sessions("claude-code", folder, base)
    assert got["title"] == "named at the end" and got["turns_more"] is True
    assert 1 < got["turns"] < 1501


def test_two_hundred_sessions_are_listed_quickly(tmp_path: Path, folder: str) -> None:
    base, now = tmp_path / "cfg", time.time()
    for n in range(200):
        _claude(base, folder, f"s{n:04d}", f"prompt {n} " + "z" * 3000, mtime=now - n)
    started = time.perf_counter()
    got = past.sessions("claude-code", folder, base)
    took = time.perf_counter() - started
    assert [s["session_id"] for s in got[:2]] == ["s0000", "s0001"] and len(got) == past.LIMIT
    assert took < 1.0, took          # ~30 ms here; 300 ms is the aim on a laptop


def test_a_running_claude_session_is_known_by_the_file_it_keeps_while_it_runs(
        tmp_path: Path) -> None:
    base = tmp_path / "cfg"
    _write(base / "sessions" / f"{os.getpid()}.json",
           [{"pid": os.getpid(), "sessionId": S1, "cwd": "/w", "kind": "interactive"}])
    _write(base / "sessions" / "999999999.json", [{"pid": 999999999, "sessionId": S2}])
    (base / "sessions" / "broken.json").write_text("{")
    assert past.claude_running(base) == {S1}


# ── Codex ────────────────────────────────────────────────────────────────────
def _rollout(base: Path, sid: str, cwd: str, prompt: str, *, source: str = "cli",
             mtime: float | None = None) -> Path:
    meta = {"timestamp": "2026-12-07T12:02:09.004Z", "type": "session_meta", "payload": {
        "account_scoped": True, "session_id": sid, "id": sid, "timestamp": "2026-12-07T12:02:09.004Z",
        "cwd": cwd, "originator": "codex_cli_rs", "cli_version": "0.170.0", "source": source,
        "model_provider": "openai", "base_instructions": {"text": "You are Codex. " * 1500}}}
    item = {"type": "message", "role": "user"}
    return _write(base / "sessions" / "2026" / "12" / "07"
                  / f"rollout-2026-12-07T16-02-09-{sid}.jsonl", [
        meta,
        {"timestamp": "t", "type": "event_msg", "payload": {"type": "task_started"}},
        {"timestamp": "t", "type": "response_item", "payload": {**item, "content": [
            {"type": "input_text", "text": "<environment_context>\n  <cwd>x</cwd>"}]}},
        {"timestamp": "t", "type": "response_item", "payload": {**item, "content": [
            {"type": "input_text", "text": "# AGENTS.md instructions for x"}]}},
        {"timestamp": "t", "type": "turn_context", "payload": {"cwd": cwd, "model": "gpt-5.5-codex"}},
        {"timestamp": "t", "type": "response_item", "payload": {**item, "content": [
            {"type": "input_text", "text": prompt}]}},
        {"timestamp": "t", "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}},
    ], mtime)


def test_codex_sessions_of_the_folder_from_its_rollouts(tmp_path: Path, folder: str) -> None:
    base, now = tmp_path / "codex", time.time()
    _rollout(base, S1, folder, "fix the login bug", mtime=now - 100)
    _rollout(base, S2, folder, "add a health endpoint", mtime=now - 50)
    _rollout(base, S3, str(tmp_path), "another folder", mtime=now)
    _rollout(base, "019a0000-0000-7000-8000-000000000004", folder, "a codex exec run",
             source="exec", mtime=now)
    (base / "session_index.jsonl").write_bytes(
        b'{"id":"' + S2.encode() + b'","thread_name":"old name","updated_at":"t"}\n'
        b'{"id":"' + S2.encode() + b'","thread_name":"Health check","updated_at":"t"}\n')
    got = past.sessions("codex", folder, base)
    assert [(s["session_id"], s["title"], s["turns"], s["model"]) for s in got] == [
        (S2, "Health check", 1, "gpt-5.5-codex"), (S1, "fix the login bug", 1, "gpt-5.5-codex")]
    assert past.find("codex", folder, base, S1)["title"] == "fix the login bug"
    assert past.find("codex", folder, base, S3) is None


# ── Qwen Code ────────────────────────────────────────────────────────────────
def _qwen(base: Path, folder: str, sid: str, prompt: str, *, title: str | None = None) -> Path:
    head = {"sessionId": sid, "timestamp": "2026-12-07T12:03:30.855Z", "cwd": folder,
            "version": "0.29.5"}
    path = _write(base / "projects" / past.qwen_name(folder) / "chats" / f"{sid}.jsonl", [
        {"uuid": "u1", "parentUuid": None, **head, "type": "user", "provenance": "real_user",
         "message": {"role": "user", "parts": [{"text": prompt}]}},
        {"uuid": "u2", "parentUuid": "u1", **head, "type": "system", "subtype": "permission_context_snapshot",
         "message": {"role": "user", "parts": [{"text": "<system-reminder>\nEffective permissions"}]}},
        {"uuid": "u3", "parentUuid": "u2", **head, "type": "assistant", "model": "qwen3-coder-plus",
         "message": {"role": "model", "parts": [{"text": "ok"}]}},
    ])
    if title is not None:
        path.with_name(f"{sid}.title.json").write_text(json.dumps(
            {"version": 1, "displayName": title, "source": "prompt", "updatedAt": "t"}))
    return path


def test_qwen_sessions_of_the_folder_with_their_own_titles(tmp_path: Path, folder: str) -> None:
    base = tmp_path / "qwen"
    _qwen(base, folder, S1, "refactor the qwen parser")
    _qwen(base, folder, S2, "a prompt", title="Named in Qwen")
    got = {s["session_id"]: s for s in past.sessions("qwen-code", folder, base)}
    assert {k: (v["title"], v["turns"], v["model"]) for k, v in got.items()} == {
        S1: ("refactor the qwen parser", 1, "qwen3-coder-plus"),
        S2: ("Named in Qwen", 1, "qwen3-coder-plus")}


def test_qwen_codes_folder_name_is_lower_case_on_windows() -> None:
    assert past.qwen_name("C:\\Work\\My_App", windows=True) == "c--work-my-app"
    assert past.qwen_name("/home/ada/My_App", windows=False) == "-home-ada-My-App"


# ── on the laptop: the phone asks, sealed ────────────────────────────────────
WORK = {"id": "claude-code:.claude-work", "agent": "claude-code", "name": "work",
        "standard": False}


def _paired(tmp_path: Path, plane: Plane, rights: str = "control", allow_spawn: bool = True,
            run: _Runner | None = None, spawner: _Spawner | None = None,
            **more: object) -> tuple[Host, Phone, Path]:
    base = tmp_path / "home" / ".claude-work"
    base.mkdir(parents=True, exist_ok=True)
    account = {**WORK, "dir": str(base)}
    host = Host(plane, machine=MACHINE, backends=[_Wez(run or _Runner())], plaintext=False,
                load_profiles=more.pop("load_profiles", lambda: None),
                load_accounts=lambda: [account], spawner=spawner, **more)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=rights,
                         allow_spawn=allow_spawn))
    return host, phone, base


def _ask(host: Host, plane: Plane, phone: Phone, command: dict) -> list[dict]:
    plane.posted.clear()
    plane.commands = [phone.send({**command, "id": "c-1"})]
    host.poll_inbox()
    return phone.read(plane.posted)


def test_the_phone_gets_the_folders_sessions_sealed_for_it_alone(
        tmp_path: Path, folder: str) -> None:
    plane = Plane()
    host, phone, base = _paired(tmp_path, plane)
    now = time.time()
    _claude(base, folder, S1, "never seen by Axor", mtime=now - 3600)
    _claude(base, folder, S2, "runs in its pane", mtime=now - 60)
    _claude(base, folder, S3, "runs in a terminal Axor does not know", mtime=now - 30)
    _write(base / "sessions" / f"{os.getpid()}.json", [{"pid": os.getpid(), "sessionId": S3}])
    # Axor's record of S2: it runs in WezTerm pane 7
    registry.adopt("claude-code", S2, cwd=folder, transcript_path="", inputs={},
                   anchors={"WEZTERM_PANE": "7"})
    host.snapshot()
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                         "folder": folder, "account": WORK["id"]})
    assert [s["session_id"] for s in frame["sessions"]] == [S3, S2, S1]
    assert {s["session_id"]: (s["running"], s["session"]) for s in frame["sessions"]} == {
        S3: (True, None), S2: (True, f"claude-code:{S2}"), S1: (False, None)}
    assert (frame["id"], frame["ok"], frame["agent"], frame["folder"]) == (
        "c-1", True, "claude-code", folder)
    assert set(frame["sessions"][2]) == {"session_id", "title", "updated", "turns",
                                         "turns_more", "model", "running", "session"}
    # titles only inside the seal: nothing of them in the clear
    assert "never seen" not in json.dumps(plane.posted)
    # another account's folder holds none of these
    (other,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "codex",
                                         "folder": folder})
    assert other["ok"] and other["sessions"] == []


def test_listing_takes_the_right_to_start_sessions(tmp_path: Path, folder: str) -> None:
    plane = Plane()
    host, phone, base = _paired(tmp_path, plane, allow_spawn=False)
    _claude(base, folder, S1, "secret title")
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                         "folder": folder, "account": WORK["id"]})
    assert frame["type"] == "result" and not frame["ok"] and "may not folder_sessions" in frame["error"]
    assert "secret title" not in json.dumps(phone.read(plane.posted))
    assert Device("d", "p", "k", "control", True).may("folder_sessions")
    assert not Device("d", "p", "k", "view", True).may("folder_sessions")


def test_a_folder_or_account_not_here_is_said_in_words(tmp_path: Path, folder: str) -> None:
    plane = Plane()
    host, phone, _ = _paired(tmp_path, plane)
    (gone,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                        "folder": folder + "-gone"})
    assert not gone["ok"] and "no such folder" in gone["error"] and gone["sessions"] == []
    (nope,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                        "folder": folder, "account": "claude-code:.claude-x"})
    assert not nope["ok"] and "no account" in nope["error"]


def test_an_accounts_sessions_whose_profile_is_not_recognized_are_not_listed(
        tmp_path: Path, folder: str) -> None:
    plane = Plane()
    only_other = [{"name": "other", "match": {"claude_config_dir": "/nowhere"}}]
    host, phone, base = _paired(tmp_path, plane, load_profiles=lambda: only_other)
    _claude(base, folder, S1, "secret title")
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                         "folder": folder, "account": WORK["id"]})
    assert not frame["ok"] and "profile is not recognized" in frame["error"]
    assert "secret title" not in json.dumps(frame)


# ── continue one ─────────────────────────────────────────────────────────────
def _continue(host: Host, plane: Plane, phone: Phone, folder: str, sid: str = S1,
              **more: object) -> dict:
    frames = _ask(host, plane, phone, {"type": "resume", "agent": "claude-code",
                                       "session_id": sid, "folder": folder,
                                       "account": WORK["id"], **more})
    return next(f for f in frames if f["type"] == "result")


def test_a_session_axor_never_saw_resumes_in_a_new_pane_and_its_row_turns_live(
        tmp_path: Path, folder: str) -> None:
    plane, run = Plane(), _Runner()
    host, phone, base = _paired(tmp_path, plane, run=run)
    path = _claude(base, folder, S1, "never seen by Axor")
    assert registry.load(f"claude-code:{S1}") is None
    assert _continue(host, plane, phone, folder)["ok"]
    (argv,) = run.spawned()
    assert argv == ["wezterm", "cli", "spawn", "--cwd", folder, "--", "env",
                    f"CLAUDE_CONFIG_DIR={base}", *kept.claude("--resume", S1)]
    rec = registry.load(f"claude-code:{S1}")
    assert (rec["cwd"], rec["transcript_path"], rec["status"], rec["terminal"]) == (
        folder, str(path), "done", {"WEZTERM_PANE": "12"})
    assert rec["profile_inputs"]["claude_config_dir"] == os.path.normpath(str(base))
    # the phone's row, live in its new pane, of the account it was picked under
    (s,) = host.snapshot()
    assert (s["id"], s["controllable"], s["account"], s["profile"]) == (
        f"claude-code:{S1}", True, WORK["id"], "default")
    # its chat goes out with the next tick: the phone lands in it with its history
    plane.posted.clear()
    host.tick()
    chat = [f for f in phone.read(plane.posted) if f["type"] == "chat"]
    assert [e["text"] for f in chat for e in f["events"]][:2] == ["never seen by Axor", "ok"]
    # its agent runs there now: not resumed twice
    again = _continue(host, plane, phone, folder)
    assert not again["ok"] and "still runs in its wezterm pane" in again["error"]
    assert len(run.spawned()) == 1


def test_one_tap_opens_one_pane_for_a_found_session(tmp_path: Path, folder: str) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, base = _paired(tmp_path, plane, spawner=spawner)
    _claude(base, folder, S1, "x")
    registry_dir = Path(os.environ[registry.ENV_DIR]) / "sessions"
    assert _continue(host, plane, phone, folder)["ok"]
    for p in registry_dir.glob("*.json"):           # as if its record were not made yet
        p.unlink()
    twice = _continue(host, plane, phone, folder)
    assert not twice["ok"] and "being resumed already" in twice["error"]
    assert len(spawner.spawned) == 1


def test_a_found_session_is_refused_as_new_session_refuses(
        tmp_path: Path, folder: str, monkeypatch: pytest.MonkeyPatch) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, base = _paired(tmp_path, plane, spawner=spawner)
    _claude(base, folder, S1, "x")
    _claude(base, folder, S2, "running")
    _write(base / "sessions" / f"{os.getpid()}.json", [{"pid": os.getpid(), "sessionId": S2}])
    running = _continue(host, plane, phone, folder, S2)
    assert not running["ok"] and "close it there first" in running["error"]
    unknown = _continue(host, plane, phone, folder, S3)
    assert not unknown["ok"] and "no such session" in unknown["error"]
    flag = _continue(host, plane, phone, folder, "--dangerously-skip-permissions")
    assert not flag["ok"] and "cannot be resumed" in flag["error"]
    # the home folder is no project folder (Claude Code asks about it every time)
    home = str(Path.home())
    _claude(base, home, S3, "at home")
    at_home = _continue(host, plane, phone, home, S3)
    assert not at_home["ok"] and "not a project folder" in at_home["error"]
    assert spawner.spawned == []
    no_right = _paired(tmp_path, plane, allow_spawn=False)
    refused = _continue(no_right[0], plane, no_right[1], folder)
    assert not refused["ok"] and "may not resume" in refused["error"]


def test_a_session_axor_knows_resumes_from_its_own_record(tmp_path: Path, folder: str) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, base = _paired(tmp_path, plane, spawner=spawner)
    _claude(base, folder, S1, "x")
    registry.adopt("claude-code", S1, cwd=folder, transcript_path="", anchors=None,
                   inputs=profiles.inputs({"HOME": str(Path.home()), "CLAUDE_CONFIG_DIR": str(base)}))
    registry.end("claude-code", S1)
    assert _continue(host, plane, phone, folder)["ok"]
    ((agent, cwd, argv, env),) = spawner.spawned
    assert (cwd, argv, env) == (folder, kept.claude("--resume", S1),
                                {"CLAUDE_CONFIG_DIR": os.path.normpath(str(base))})
    assert registry.load(f"claude-code:{S1}")["status"] == "done"


@pytest.mark.parametrize(("agent", "argv"), [("codex", ["codex", "resume", S1]),
                                              ("qwen-code", ["qwen", "--resume", S1])])
def test_codex_and_qwen_sessions_resume_by_their_own_command(
        tmp_path: Path, folder: str, agent: str, argv: list[str]) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, _ = _paired(tmp_path, plane, spawner=spawner)
    own = Path.home() / (".codex" if agent == "codex" else ".qwen")
    if agent == "codex":
        _rollout(own, S1, folder, "go on")
    else:
        _qwen(own, folder, S1, "go on")
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": agent,
                                         "folder": folder})
    assert [s["title"] for s in frame["sessions"]] == ["go on"]
    frames = _ask(host, plane, phone, {"type": "resume", "agent": agent, "session_id": S1,
                                       "folder": folder})
    assert next(f for f in frames if f["type"] == "result")["ok"]
    assert [(a, c, got) for a, c, got, _ in spawner.spawned] == [(agent, folder, argv)]


def test_a_provider_accounts_session_resumes_with_its_key_sealed_and_its_policy(
        tmp_path: Path, folder: str, host_key: HostKey,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider's account keeps its sessions in the agent's own folder."""
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)

    class _ProviderPlane(Plane):
        policy: dict = {}

        def __call__(self, method: str, path: str, body: dict | None) -> dict:
            if path.endswith("/provider-accounts"):
                return {"accounts": [_account(host_key)]}
            if path == "/v1/coding/policy":
                return self.policy
            if path.endswith("/heartbeat"):
                return {"provider_rev": "r1"}
            return super().__call__(method, path, body)

    plane, spawner = _ProviderPlane(), _Spawner()
    host, phone, _ = _paired(tmp_path, plane, spawner=spawner, host_key=host_key)
    host.heartbeat()
    _claude(Path.home() / ".claude", folder, S1, "on deepseek")
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                         "folder": folder, "account": ACCOUNT_ID})
    assert [s["title"] for s in frame["sessions"]] == ["on deepseek"]
    assert _continue(host, plane, phone, folder, account=ACCOUNT_ID)["ok"]
    ((_, _, argv, env),) = spawner.spawned
    assert argv == kept.claude("--resume", S1) and env[providers.ENV_NAME] == ACCOUNT_ID
    assert KEY not in json.dumps(spawner.spawned)
    assert registry.load(f"claude-code:{S1}")["profile_inputs"]["provider"] == "deepseek"
    plane.policy = {"providers": {"off": [], "regions_off": ["cn"]}}
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001
    for p in (Path(os.environ[registry.ENV_DIR]) / "sessions").glob("*.json"):
        p.unlink()
    host._resuming.clear()  # noqa: SLF001
    refused = _continue(host, plane, phone, folder, account=ACCOUNT_ID)
    assert not refused["ok"] and "China (CN) provider" in refused["error"]
    assert len(spawner.spawned) == 1
    providers.PLANE._policy = (0.0, None)  # noqa: SLF001

