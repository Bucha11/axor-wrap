"""Files a paired device attaches to a message (sealed ``upload`` commands).

The phone sends each file in pieces (``{type: "upload", session, upload,
name, size, offset, data}``, ``data`` base64), one at a time, each answered
before the next; then the message itself as ``text`` with ``files: [upload
ids]``. The pieces land in ``~/.axor/uploads/<session>/`` — outside every
repository, the folder 0700 and each file 0600 (on Windows, an ACL that lets
this user alone in) — under the file's own name made safe, never over another
file. The message the agent gets ends with the files' absolute paths, one a
line, as this machine names them: the agent reads a file (an image too) by
its path. Files older than KEEP_S go when the next upload starts.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axor_wrap.windows import protect

MAX_FILE = 20 * 1024 * 1024      # one file: the phone refuses a bigger one before sending
MAX_PIECE = 512 * 1024           # one piece, decoded (the phone sends 384 KiB)
MAX_FILES = 10                   # files one message names
KEEP_S = 7 * 24 * 3600.0         # an upload kept this long, then removed
PART_S = 3600.0                  # a file that never arrived whole, removed after this
HEAD = "Attached files:"
_UPLOAD = re.compile(r"[A-Za-z0-9_-]{8,64}")
_UNSAFE = re.compile(r"[^\w.-]+")
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$")   # Windows device names
NAME_MAX = 100


def root() -> Path:
    return Path.home() / ".axor" / "uploads"


_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic"}


def image(path: str) -> tuple[str, bytes] | None:
    """A picture sent with a message, by the path typed after it: only a file
    under the uploads folder, of a picture's kind; (its type, its bytes)."""
    try:
        p = Path(path).resolve()
        p.relative_to(root().resolve())
    except (OSError, ValueError):
        return None
    kind = _IMAGE_TYPES.get(p.suffix.lower())
    if kind is None or not p.is_file():
        return None
    try:
        return kind, p.read_bytes()
    except OSError:
        return None


def save(session: str, name: str, data: bytes) -> Path:
    """A whole file for one session (a picture of a pair's note)."""
    ups = Uploads()
    ups.sweep()
    d = ups._dir(session)
    part = d / f".{os.urandom(8).hex()}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return ups._place(part, safe_name(name))


def safe_name(name: str) -> str:
    """A file name the phone gave, as one plain name: no folders, no `..`,
    nothing but letters, digits, `_`, `-` and `.`; no space either, so a
    path stays one word in the message."""
    base = re.split(r"[\\/]", name)[-1]
    base = _UNSAFE.sub("_", base).strip("._") or "file"
    if _RESERVED.match(base):
        base = f"_{base}"
    if len(base) > NAME_MAX:
        stem, dot, ext = base.rpartition(".")
        ext = ext[:16] if dot and stem else ""
        base = f"{base[:NAME_MAX - len(ext) - 1]}.{ext}" if ext else base[:NAME_MAX]
    return base


def typed(text: str, paths: Sequence[Path]) -> str:
    """The message as the agent gets it: the person's text, then the paths.
    Never paths alone: a paste of nothing but image paths is turned into
    images by Claude Code, and its transcript would no longer read as what
    was typed."""
    lines = "\n".join(str(p) for p in paths)
    head = text.strip()
    return f"{head}\n\n{HEAD}\n{lines}" if head else f"{HEAD}\n{lines}"


@dataclass
class _Upload:
    session: str
    part: Path
    name: str
    size: int
    at: float
    got: int = 0
    done: Path | None = None


class Uploads:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._items: dict[str, _Upload] = {}

    def _dir(self, session: str) -> Path:
        top = root()
        if not top.is_dir():
            top.mkdir(parents=True, exist_ok=True, mode=0o700)
            protect(top)
        d = top / (_UNSAFE.sub("_", session).strip("._") or "session")
        d.mkdir(exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(d, 0o700)
        return d

    def piece(self, session: str, command: dict[str, Any]) -> None:
        """Write one piece; the last one makes the file. Raises ValueError,
        in words for the phone."""
        uid = str(command.get("upload") or "")
        if not _UPLOAD.fullmatch(uid):
            raise ValueError("an upload names itself with a short id")
        size, offset = command.get("size"), command.get("offset")
        if not isinstance(size, int) or not isinstance(offset, int) or size < 0 or offset < 0:
            raise ValueError("an upload says its size and where the piece goes")
        if size > MAX_FILE:
            raise ValueError(f"too large — {MAX_FILE // (1024 * 1024)} MB at most")
        try:
            data = base64.b64decode(str(command.get("data") or ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("a piece of the file did not read as base64") from exc
        if len(data) > MAX_PIECE:
            raise ValueError("a piece of the file is too large")
        try:
            self._write(session, uid, str(command.get("name") or ""), size, offset, data)
        except OSError as exc:
            raise ValueError(f"the laptop could not save the file: {exc.strerror or exc}") from exc

    def _write(self, session: str, uid: str, name: str, size: int, offset: int,
               data: bytes) -> None:
        up = self._items.get(uid)
        if offset == 0:
            if up is not None and up.done is None:
                with contextlib.suppress(OSError):
                    up.part.unlink()
            self.sweep()
            d = self._dir(session)
            up = self._items[uid] = _Upload(session, d / f".{uid}.part", safe_name(name), size,
                                           self._clock())
        elif up is None or up.session != session or up.done is not None or offset != up.got \
                or size != up.size:
            raise ValueError("a piece came out of order — send the file again")
        if up.got + len(data) > up.size:
            raise ValueError("the file is longer than it said")
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0) \
            | (os.O_TRUNC if offset == 0 else os.O_APPEND)
        fd = os.open(up.part, flags, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        up.got += len(data)
        if up.got == up.size:
            up.done = self._place(up.part, up.name)

    @staticmethod
    def _place(part: Path, name: str) -> Path:
        """The file under its name; `name-2.ext`, `name-3.ext`, … when that is taken."""
        stem, dot, ext = name.rpartition(".")
        if not (dot and stem):
            stem, ext = name, ""
        n = 1
        while True:
            target = part.parent / (name if n == 1 else f"{stem}-{n}{'.' + ext if ext else ''}")
            if not target.exists():
                part.rename(target)
                return target.resolve()
            n += 1

    def take(self, session: str, uids: Sequence[Any]) -> list[Path]:
        """The files a message names, each whole and of this session."""
        if not isinstance(uids, list) or len(uids) > MAX_FILES:
            raise ValueError(f"a message names at most {MAX_FILES} files")
        paths = []
        for uid in uids:
            up = self._items.get(str(uid))
            if up is None or up.session != session or up.done is None:
                raise ValueError("a file did not reach the laptop whole — send it again")
            paths.append(up.done)
        for uid in uids:
            self._items.pop(str(uid), None)
        return paths

    def sweep(self) -> None:
        """Uploads older than KEEP_S go, and pieces of a file that never
        arrived whole; a session's folder goes once empty."""
        now = self._clock()
        for uid, up in list(self._items.items()):
            if now - up.at > PART_S:
                del self._items[uid]
        top = root()
        if not top.is_dir():
            return
        for d in top.iterdir():
            if not d.is_dir():
                continue
            for f in d.iterdir():
                with contextlib.suppress(OSError):
                    age = now - f.stat().st_mtime
                    if f.is_file() and age > (PART_S if f.name.endswith(".part") else KEEP_S):
                        f.unlink()
            with contextlib.suppress(OSError):
                d.rmdir()          # only when empty
