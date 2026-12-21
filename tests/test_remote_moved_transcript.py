"""A Claude Code session that went on in another conversation's file.

`/resume` inside a running Claude Code session (2.1.337, checked in a
throwaway HOME against a local fake API) ends the session it started as —
SessionEnd with reason "resume", its transcript never written if nothing was
asked in it yet — and goes on in the picked conversation: SessionStart
(source "resume") and every later hook name that conversation's id and file.
The lines it appends there keep the conversation's ``sessionId`` and carry
the process's first id as ``session_id``. ``claude --resume`` takes a file's
own name; the first id it refuses ("No conversation found").

So the first id's record is an ended row with no chat that would resume
nothing: its chat is read in the file that holds its run, it resumes by that
file's id, and while that conversation has a row of its own it shows none.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from axor_wrap.agents.events import parse_event
from axor_wrap.remote import past, registry
from axor_wrap.remote.host import HOLDER_S
from tests import kept
from tests.test_remote_e2e import Plane
from tests.test_remote_folder_sessions import (  # noqa: F401 - fixtures
    WORK,
    _ask,
    _claude_lines,
    _dirs,
    _paired,
    _write,
)
from tests.test_remote_resume import _posix, _Runner, _Spawner  # noqa: F401 - fixture

A = "78823676-5d1c-4c4e-9a0e-0c5b8c0f2b11"      # the conversation picked in /resume
B = "2240c31f-8e2a-4f7e-a0a5-3f0e5d1b9c22"      # the id the session started as
C = "5b0c7e3a-1f40-4d8e-b6f2-9a7c1e2d4f33"


@pytest.fixture
def folder(tmp_path: Path) -> str:
    path = tmp_path / "work" / "spreadsimple"
    path.mkdir(parents=True)
    return str(path)


def _run_lines(conversation: str, run: str, cwd: str, prompt: str) -> list[dict]:
    """What a run appends to the conversation it resumed: the conversation's
    ``sessionId`` on every line, the run's id as ``session_id`` on its
    assistant and system lines."""
    common = {"isSidechain": False, "userType": "external", "entrypoint": "cli", "cwd": cwd,
              "sessionId": conversation, "version": "2.1.337", "gitBranch": "main"}
    return [
        {"parentUuid": "r1", **common, "type": "user", "uuid": "u2",
         "timestamp": "2026-12-08T09:00:00.000Z", "message": {"role": "user", "content": prompt}},
        {"parentUuid": "u2", **common, "session_id": run, "type": "assistant", "uuid": "r2",
         "timestamp": "2026-12-08T09:00:01.000Z",
         "message": {"id": "msg_2", "type": "message", "role": "assistant",
                     "model": "claude-opus-5-5", "content": [{"type": "text", "text": "done"}]}},
        {"parentUuid": "r2", **common, "session_id": run, "type": "system", "uuid": "y2",
         "subtype": "turn_duration", "timestamp": "2026-12-08T09:00:01.100Z"},
        {"type": "last-prompt", "lastPrompt": prompt, "leafUuid": "r2", "sessionId": conversation},
    ]


def _hook(name: str, sid: str, base: Path, folder: str, **more: str) -> None:
    project = base / "projects" / past.claude_name(folder)
    env = {"HOME": str(Path.home()), "CLAUDE_CONFIG_DIR": str(base), "WEZTERM_PANE": "7",
           "TERM_PROGRAM": "WezTerm"}
    registry.record(parse_event("claude-code", {
        "hook_event_name": name, "session_id": sid, "cwd": folder,
        "transcript_path": str(project / f"{sid}.jsonl"), **more}), env)


def _resumed_inside(base: Path, folder: str, *, own_rows: bool = True) -> Path:
    """`claude` opened in the folder, then `/resume` to A, one prompt: as
    Claude Code 2.1.337 reports it to its hooks and writes it to disk.
    ``own_rows``: A's hooks were recorded (else only B's record is left)."""
    path = _write(base / "projects" / past.claude_name(folder) / f"{A}.jsonl",
                  _claude_lines(A, folder, "the first question"), time.time() - 3600)
    _hook("SessionStart", B, base, folder, source="startup")
    _hook("SessionEnd", B, base, folder, reason="resume")
    if own_rows:
        _hook("SessionStart", A, base, folder, source="resume")
        _hook("UserPromptSubmit", A, base, folder)
        _hook("Stop", A, base, folder)
    with open(path, "a", encoding="utf-8") as f:
        for line in _run_lines(A, B, folder, "after the resume"):
            f.write(json.dumps(line, separators=(",", ":")) + "\n")
    return path


# ── where the run is ─────────────────────────────────────────────────────────
def test_the_file_that_names_a_run_holds_it(tmp_path: Path, folder: str) -> None:
    base, now = tmp_path / "cfg", time.time()
    project = base / "projects" / past.claude_name(folder)
    held = _write(project / f"{A}.jsonl", _claude_lines(A, folder, "q")
                  + _run_lines(A, B, folder, "after"), now)
    _write(project / f"{C}.jsonl", _claude_lines(C, folder, "another, newer"), now + 5)
    missing = str(project / f"{B}.jsonl")
    assert past.claude_holder(missing, B, now - 1) == held
    # one written before the run started is not where it went on
    assert past.claude_holder(missing, B, now + 1) is None
    # its own transcript there: nothing to look for
    _write(project / f"{B}.jsonl", _claude_lines(B, folder, "asked first"), now)
    assert past.claude_holder(missing, B, now - 1) is None
    # an id no file names; one that is no id
    assert past.claude_holder(str(project / f"{C[::-1]}.jsonl"), C[::-1], now - 1) is None
    assert past.claude_holder(str(project / "x.jsonl"), '"', now - 1) is None


def test_a_run_is_found_far_from_a_big_files_end_and_across_a_chunks_edge(
        tmp_path: Path, folder: str, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "cfg" / "projects" / past.claude_name(folder)
    line = json.dumps(_run_lines(A, B, folder, "x")[1], separators=(",", ":")).encode()
    at = 1000 + line.index(f'"session_id":"{B}"'.encode())
    project.mkdir(parents=True)
    held = project / f"{A}.jsonl"
    chunk = 4096
    monkeypatch.setattr(past, "HOLDER_CHUNK", chunk)
    # the name cut by a chunk's edge (5 bytes into it), 3 chunks before the end
    size = at + 3 * chunk + 5
    body = b"x" * 1000 + line + b"\n"
    held.write_bytes(body + b"y" * (size - len(body)))
    assert (size - 3 * chunk) - at == 5
    assert past.claude_holder(str(project / f"{B}.jsonl"), B, 0) == held
    # past what is searched: not found
    monkeypatch.setattr(past, "HOLDER_READ", 2 * chunk)
    assert past.claude_holder(str(project / f"{B}.jsonl"), B, 0) is None


# ── on the phone ─────────────────────────────────────────────────────────────
def test_a_session_resumed_inside_is_one_row_the_conversations(
        tmp_path: Path, folder: str) -> None:
    plane = Plane()
    host, _, base = _paired(tmp_path, plane)
    _resumed_inside(base, folder)
    assert {r["session_id"]: r["status"] for r in registry.load_all()} == {
        A: "done", B: "ended"}
    (row,) = host.snapshot()
    assert (row["id"], row["session_id"], row["status"]) == (f"claude-code:{A}", A, "done")
    # what was found is kept: the file is not looked for again
    assert registry.load(f"claude-code:{B}")["resume_id"] == A


def test_its_only_row_reads_the_conversation_and_resumes_it(
        tmp_path: Path, folder: str) -> None:
    plane, run = Plane(), _Runner()
    host, phone, base = _paired(tmp_path, plane, run=run)
    path = _resumed_inside(base, folder, own_rows=False)
    (row,) = host.snapshot()
    assert (row["id"], row["session_id"], row["status"]) == (f"claude-code:{B}", A, "ended")
    rec = registry.load(f"claude-code:{B}")
    assert (rec["transcript_path"], rec["resume_id"]) == (str(path), A)
    # its chat: the whole conversation it went on in
    (chat,) = host._history(f"claude-code:{B}")  # noqa: SLF001 - what a phone that opens it gets
    assert [e["text"] for e in chat["events"]] == [
        "the first question", "ok", "after the resume", "done"]
    frames = _ask(host, plane, phone, {"type": "resume", "session": f"claude-code:{B}"})
    assert next(f for f in frames if f["type"] == "result")["ok"]
    (argv,) = run.spawned()
    assert argv[-5:] == kept.claude("--resume", A)
    # the conversation's own record from now on, live in the new pane; no row for B
    own = registry.load(f"claude-code:{A}")
    assert (own["transcript_path"], own["terminal"], own["cwd"]) == (
        str(path), {"WEZTERM_PANE": "12"}, folder)
    (row,) = host.snapshot()
    assert (row["id"], row["controllable"]) == (f"claude-code:{A}", True)


def test_its_conversation_is_resumed_from_its_own_record_when_there_is_one(
        tmp_path: Path, folder: str) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, base = _paired(tmp_path, plane, spawner=spawner)
    _resumed_inside(base, folder)
    _hook("SessionEnd", A, base, folder, reason="prompt_input_exit")
    host.snapshot()
    frames = _ask(host, plane, phone, {"type": "resume", "session": f"claude-code:{B}"})
    assert next(f for f in frames if f["type"] == "result")["ok"]
    assert [argv for _, _, argv, _ in spawner.spawned] == [kept.claude("--resume", A)]
    assert registry.load(f"claude-code:{A}")["status"] == "done"


def test_its_conversation_running_elsewhere_is_not_resumed(
        tmp_path: Path, folder: str) -> None:
    plane, spawner = Plane(), _Spawner()
    host, phone, base = _paired(tmp_path, plane, spawner=spawner)
    _resumed_inside(base, folder, own_rows=False)
    _write(base / "sessions" / f"{os.getpid()}.json", [{"pid": os.getpid(), "sessionId": A}])
    host.snapshot()
    frames = _ask(host, plane, phone, {"type": "resume", "session": f"claude-code:{B}"})
    result = next(f for f in frames if f["type"] == "result")
    assert not result["ok"] and "close it there first" in result["error"]
    assert spawner.spawned == []


@pytest.mark.parametrize("own_rows", [True, False])
def test_continue_in_this_folder_lists_the_conversation_once_by_the_id_that_resumes(
        tmp_path: Path, folder: str, own_rows: bool) -> None:
    plane = Plane()
    host, phone, base = _paired(tmp_path, plane)
    _resumed_inside(base, folder, own_rows=own_rows)
    host.snapshot()
    (frame,) = _ask(host, plane, phone, {"type": "folder_sessions", "agent": "claude-code",
                                         "folder": folder, "account": WORK["id"]})
    # the row that stands for it: its own, else the one that went on in it
    assert [(s["session_id"], s["session"]) for s in frame["sessions"]] == [
        (A, f"claude-code:{A if own_rows else B}")]


def test_a_session_with_nothing_written_yet_stays_itself(
        tmp_path: Path, folder: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opened and quit with nothing asked, or not asked anything yet: no file
    names it, so it is looked for again only every HOLDER_S."""
    clock = [time.time()]
    plane = Plane()
    host, _, base = _paired(tmp_path, plane, clock=lambda: clock[0])
    _write(base / "projects" / past.claude_name(folder) / f"{A}.jsonl",
           _claude_lines(A, folder, "q"))
    _hook("SessionStart", B, base, folder, source="startup")
    (row,) = [r for r in host.snapshot() if r["session_id"] == B]
    assert row["status"] == "done"
    _hook("SessionEnd", B, base, folder, reason="prompt_input_exit")
    looked: list[str] = []
    real = past.claude_holder

    def spy(path: str, sid: str, since: float) -> Path | None:
        looked.append(sid)
        return real(path, sid, since)

    monkeypatch.setattr(past, "claude_holder", spy)
    host.snapshot()
    host.snapshot()
    clock[0] += HOLDER_S + 1
    rows = host.snapshot()
    assert looked == [B, B]
    assert [(r["session_id"], r["status"]) for r in rows] == [(B, "ended")]
    assert "resume_id" not in registry.load(f"claude-code:{B}")
