"""This laptop's key and the devices paired with it (``axor-wrap host devices``).

``~/.axor/host/key.json`` and ``~/.axor/host/devices.json``, both 0600 (on
Windows, an ACL that lets this user alone in). What a
device may do is decided here and nowhere else: the plane only relays, and a
right granted in a browser would be a right granted by whoever serves the
page (docs/mobile-app-v0.2.md §8.3).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.remote import e2e, registry
from axor_wrap.windows import IS_WINDOWS, protect, write_private

RIGHTS = ("view", "control")
_LOCK = threading.Lock()
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def printable(label: str) -> str:
    """A label as the device chose it, without control characters: printed
    raw, an escape sequence in it would reach the owner's terminal."""
    return _CONTROL.sub("", label)


class HostKey:
    """The laptop's ECDH key, made on first use."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or registry.base_dir() / "key.json"
        self._key: Any = None

    def private(self) -> Any:  # noqa: ANN401
        if self._key is None:
            try:
                self._key = self._read()
            except FileNotFoundError:
                self._key = self._make()
        return self._key

    def _read(self) -> Any:  # noqa: ANN401
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return e2e.private_from_pem(data["private_pem"])
        except FileNotFoundError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # never a new key in its place: every paired device would be lost
            raise RuntimeError(f"cannot read this laptop's key {self.path}: {exc} — fix it, "
                               "or remove it and pair every device again") from exc

    def _make(self) -> Any:  # noqa: ANN401
        key = e2e.new_private()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tmp-")   # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"private_pem": e2e.private_to_pem(key), "created": time.time()}, f,
                          indent=1)
            protect(tmp)
            # a link, not a replace: it fails when the file exists, so a
            # second process starting at the same time keeps the first one's key
            os.link(tmp, self.path)
        except FileExistsError:
            return self._read()
        finally:
            os.unlink(tmp)
        return key

    def public_b64(self) -> str:
        return e2e.b64e(e2e.public_raw(self.private()))


# A device numbers its commands by the clock, in microseconds. Two sent at
# once (the chat's sync and its history) can reach the machine the other way
# round: the later number first. The earlier one was dropped as a replay, and
# the chat said "the machine sent no history". One up to a minute older than
# the newest is taken, once.
LATE_N = 60_000_000
RECENT_N = 64


@dataclass
class Device:
    id: str
    label: str
    pub: str
    rights: str = "view"
    allow_spawn: bool = False
    kind: str = "browser"
    created: float = field(default_factory=time.time)
    last_n: int = 0
    # the counters taken lately, all of those above ``floor``: one a little
    # older than the newest (two commands sent at once arrive the other way
    # round) is taken once. -1: none kept yet, ``last_n`` is the floor
    recent: list[int] = field(default_factory=list)
    floor: int = -1
    # a team runner's: who it belongs to, as the plane says (axor_wrap.remote.team);
    # "" for a device a person paired here
    person: str = ""

    def may(self, command: str) -> bool:
        if command in ("sync", "history", "screen", "changes", "image"):
            return True
        if command in ("text", "upload", "keys", "answer", "commit", "pr", "git_identity", "branch", "pull",
                       "rename", "delete",
                       # a file of a session's folder, kept on the phone (host.py's _file)
                       "file",
                       # a session's agent itself: allow a refused call once, pause,
                       # resume, stop, a calls limit (host.py's _govern)
                       "allow_once", "hold", "cap",
                       # a changed MCP tool approved (axor_wrap.mcp_pins)
                       "mcp_approve",
                       # the team's policy taken here as signed (agents.signed)
                       "policy_approve"):
            return self.rights == "control"
        if command in ("spawn", "resume", "folder_sessions",  # start an agent here
                       # a swarm's request signed with this laptop's keys (keys.sign_request)
                       "sign_show", "sign"):
            return self.rights == "control" and self.allow_spawn
        return False

    def public(self) -> dict[str, Any]:
        """What the plane may know: no key."""
        return {"id": self.id, "label": self.label, "rights": self.rights,
                "allow_spawn": self.allow_spawn, "kind": self.kind}


class Devices:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or registry.base_dir() / "devices.json"

    def load(self) -> dict[str, Device]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out = {}
        for item in raw.get("devices", []) if isinstance(raw, dict) else []:
            try:
                d = Device(**{k: v for k, v in item.items() if k in Device.__dataclass_fields__})
            except TypeError:
                continue
            if d.rights in RIGHTS:
                out[d.id] = d
        return out

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One change at a time, across threads and processes: the host and
        ``host devices revoke`` both rewrite the file, and a change made in
        between a load and a save would be lost (a revoked device back).
        On Windows a lock on the lock file's first byte (msvcrt), which waits
        up to about ten seconds and then raises OSError."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _LOCK:
            fd = os.open(self.path.with_name(self.path.name + ".lock"),
                         os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if IS_WINDOWS:
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)
                    yield
            finally:
                os.close(fd)

    def save(self, devices: dict[str, Device]) -> None:
        write_private(self.path, {"devices": [asdict(d) for d in devices.values()]})

    def add(self, device: Device) -> None:
        with self._locked():
            all_ = self.load()
            old = all_.get(device.id)
            if old is not None and old.pub == device.pub:
                # paired again with the same key: its old frames stay refused
                device.last_n = max(device.last_n, old.last_n)
            all_[device.id] = device
            self.save(all_)

    def sync_people(self, want: dict[str, Device]) -> None:
        """A team runner's people's devices are exactly ``want`` (by id); one
        a person paired here is left as it is."""
        def same(have: dict[str, Device]) -> bool:
            return {k: (d.pub, d.person, d.label) for k, d in have.items() if d.person} == \
                {k: (d.pub, d.person, d.label) for k, d in want.items()
                 if k not in have or have[k].person}

        if same(self.load()):
            return
        with self._locked():
            all_ = self.load()
            for k in [k for k, d in all_.items() if d.person and k not in want]:
                del all_[k]
            for k, d in want.items():
                old = all_.get(k)
                if old is not None and not old.person:
                    continue
                if old is not None and old.pub == d.pub:
                    d.last_n, d.created = old.last_n, old.created
                all_[k] = d
            self.save(all_)

    def revoke(self, device_id: str) -> bool:
        with self._locked():
            all_ = self.load()
            if all_.pop(device_id, None) is None:
                return False
            self.save(all_)
            return True

    def grant(self, device_id: str, rights: str, allow_spawn: bool | None = None) -> Device:
        if rights not in RIGHTS:
            raise ValueError(f"rights are one of {', '.join(RIGHTS)}")
        with self._locked():
            all_ = self.load()
            d = all_.get(device_id)
            if d is None:
                raise KeyError(device_id)
            d.rights = rights
            if allow_spawn is not None:
                d.allow_spawn = allow_spawn and rights == "control"
            if rights == "view":
                d.allow_spawn = False
            self.save(all_)
            return d

    def lower(self, device_id: str, rights: str, allow_spawn: bool) -> Device | None:
        """Take rights away, never add: what a paired device may ask for
        (host.py's ``rights`` command), so a plane that forged one could only
        take them. ``none`` unpairs. The device as it is now, or None."""
        if rights not in (*RIGHTS, "none"):
            raise ValueError(f"rights are one of {', '.join(RIGHTS)}, none")
        with self._locked():
            all_ = self.load()
            d = all_.get(device_id)
            if d is None:
                raise KeyError(device_id)
            if rights == "none":
                del all_[device_id]
                self.save(all_)
                return None
            spawn = allow_spawn and rights == "control"
            if RIGHTS.index(rights) > RIGHTS.index(d.rights) or (spawn and not d.allow_spawn):
                raise PermissionError("raising a device's rights is done on the laptop")
            d.rights, d.allow_spawn = rights, spawn
            self.save(all_)
            return d

    def accept_counter(self, device_id: str, n: int) -> bool:
        """Whether ``n`` is new for this device; remembered on disk, so an
        old command replayed after a restart is refused too."""
        with self._locked():
            all_ = self.load()
            d = all_.get(device_id)
            if d is None:
                return False
            floor = d.last_n if d.floor < 0 else d.floor
            if n <= floor or n in d.recent or n <= d.last_n - LATE_N:
                return False
            d.last_n = max(d.last_n, n)
            d.recent = sorted([*d.recent, n])
            while len(d.recent) > RECENT_N:
                floor = d.recent.pop(0)
            d.floor = floor
            self.save(all_)
            return True
