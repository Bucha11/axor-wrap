"""One journal of outside-text marks per repository (outside-tools §9).

A sidecar serves one workspace: a worktree outside its repository (Orca's,
bb's, a swarm's lane, a lead's leaf) has a sidecar and a ledger of its own.
Without a shared record a file a page was written into in one worktree reads
clean in the next. So every sidecar of a repository appends what it marked to
one file, keyed by the repository's git common dir (the same for each of its
worktrees, wherever on disk), and reads what the others appended before each
decision that depends on a mark. Each worktree's write rights stay apart:
only the marks are shared.

A line is a git blob that carries outside text, never a clean one: a forged
or replayed line can only mark more, and a mark is never removed by a
worktree. The daemon compacts the file once a day, dropping the marks of
blobs no worktree of the repository has any more (:func:`compact`).

The file is under ``~/.axor``, which the agents' sandboxes cannot read or
write (runners._claude_hooks).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from axor_wrap.windows import IS_WINDOWS

_log = logging.getLogger("axor.wrap.agents.journal")

LINE_MAX = 4096                  # bytes, newline included: one write, one line
COMPACT_EVERY_S = 24 * 3600.0
# a mark this young stays whatever the worktrees hold: a file moved, stashed
# or being written between two looks is not gone
KEEP_YOUNG_S = 24 * 3600.0
# more changed or untracked files than this in one worktree: not hashed one
# by one, and nothing is dropped from the journal (fail safe)
HASH_FILES_MAX = 20_000
VERSION = 1


def _state_dir() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir()


def provenance_dir() -> Path:
    return _state_dir() / "provenance"


def common_dir(folder: str) -> str:
    """The real path of ``git rev-parse --git-common-dir`` in ``folder``: one
    for every worktree of a repository. "" outside git."""
    from axor_wrap.agents import safe_git

    if not folder or not os.path.isdir(folder):
        return ""
    try:
        out = safe_git.run(folder, "rev-parse", "--path-format=absolute", "--git-common-dir",
                           timeout=5)
        if out.returncode != 0:
            # git before 2.31 has no --path-format: the path is relative to the folder
            out = safe_git.run(folder, "rev-parse", "--git-common-dir", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    found = out.stdout.strip() if out.returncode == 0 else ""
    return os.path.realpath(os.path.join(folder, found)) if found else ""


def key_of(common: str) -> str:
    return hashlib.sha256(common.encode()).hexdigest()[:16]


def repo_key(folder: str) -> str:
    """The journal's key for ``folder``'s repository (sha256[:16] of its real
    common dir); "" outside git."""
    common = common_dir(folder)
    return key_of(common) if common else ""


def journal_path(key: str) -> Path:
    return provenance_dir() / f"repo-{key}.jsonl"


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """An exclusive lock on the journal, held on a file beside it: the
    journal itself is replaced whole by a compaction, the lock file never,
    so a writer that waited for the lock always appends to the current one."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(_lock_path(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if IS_WINDOWS:
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)    # type: ignore[attr-defined]
                    break
                except OSError:
                    continue      # LK_LOCK gives up after ten seconds: keep waiting
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)       # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _header(common: str, compacted: float) -> bytes:
    return (json.dumps({"v": VERSION, "repo": common, "compacted": compacted},
                       separators=(",", ":")) + "\n").encode()


def _open_append(path: Path) -> int:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    if not IS_WINDOWS:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
    return fd


@dataclass(frozen=True)
class Mark:
    """One line: ``blob`` carries outside text from ``sources``. ``path`` is
    where it was written, relative to its worktree's top (absolute for a
    file outside the worktree): another worktree finds it at the same place."""

    blob: str
    path: str
    sources: tuple[str, ...]
    sensitive: bool
    ts: float
    by: str


def _valid_blob(blob: object) -> bool:
    return isinstance(blob, str) and len(blob) in (40, 64) and \
        all(c in "0123456789abcdef" for c in blob)


def _line(blob: str, path: str, sources: tuple[str, ...], sensitive: bool, by: str,
          ts: float) -> bytes:
    body: dict = {"blob": blob, "path": path, "source": ",".join(sources), "ts": round(ts, 3),
                  "by": by[:120]}
    if sensitive:
        body["sensitive"] = True
    raw = (json.dumps(body, separators=(",", ":")) + "\n").encode()
    if len(raw) > LINE_MAX:
        # the blob is the mark; where it was is only a help to a folder search
        body["path"] = ""
        body["source"] = ",".join(sources)[:1024]
        raw = (json.dumps(body, separators=(",", ":")) + "\n").encode()
    return raw


def parse(raw: bytes) -> Mark | None:
    """One line as a mark; None for the header, a line too long, or one that
    is not a mark."""
    if len(raw) > LINE_MAX:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or not _valid_blob(body.get("blob")):
        return None
    source = body.get("source")
    sources = tuple(s for s in str(source or "").split(",") if s) or ("unknown_external",)
    try:
        ts = float(body.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0.0
    return Mark(str(body["blob"]), str(body.get("path") or ""), sources,
                body.get("sensitive") is True, ts, str(body.get("by") or ""))


class Journal:
    """A sidecar's handle on its repository's journal: :meth:`append` what
    it marks, :meth:`follow` what any sidecar of the repository appended."""

    def __init__(self, common: str, top: str, by: str) -> None:
        self.common = common
        self.key = key_of(common)
        self.path = journal_path(self.key)
        self.top = os.path.realpath(top) if top else ""
        self.by = by
        self._offset = 0
        self._ident: tuple[int, int] | None = None   # (device, inode) last read
        self._lock = threading.Lock()

    @classmethod
    def open(cls, folder: str, by: str) -> Journal | None:
        """The journal of ``folder``'s repository; None outside git."""
        common = common_dir(folder)
        if not common:
            return None
        from axor_wrap.agents import safe_git

        top = ""
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = safe_git.run(folder, "rev-parse", "--show-toplevel", timeout=5)
            top = out.stdout.strip() if out.returncode == 0 else ""
        return cls(common, top or folder, by)

    def relative(self, path: str) -> str:
        """``path`` as the journal keeps it: relative to this worktree's top,
        with forward slashes; absolute when outside it."""
        real = os.path.realpath(path)
        if self.top and os.path.normcase(real).startswith(
                os.path.normcase(self.top).rstrip(os.sep) + os.sep):
            return os.path.relpath(real, self.top).replace(os.sep, "/")
        return real

    def here(self, path: str) -> str:
        """A path the journal keeps, in this worktree."""
        if not path:
            return ""
        if os.path.isabs(path) or (len(path) > 1 and path[1] == ":"):
            return path
        return os.path.join(self.top, *path.split("/")) if self.top else ""

    def append(self, blob: str, path: str, sources: tuple[str, ...] | list[str],
               sensitive: bool = False, *, now: float | None = None) -> bool:
        """Mark ``blob`` (written at ``path``) as carrying outside text. One
        line, under the lock, whole or not at all. False when it could not be
        written: the sidecar's own ledger still has it."""
        if not _valid_blob(blob):
            return False
        ts = time.time() if now is None else now
        line = _line(blob, self.relative(path) if path else "",
                     tuple(sorted(set(sources))) or ("unknown_external",), sensitive, self.by, ts)
        try:
            with _locked(self.path):
                fd = _open_append(self.path)
                try:
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, _header(self.common, ts))
                    os.write(fd, line)
                finally:
                    os.close(fd)
        except OSError as exc:
            _log.warning("axor: outside-text mark not written to the journal: %s", exc)
            return False
        return True

    def follow(self) -> list[Mark]:
        """What was appended since the last call (everything, the first
        time). After a compaction replaced the file, it is read again whole:
        a mark seen twice changes nothing."""
        with self._lock:
            try:
                with open(self.path, "rb") as fh:
                    info = os.fstat(fh.fileno())
                    ident = (info.st_dev, info.st_ino)
                    if ident != self._ident or info.st_size < self._offset:
                        self._ident, self._offset = ident, 0
                    if info.st_size == self._offset:
                        return []
                    fh.seek(self._offset)
                    data = fh.read(info.st_size - self._offset)
            except FileNotFoundError:
                return []
            except OSError as exc:
                _log.warning("axor: the journal of outside text unreadable: %s", exc)
                return []
            end = data.rfind(b"\n")
            if end < 0:
                return []                  # a line still being written
            self._offset += end + 1
            return [m for raw in data[:end + 1].splitlines() if (m := parse(raw)) is not None]


# ── compaction, by the daemon ─────────────────────────────────────────────────

def _git(folder: str, *args: str, timeout: float = 120) -> bytes | None:
    """git in ``folder`` through safe_git: agents write in the worktrees a
    compaction looks into, and it runs outside every sandbox."""
    from axor_wrap.agents import safe_git

    try:
        out = safe_git.run(folder, *args, text=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def _pinned(common: str, tree: str) -> bool:
    """Name ``tree``'s repository to git from the repository's side, not by
    the ``.git`` an agent in it may have replaced (safe_git.adopt). The main
    checkout is the owner's: nothing to pin."""
    from axor_wrap.agents import safe_git

    if os.path.realpath(os.path.join(tree, ".git")) == os.path.realpath(common):
        return True
    try:
        safe_git.adopt(common, tree)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def worktrees(common: str) -> list[str] | None:
    """Every worktree of the repository whose common dir is ``common`` that
    is on disk now; None when git cannot say."""
    out = _git(common, "worktree", "list", "--porcelain")
    if out is None:
        return None
    found: list[str] = []
    current, bare = "", False
    for line in [*out.decode("utf-8", "replace").splitlines(), ""]:
        if line.startswith("worktree "):
            current, bare = line[len("worktree "):], False
        elif line == "bare":
            bare = True
        elif not line and current:
            if not bare and os.path.isdir(current):
                found.append(current)
            current = ""
    return found


def _crlf_forms(top: str, blobs: set[str], forms: dict[str, str]) -> bool:
    """The ids ``blobs`` have as git checks them out with CRLF (core.autocrlf,
    on Windows), into ``forms`` (blob → its CRLF form's id, "" when git
    leaves it as it is: not text, or a CR in it already). A mark names the
    bytes written on disk, and git keeps a text file with LF: a file at HEAD
    or in the index is, on disk, its CRLF form. Whether git could say."""
    from axor_wrap.agents import safe_git

    want = sorted(b for b in blobs if b not in forms)
    if not want:
        return True
    argv, more = safe_git.command(top, "cat-file", "--batch")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, **more})
    except OSError:
        return False

    def feed() -> None:
        with contextlib.suppress(OSError):
            proc.stdin.write(b"".join(b.encode() + b"\n" for b in want))
            proc.stdin.close()

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    out = proc.stdout
    try:
        for blob in want:
            head = out.readline().split()
            if len(head) != 3 or not head[2].isdigit():
                forms[blob] = ""                 # missing: nothing of it is anywhere
                continue
            data = out.read(int(head[2]))
            out.read(1)
            text = head[1] == b"blob" and b"\0" not in data[:8000] and b"\r" not in data and b"\n" in data
            crlf = data.replace(b"\n", b"\r\n") if text else b""
            forms[blob] = hashlib.sha1(b"blob %d\0" % len(crlf) + crlf, usedforsecurity=False).hexdigest() if text else ""
    except (OSError, ValueError):
        return False
    finally:
        out.close()
        proc.wait()
        writer.join(5)
    return proc.returncode == 0


def _blobs_of(top: str, paths: list[str], forms: dict[str, str] | None = None) -> set[str] | None:
    """The blobs worktree ``top`` has: in its index, at its HEAD, and in its
    changed and untracked files as they are on disk; with the files at
    ``paths`` (relative to the top, as the journal keeps them). None when
    git cannot say, or there are too many to hash. Where git checks text out
    with CRLF (core.autocrlf true), the index's and HEAD's blobs count in
    that form too (``forms``: what is known of them already)."""
    from axor_wrap.agents.sidecar import _blob_id

    have: set[str] = set()
    index = _git(top, "ls-files", "-s", "-z")
    if index is None:
        return None
    for item in index.split(b"\0"):
        parts = item.partition(b"\t")[0].split()
        if len(parts) == 3:
            have.add(parts[1].decode())
    tree = _git(top, "ls-tree", "-r", "-z", "HEAD")
    for item in (tree or b"").split(b"\0"):          # an unborn HEAD has no tree
        parts = item.partition(b"\t")[0].split()
        if len(parts) == 3 and parts[1] == b"blob":
            have.add(parts[2].decode())
    if (_git(top, "config", "--get", "core.autocrlf") or b"").strip().lower() == b"true":
        forms = {} if forms is None else forms
        if not _crlf_forms(top, have, forms):
            return None
        have |= {forms[b] for b in list(have) if forms.get(b)}
    loose = _git(top, "ls-files", "-z", "-m", "-o", "--exclude-standard")
    if loose is None:
        return None
    names = [n.decode("utf-8", "replace") for n in loose.split(b"\0") if n]
    if len(names) > HASH_FILES_MAX:
        return None
    for name in dict.fromkeys(names + paths):
        full = name if os.path.isabs(name) else os.path.join(top, *name.split("/"))
        for lf in (False, True):
            blob = _blob_id(full, lf=lf)
            if blob:
                have.add(blob)
    return have


def compact(path: Path, *, now: float | None = None) -> tuple[int, int] | None:
    """Drop the marks of blobs no worktree of the repository has any more.
    ``(kept, dropped)``; None when nothing was done — the repository is gone,
    or git could not say what its worktrees have (then every mark stays)."""
    ts = time.time() if now is None else now
    try:
        with open(path, "rb") as fh:
            head = json.loads(fh.readline() or b"{}")
    except (OSError, ValueError):
        return None
    common = str(head.get("repo") or "") if isinstance(head, dict) else ""
    if not common or key_of(common) != path.name[len("repo-"):-len(".jsonl")]:
        return None
    if not os.path.isdir(common):
        # kept: a drive not mounted now is not a repository gone
        return None
    trees = worktrees(common)
    if trees is None:
        return None
    with _locked(path):
        try:
            data = path.read_bytes()
        except OSError:
            return None
        lines = [(raw, m) for raw in data.splitlines() if (m := parse(raw)) is not None]
        paths = sorted({m.path for _raw, m in lines if m.path})
        have: set[str] = set()
        forms: dict[str, str] = {}
        for top in trees:
            found = _blobs_of(top, paths, forms) if _pinned(common, top) else None
            if found is None:
                return None
            have |= found
        kept = [raw for raw, m in lines if m.blob in have or ts - m.ts < KEEP_YOUNG_S]
        tmp = path.with_name(f".{path.name}.{os.getpid()}")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                         0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(_header(common, ts))
                fh.write(b"".join(raw + b"\n" for raw in kept))
            os.replace(tmp, path)
        except OSError as exc:
            # Windows: a sidecar reading it right now holds it open; next time
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            _log.info("axor: journal %s not compacted now: %s", path.name, exc)
            return None
    return len(kept), len(lines) - len(kept)


def _compacted_at(path: Path) -> float:
    try:
        with open(path, "rb") as fh:
            head = json.loads(fh.readline() or b"{}")
        return float(head.get("compacted") or 0) if isinstance(head, dict) else 0.0
    except (OSError, ValueError, TypeError):
        return 0.0


def compact_due(*, now: float | None = None) -> Mapping[str, tuple[int, int] | None]:
    """Each journal last compacted a day ago or more, compacted now."""
    ts = time.time() if now is None else now
    done: dict[str, tuple[int, int] | None] = {}
    folder = provenance_dir()
    if not folder.is_dir():
        return done
    for path in sorted(folder.glob("repo-*.jsonl")):
        if ts - _compacted_at(path) >= COMPACT_EVERY_S:
            try:
                done[path.name] = compact(path, now=ts)
            except Exception as exc:  # noqa: BLE001 - one repository's trouble is not the rest's
                _log.warning("axor: journal %s not compacted: %s", path.name, exc)
                done[path.name] = None
    return done


def run(stop: threading.Event, *, every: float = 3600.0) -> None:
    """The daemon's thread: looks every hour, compacts each journal once a day."""
    while not stop.is_set():
        try:
            for name, result in compact_due().items():
                if result is not None and result[1]:
                    _log.info("axor: journal %s: %d marks kept, %d dropped", name, *result)
        except Exception as exc:  # noqa: BLE001 - the daemon goes on
            _log.warning("axor: journal compaction failed: %s", exc)
        stop.wait(every)
