"""Pictures in a session's chat, on the phone: one pasted into the agent is
an event that says its kind and size, and the phone asks for the picture
itself, a piece at a time; a file sent with a message is served from the
uploads folder only."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from axor_wrap.agents.events import parse_event
from axor_wrap.remote import host as host_mod
from axor_wrap.remote import registry, transcript, uploads
from tests.test_remote_resume import VSCODE, _host, _Plane  # noqa: F401 - fixtures there

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40


def _transcript(tmp_path: Path) -> Path:
    t = tmp_path / "s1.jsonl"
    t.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "uuid": "u1", "timestamp": "2026-12-11T10:00:00Z", "cwd": "/home/ada/api",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "what is wrong here"},
             {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                          "data": base64.b64encode(PNG).decode()}}]}},
    ]) + "\n")
    return t


def test_a_pasted_picture_is_an_event_with_its_kind_and_size_not_its_bytes(tmp_path: Path) -> None:
    line = json.loads(_transcript(tmp_path).read_text())
    events = transcript.claude_events(line)
    assert [e["role"] for e in events] == ["user", "user"]
    assert events[1]["image"] == {"type": "image/png", "size": len(PNG)}
    assert "data" not in json.dumps(events)


def test_the_phone_takes_it_a_piece_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t = _transcript(tmp_path)
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": "/home/ada/api", "transcript_path": str(t)}),
                    VSCODE)
    monkeypatch.setattr(host_mod, "IMAGE_PIECE", 4000)
    host = _host(_Plane())
    host.snapshot()
    got, offset = b"", 0
    while offset < len(PNG):
        piece = host._image({"session": "claude-code:s1", "event": "u1:1", "offset": offset})["image"]
        assert piece["type"] == "image/png" and piece["size"] == len(PNG)
        data = base64.b64decode(piece["data"])
        got, offset = got + data, offset + len(data)
    assert got == PNG
    with pytest.raises(ValueError, match="not on this machine"):
        host._image({"session": "claude-code:s1", "event": "u1:0"})        # the text block


def test_a_file_sent_with_a_message_only_from_the_uploads_folder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uploads, "root", lambda: tmp_path / "uploads")
    shot = tmp_path / "uploads" / "claude-code_s1" / "shot.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(PNG)
    assert uploads.image(str(shot)) == ("image/png", PNG)
    (tmp_path / "secret.png").write_bytes(PNG)
    assert uploads.image(str(tmp_path / "secret.png")) is None                     # outside it
    assert uploads.image(str(shot.parent / ".." / ".." / "secret.png")) is None
    (shot.parent / "notes.txt").write_text("x")
    assert uploads.image(str(shot.parent / "notes.txt")) is None                   # not a picture


def test_a_file_of_the_session_folder_downloads_a_piece_at_a_time_and_nothing_else(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "api"
    (work / "out").mkdir(parents=True)
    report = bytes(range(256)) * 50
    (work / "out" / "report.pdf").write_bytes(report)
    (work / ".env").write_text("TOKEN=x")
    (tmp_path / "elsewhere.txt").write_text("x")
    t = _transcript(tmp_path)
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": str(work), "transcript_path": str(t)}),
                    VSCODE)
    monkeypatch.setattr(host_mod, "IMAGE_PIECE", 4000)
    host = _host(_Plane())
    host.snapshot()
    for path in ("out/report.pdf", str(work / "out" / "report.pdf")):    # as the chat names it
        got, offset = b"", 0
        while offset < len(report):
            piece = host._file({"session": "claude-code:s1", "path": path, "offset": offset})["file"]
            assert piece["name"] == "report.pdf" and piece["type"] == "application/pdf"
            data = base64.b64decode(piece["data"])
            got, offset = got + data, offset + len(data)
        assert got == report
    with pytest.raises(ValueError, match="session's folder"):
        host._file({"session": "claude-code:s1", "path": "../elsewhere.txt"})
    with pytest.raises(ValueError, match="session's folder"):
        host._file({"session": "claude-code:s1", "path": str(tmp_path / "elsewhere.txt")})
    with pytest.raises(ValueError, match="secrets"):
        host._file({"session": "claude-code:s1", "path": ".env"})
    with pytest.raises(ValueError, match="no such file"):
        host._file({"session": "claude-code:s1", "path": "out"})


def test_only_a_device_that_drives_the_laptop_takes_its_files() -> None:
    from axor_wrap.remote.devices import Device
    assert Device("d", "phone", "k", rights="control").may("file")
    assert not Device("d", "phone", "k", rights="view").may("file")


def test_a_file_its_agent_sent_downloads_from_wherever_it_lies(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, docs = tmp_path / "app", tmp_path / "Documents" / "out"
    work.mkdir()
    docs.mkdir(parents=True)
    resume = bytes(range(256)) * 20
    (docs / "resume.pdf").write_bytes(resume)
    (docs / "other.pdf").write_bytes(resume)
    (docs / ".env").write_text("TOKEN=x")
    t = tmp_path / "s1.jsonl"
    t.write_text(json.dumps(
        {"type": "assistant", "uuid": "a1", "timestamp": "2026-12-21T12:31:00Z",
         "message": {"role": "assistant", "content": [
             {"type": "tool_use", "id": "t1", "name": "SendUserFile",
              "input": {"files": [str(docs / "resume.pdf"), str(docs / ".env")],
                        "caption": "the resume", "display": "attach"}}]}}) + "\n")
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s1",
                                                "cwd": str(work), "transcript_path": str(t)}),
                    VSCODE)
    host = _host(_Plane())
    host.snapshot()
    piece = host._file({"session": "claude-code:s1", "path": str(docs / "resume.pdf")})["file"]
    assert piece["name"] == "resume.pdf" and base64.b64decode(piece["data"]) == resume
    with pytest.raises(ValueError, match="one its agent sent you"):
        host._file({"session": "claude-code:s1", "path": str(docs / "other.pdf")})   # not sent
    with pytest.raises(ValueError, match="secrets"):
        host._file({"session": "claude-code:s1", "path": str(docs / ".env")})        # sent, a secret
    # the chat names the file it sent
    (event,) = transcript.claude_events(json.loads(t.read_text()))
    assert event["text"] == f"SendUserFile: {docs / 'resume.pdf'} {docs / '.env'}"
