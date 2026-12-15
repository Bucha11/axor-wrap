"""Files attached on the phone: sealed pieces, checked like typed text, saved
privately on the laptop, and their paths typed after the message."""
from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.remote import uploads  # noqa: E402
from axor_wrap.remote.devices import Device, Devices  # noqa: E402
from tests.test_remote_e2e import Phone, Plane, Runner, _dirs, _host, _session  # noqa: E402,F401

SID = "claude-code:s1"


def _paired(tmp_path: Path, rights: str = "control") -> tuple:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=rights))
    host.snapshot()
    return host, plane, run, phone


def _ask(host, plane: Plane, phone: Phone, command: dict) -> dict:
    plane.posted.clear()
    plane.commands = [phone.send(command)]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    return result


def _upload(host, plane, phone, uid: str, name: str, data: bytes, piece: int = 4) -> dict:
    result: dict = {}
    for off in range(0, max(len(data), 1), piece):
        result = _ask(host, plane, phone, {
            "type": "upload", "session": SID, "id": f"c-{uid}-{off}", "upload": uid, "name": name,
            "size": len(data), "offset": off,
            "data": base64.b64encode(data[off:off + piece]).decode()})
        if not result["ok"]:
            break
    return result


def _typed(run: Runner) -> list[str]:
    return [c[-1] for c in run.calls if c[2] == "send-text" and "--no-paste" not in c]


def test_a_photo_lands_privately_and_its_path_follows_the_message(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path)
    assert _upload(host, plane, phone, "u-00000001", "IMG 0001.jpeg", b"\xff\xd8 a photo")["ok"]
    assert _upload(host, plane, phone, "u-00000002", "notes.txt", b"hello")["ok"]
    assert not _typed(run)                     # nothing typed until the message itself

    done = _ask(host, plane, phone, {"type": "text", "session": SID, "text": "what is this?",
                                     "submit": True, "files": ["u-00000001", "u-00000002"]})
    folder = (tmp_path / ".axor" / "uploads" / "claude-code_s1").resolve()
    photo, notes = folder / "IMG_0001.jpeg", folder / "notes.txt"
    assert done["ok"] and done["typed"] == f"what is this?\n\nAttached files:\n{photo}\n{notes}"
    assert _typed(run) == [done["typed"]]      # what the agent got is what the phone is told
    assert photo.read_bytes() == b"\xff\xd8 a photo" and notes.read_bytes() == b"hello"
    assert "a photo" not in str(plane.posted)  # the plane saw only sealed frames
    if sys.platform != "win32":
        assert photo.stat().st_mode & 0o777 == 0o600
        assert folder.stat().st_mode & 0o777 == 0o700


def test_a_message_with_files_waits_for_its_paste_before_enter(tmp_path: Path) -> None:
    from axor_wrap.remote import host as host_mod
    host, plane, run, phone = _paired(tmp_path)
    host._sleep = lambda s: run.calls.append(("", "", "sleep", s))  # noqa: SLF001
    _upload(host, plane, phone, "u-00000001", "a.png", b"png")
    assert _ask(host, plane, phone, {"type": "text", "session": SID, "text": "look",
                                     "submit": True, "files": ["u-00000001"]})["ok"]
    sent = [c[2] if c[2] == "sleep" else ("enter" if "--no-paste" in c else "text")
            for c in run.calls if c[2] in ("send-text", "sleep")]
    assert sent[-3:] == ["text", "sleep", "enter"]
    assert run.calls[-2][-1] == host_mod.FILES_SETTLE_S
    # a message of words alone goes at once
    run.calls.clear()
    assert _ask(host, plane, phone, {"type": "text", "session": SID, "text": "go",
                                     "submit": True})["ok"]
    assert all(c[2] != "sleep" for c in run.calls)


def test_the_same_name_again_never_overwrites(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path)
    for i, uid in enumerate(("u-00000001", "u-00000002")):
        _upload(host, plane, phone, uid, "a.png", bytes([i]))
    done = _ask(host, plane, phone, {"type": "text", "session": SID, "text": "", "submit": True,
                                     "files": ["u-00000001", "u-00000002"]})
    first, second = done["typed"].splitlines()[1:]
    assert done["typed"].startswith("Attached files:\n")     # never paths alone
    assert Path(first).name == "a.png" and Path(second).name == "a-2.png"
    assert Path(first).read_bytes() == b"\x00" and Path(second).read_bytes() == b"\x01"


@pytest.mark.parametrize("name, safe", [
    ("../../.ssh/authorized_keys", "authorized_keys"),
    ("..\\..\\evil.bat", "evil.bat"),
    ("..", "file"),
    (".bashrc", "bashrc"),
    ("CON.txt", "_CON.txt"),
    ("a b\x00c\n.pdf", "a_b_c_.pdf"),
    ("x" * 300 + ".png", "x" * 96 + ".png"),
])
def test_a_name_is_one_plain_name(name: str, safe: str) -> None:
    assert uploads.safe_name(name) == safe


def test_a_watching_device_cannot_upload(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path, rights="view")
    result = _upload(host, plane, phone, "u-00000001", "a.png", b"data")
    assert not result["ok"] and "may not upload" in result["error"]
    assert not (tmp_path / ".axor" / "uploads").exists()


def test_a_replayed_piece_does_nothing(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path)
    frame = phone.send({"type": "upload", "session": SID, "upload": "u-00000001", "name": "a.txt",
                        "size": 8, "offset": 0, "data": base64.b64encode(b"abcd").decode()})
    plane.commands = [frame]
    host.poll_inbox()
    plane.posted.clear()
    plane.commands = [frame]                   # the plane plays it again
    assert host.poll_inbox() == []
    assert not plane.posted


def test_too_large_out_of_order_or_unfinished_is_refused_in_words(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path)
    big = _ask(host, plane, phone, {"type": "upload", "session": SID, "upload": "u-00000001",
                                    "name": "a.bin", "size": uploads.MAX_FILE + 1, "offset": 0,
                                    "data": ""})
    assert not big["ok"] and big["error"] == "too large — 20 MB at most"
    _ask(host, plane, phone, {"type": "upload", "session": SID, "upload": "u-00000002",
                              "name": "a.bin", "size": 8, "offset": 0,
                              "data": base64.b64encode(b"abcd").decode()})
    skipped = _ask(host, plane, phone, {"type": "upload", "session": SID, "upload": "u-00000002",
                                        "name": "a.bin", "size": 8, "offset": 6,
                                        "data": base64.b64encode(b"ab").decode()})
    assert not skipped["ok"] and "out of order" in skipped["error"]
    text = _ask(host, plane, phone, {"type": "text", "session": SID, "text": "look",
                                     "submit": True, "files": ["u-00000002"]})
    assert not text["ok"] and "send it again" in text["error"]
    assert not _typed(run)


def test_old_uploads_go_when_the_next_one_starts(tmp_path: Path) -> None:
    host, plane, run, phone = _paired(tmp_path)
    _upload(host, plane, phone, "u-00000001", "old.txt", b"old")
    host.uploads.take(SID, ["u-00000001"])
    folder = tmp_path / ".axor" / "uploads" / "claude-code_s1"
    stale = os.path.getmtime(folder / "old.txt") - uploads.KEEP_S - 1
    os.utime(folder / "old.txt", (stale, stale))
    _upload(host, plane, phone, "u-00000002", "new.txt", b"new")
    assert sorted(p.name for p in folder.iterdir()) == ["new.txt"]


def test_a_message_sent_again_with_its_id_is_typed_once(tmp_path: Path) -> None:
    """The phone's retry of a message that went through (its answer lost while
    the plane restarted) carries the same id: typed once, said as done."""
    host, plane, run, phone = _paired(tmp_path)
    msg = {"type": "text", "session": SID, "text": "revert later?", "submit": True, "mid": "k-1"}
    assert _ask(host, plane, phone, msg)["ok"]
    typed = sum(c[2] == "send-text" and "--no-paste" not in c for c in run.calls)
    again = _ask(host, plane, phone, msg)
    assert again["ok"] and again.get("again") is True
    assert sum(c[2] == "send-text" and "--no-paste" not in c for c in run.calls) == typed
    # another message, or one with no id, is typed as before
    assert _ask(host, plane, phone, {**msg, "mid": "k-2"})["ok"]
    assert sum(c[2] == "send-text" and "--no-paste" not in c for c in run.calls) == typed + 1
