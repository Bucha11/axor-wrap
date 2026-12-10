"""Shared files are an edge (axor-core plan, phase 3: W2, W1).

On one machine agents pass values through files more than through messages.
The workspace's value ledger recognises identical bytes across agents; a
paraphrase written to ``notes.md`` by a node that read a web page is not
recognised, and the node that reads ``notes.md`` used to take it in as a clean
— even trusted — file read.

**W2 — writes carry the writer's root.** A ``write``/``edit``/``apply_patch``
records ``path → (writer node, root, content digest)``; the root is what the
written text carries joined with the writer's context root (what its model was
shown). A full overwrite replaces the record; an edit joins it. A shell
command that changes files records them too: joined with the node's context
root and, when the command fetches from the network, ``cross_process_in``.

**W1 — unknown writers fail closed.** A read of a file whose bytes are not
what the last record says (someone wrote it with no record), or that changed
during the run with no record at all, takes ``cross_process_in``. A file not
changed since the run began keeps today's behaviour, so the repository itself
is not over-tainted.

A read of a recorded path — by ``read``, or a ``grep``/shell command that
names it — registers the read content with the recorded root.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

# a shell command that brings bytes in from elsewhere: what it writes is not
# the node's own text, whatever the node's context held
_FETCHES = re.compile(
    r"(^|[\s;&|(])(curl|wget|aria2c|scp|rsync|nc|ncat|ssh|ftp|http|xh|"
    r"git\s+(clone|pull|fetch)|pip\s+download|npm\s+pack|gh\s+api)\b")
_MAX_SCAN = 20_000
_MAX_READ = 8 * 1024 * 1024


def digest_of(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read(_MAX_READ)).hexdigest()
    except OSError:
        return None


@dataclass(frozen=True)
class WriteRecord:
    path: str
    node: str
    root: Any                 # axor_core CausalRoot
    digest: str | None        # the file's bytes right after the write
    at: float
    via: str                  # write | edit | shell


class WriteLedger:
    """``path → WriteRecord`` for one workspace, shared by every session."""

    def __init__(self, root: str) -> None:
        self.root = os.path.realpath(root)
        self.records: dict[str, WriteRecord] = {}
        self._lock = threading.Lock()
        self._before: dict[str, dict[str, tuple[float, str | None]]] = {}
        self._heads: dict[str, str] = {}

    # ── paths ────────────────────────────────────────────────────────────────

    def resolve(self, path: str, cwd: str | None = None) -> str:
        if not path:
            return ""
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.join(cwd or self.root, path)
        return os.path.realpath(path)

    def _inside(self, path: str) -> bool:
        return path == self.root or path.startswith(self.root + os.sep)

    # ── W2: recording ────────────────────────────────────────────────────────

    def record(self, path: str, node: str, root: Any, *, replace: bool,
               via: str = "write") -> WriteRecord | None:
        from axor_core.taint.causal_root import CausalRoot

        if not path or not self._inside(path):
            return None
        with self._lock:
            prev = self.records.get(path)
            if prev is not None and not replace:
                root = CausalRoot.mint(prev.root, root)
            rec = WriteRecord(path, node, root, digest_of(path), time.time(), via)
            self.records[path] = rec
            return rec

    def _candidates(self) -> list[str]:
        """Files that may have changed: git's changed and untracked files, or
        a bounded walk outside a repository."""
        try:
            out = subprocess.run(
                ["git", "-C", self.root, "status", "--porcelain", "-z", "--untracked-files=all"],
                capture_output=True, timeout=10, check=True).stdout.decode(errors="replace")
            names = []
            parts = out.split("\0")
            i = 0
            while i < len(parts):
                entry = parts[i]
                if len(entry) > 3:
                    names.append(entry[3:])
                    if entry[0] in "RC":
                        i += 1          # a rename carries its old name next
                i += 1
            return [os.path.realpath(os.path.join(self.root, n)) for n in names]
        except (OSError, subprocess.SubprocessError):
            found: list[str] = []
            for base, dirs, files in os.walk(self.root):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                found.extend(os.path.join(base, f) for f in files)
                if len(found) > _MAX_SCAN:
                    break
            return found

    def _stat(self, path: str) -> tuple[float, str | None]:
        try:
            m = os.stat(path).st_mtime
        except OSError:
            return (-1.0, None)
        return (m, digest_of(path))

    def _head(self) -> str:
        try:
            return subprocess.run(["git", "-C", self.root, "rev-parse", "HEAD"],
                                  capture_output=True, text=True, timeout=10,
                                  check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def _moved(self, old: str) -> list[str]:
        """Files a commit, merge, checkout or reset changed between two HEADs."""
        new = self._head()
        if not old or not new or old == new:
            return []
        try:
            out = subprocess.run(["git", "-C", self.root, "diff", "--name-only", "-z", old, new],
                                 capture_output=True, timeout=10, check=True).stdout.decode(
                                     errors="replace")
        except (OSError, subprocess.SubprocessError):
            return []
        return [os.path.realpath(os.path.join(self.root, n)) for n in out.split("\0") if n]

    def before_shell(self, key: str) -> None:
        """Remember what the files looked like before a shell command ran."""
        with self._lock:
            self._before[key] = {p: self._stat(p) for p in self._candidates()}
            self._heads[key] = self._head()

    def after_shell(self, key: str, node: str, root: Any, command: str) -> list[str]:
        """Record every file the command changed as written by ``node``."""
        from axor_core.taint.causal_root import CausalRoot

        with self._lock:
            before = self._before.pop(key, None)
            head = self._heads.pop(key, "")
        if before is None:
            return []
        moved = set(self._moved(head))
        if _FETCHES.search(command):
            root = CausalRoot.mint(root, CausalRoot.cross_process_in())
        changed = []
        for p in set(self._candidates()) | set(before) | moved:
            now = self._stat(p)
            if now[1] is None or (p not in moved and before.get(p, (None, None))[1] == now[1]):
                continue
            rec = self.records.get(p)
            if rec is not None and rec.digest == now[1]:
                continue          # a recorded write during the command, not it
            self.record(p, node, root, replace=False, via="shell")
            changed.append(p)
        return changed

    # ── W1 + W2: reading ─────────────────────────────────────────────────────

    def root_for_read(self, path: str, started: float | None = None) -> Any | None:
        """The root a read of ``path`` takes, or None for today's behaviour.

        ``started`` is the tree run's start: W1 (unknown writers) applies only
        inside a run. A developer editing files by hand next to an interactive
        agent is not an unknown writer."""
        from axor_core.taint.causal_root import CausalRoot

        if not path or not self._inside(path):
            return None
        rec = self.records.get(path)
        if started is None:
            return rec.root if rec is not None else None
        now = digest_of(path)
        if rec is not None:
            if now is not None and rec.digest is not None and now != rec.digest:
                # written again since, by no one we saw
                return CausalRoot.mint(rec.root, CausalRoot.cross_process_in())
            return rec.root
        try:
            changed = os.stat(path).st_mtime >= started
        except OSError:
            return None
        return CausalRoot.cross_process_in() if changed else None

    def roots_named_in(self, *texts: str, started: float | None = None) -> list[Any]:
        """Roots of recorded files a shell command or a grep output names."""
        hay = "\n".join(t for t in texts if t)
        if not hay:
            return []
        out = []
        for path, rec in list(self.records.items()):
            if not rec.root.is_tainted:
                continue
            rel = os.path.relpath(path, self.root)
            if path in hay or re.search(rf"(^|[\s'\"/=:]){re.escape(rel)}($|[\s'\":])", hay,
                                        re.MULTILINE):
                out.append(self.root_for_read(path, started) or rec.root)
        return out

    def unknown_named_in(self, command: str, cwd: str | None,
                         started: float | None) -> list[Any]:
        """W1 for a shell read: files the command names that changed during
        the run with no record."""
        if started is None:
            return []
        try:
            words = shlex.split(command)
        except ValueError:
            words = command.split()
        out = []
        for w in words:
            if w.startswith("-") or "/" not in w and "." not in w:
                continue
            p = self.resolve(w, cwd)
            if p in self.records or not os.path.isfile(p):
                continue
            r = self.root_for_read(p, started)
            if r is not None:
                out.append(r)
        return out


__all__ = ["WriteLedger", "WriteRecord", "digest_of"]
