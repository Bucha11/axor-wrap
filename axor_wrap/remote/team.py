"""A team runner's people: whoever the workspace lets use its runners chats
with the agents on one, with nothing to pair.

A runner is the team's machine, and the plane already decides who runs work
on it (the workspace's ``runners`` permission). So it says whose devices may
chat, in its answer to each heartbeat: added here, and gone as soon as it no
longer names them. Only on a machine that was connected as a runner: a
person's laptop takes no device from the plane's word, ever — there a person
pairs each one (axor_wrap.remote.host).

People share a runner's sessions, so a message says who wrote it: the
transcript does not, and this keeps it beside the devices (``authors.json``:
a hash of the message, never its text).
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any

from axor_wrap import machine
from axor_wrap.remote import devices as devices_mod
from axor_wrap.remote import e2e, registry

MAX_DEVICES = 500
AUTHORS_KEPT = 3000
_DEVICE_ID = re.compile(r"d-[0-9a-f]{16}")


def take(answer: Any, devices: devices_mod.Devices | None = None) -> None:  # noqa: ANN401 - the plane's JSON
    """The devices the plane names for this runner, from a heartbeat's answer:
    those and no others. On a laptop, none."""
    named = answer.get("chat_devices") if isinstance(answer, dict) else None
    if not machine.load().get("runner") or not isinstance(named, list):
        named = []
    want: dict[str, devices_mod.Device] = {}
    for d in named[:MAX_DEVICES]:
        if not isinstance(d, dict) or not _DEVICE_ID.fullmatch(str(d.get("id") or "")):
            continue
        try:
            e2e.public_from_b64(d.get("pub") or "")
        except (e2e.E2EError, ValueError, TypeError):
            continue
        want[d["id"]] = devices_mod.Device(
            id=d["id"], pub=d["pub"], rights="control", allow_spawn=True,
            label=devices_mod.printable(str(d.get("label") or ""))[:60] or "a device",
            person=devices_mod.printable(str(d.get("person") or ""))[:200] or "a teammate")
    (devices or devices_mod.Devices()).sync_people(want)


def _mark(session: str, text: str) -> str:
    return hashlib.sha256(f"{session}|{' '.join(text.split())}".encode()).hexdigest()[:24]


class Authors:
    """Who wrote a message of a runner's session."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or registry.base_dir() / "authors.json"
        self._lock = threading.Lock()
        try:
            held = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = {}
        self._held: dict[str, str] = held if isinstance(held, dict) else {}

    def wrote(self, session: str, text: str, person: str) -> None:
        """``session`` is "" for a new session's first words: it has no id yet."""
        if not text.strip():
            return
        with self._lock:
            key = _mark(session, text)
            self._held.pop(key, None)
            self._held[key] = person
            while len(self._held) > AUTHORS_KEPT:
                del self._held[next(iter(self._held))]
            devices_mod._write_private(self.path, self._held)  # noqa: SLF001

    def sign(self, session: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The same events, each message a known person wrote with ``by``."""
        if not self._held:
            return events
        out = []
        for e in events:
            by = None
            if e.get("role") == "user":
                text = str(e.get("text") or "")
                with self._lock:
                    by = self._held.get(_mark(session, text)) or self._held.get(_mark("", text))
            out.append({**e, "by": by} if by else e)
        return out
