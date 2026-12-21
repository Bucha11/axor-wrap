"""A folder's earlier sessions, from each agent's own history on this machine.

New session on the phone lists them once a folder is picked, so one tap goes
on with an earlier one (``resume``) — any age, sessions Axor never saw too.
Where each agent keeps them (checked against the installed CLIs):

* Claude Code: ``<config>/projects/<folder>/<session id>.jsonl``, ``<folder>``
  the folder's path with every character but ``[A-Za-z0-9]`` made ``-``; a
  name past 200 characters is cut there and given a hash of the path
  (``-<base36>``). The title is the session's ``custom-title`` line (a
  rename), else its ``ai-title``, else a ``summary``, else its first prompt —
  as Claude Code's own ``--resume`` picker says it. Its lines carry ``cwd``,
  which must be the folder (two folders can make one name). A running
  session leaves ``<config>/sessions/<pid>.json`` (``sessionId``, ``cwd``).
* Codex: ``<CODEX_HOME>/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl``, its
  first line a ``session_meta`` with ``id`` and ``cwd`` (written before its
  long ``base_instructions``, so a few KB tell the folder). A name given with
  ``/rename`` is in ``<CODEX_HOME>/session_index.jsonl`` (``id``,
  ``thread_name``), else the title is the first prompt. Only what Codex's own
  picker lists: sessions started in its terminal UI or an editor, not
  ``codex exec`` runs.
* Qwen Code: ``<QWEN_HOME>/projects/<folder>/chats/<session id>.jsonl``,
  ``<folder>`` as Claude Code makes it (no length cap; lower case first on
  Windows); its title in ``<session id>.title.json`` (``displayName``), else
  the first prompt.

Only a file's head and tail are read (a session's file grows to many MB),
and only titles leave this module — never what was said.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from axor_wrap.remote import transcript as transcript_mod

LIMIT = 30
HEAD = 256 * 1024
TAIL = 256 * 1024
# a file this small is read whole: its turns are counted, not guessed
WHOLE = 1024 * 1024
TITLE_LEN = 80
# what Codex's own picker lists (codex resume): its terminal UI and editors
_CODEX_SOURCES = ("cli", "vscode")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CLAUDE_CAP = 200


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _same_folder(got: str, folder: str) -> bool:
    if not got:
        return True             # a line that names none says nothing against it
    return _key(got) in (_key(folder), _key(os.path.realpath(folder)))


def claude_name(folder: str) -> str:
    """The folder's name under Claude Code's ``projects`` (without the hash
    a name past 200 characters gets)."""
    return re.sub(r"[^A-Za-z0-9]", "-", folder)


def qwen_name(folder: str, windows: bool = os.name == "nt") -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", folder.lower() if windows else folder)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _title(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TITLE_LEN else text[: TITLE_LEN - 1] + "…"


def _read(path: Path) -> tuple[list[bytes], bool]:
    """The file's lines, and whether that is all of them: a big file's head
    and tail only (the line each read begins or ends inside of dropped)."""
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size <= WHOLE:
            return f.read().split(b"\n"), True
        head = f.read(HEAD).split(b"\n")[:-1]
        f.seek(size - TAIL)
        return head + f.read().split(b"\n")[1:], False


def _parse(raws: list[bytes], *marks: bytes) -> list[dict[str, Any]]:
    """The lines that hold one of ``marks``, parsed (the rest never are:
    a session's file is mostly what no title needs)."""
    out = []
    for raw in raws:
        if any(m in raw for m in marks):
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                out.append(line)
    return out


def _files(folder: Path, pattern: str) -> list[tuple[float, Path]]:
    """The folder's files, newest first."""
    out = []
    try:
        for p in folder.glob(pattern):
            try:
                out.append((p.stat().st_mtime, p))
            except OSError:
                continue
    except OSError:
        return []
    return sorted(out, key=lambda t: -t[0])


def _entry(session_id: str, title: str, mtime: float, turns: int, whole: bool,
           model: str, path: Path) -> dict[str, Any]:
    return {"session_id": session_id, "title": _title(title), "updated": _iso(mtime),
            "turns": turns, "turns_more": not whole, "model": model[:128],
            "_path": str(path)}


# ── Claude Code ──────────────────────────────────────────────────────────────

def _claude_dirs(base: Path, folder: str) -> list[Path]:
    out: list[Path] = []
    for path in dict.fromkeys((folder, os.path.realpath(folder))):
        name = claude_name(path)
        if len(name) <= _CLAUDE_CAP:
            out.append(base / "projects" / name)
        else:
            # cut, with a hash of the path after it: the hash is Claude
            # Code's own, so the folder is told by the cwd its lines carry
            out += sorted((base / "projects").glob(f"{name[:_CLAUDE_CAP]}-*"))
    return [p for p in dict.fromkeys(out) if p.is_dir()]


def _in_folder(lines: list[dict[str, Any]], folder: str) -> bool:
    """The folder its first lines name (``cwd``) is this one."""
    return all(_same_folder(str(ln.get("cwd") or ""), folder) for ln in lines[:20] if "cwd" in ln)


def _claude(base: Path, folder: str, limit: int, only: str | None) -> list[dict[str, Any]]:
    files = sorted((t for d in _claude_dirs(base, folder) for t in _files(d, "*.jsonl")),
                   key=lambda t: -t[0])
    out: list[dict[str, Any]] = []
    for mtime, path in files:
        if len(out) >= limit:
            break
        if not _ID.fullmatch(path.stem) or only not in (None, path.stem):
            continue
        try:
            raws, whole = _read(path)
        except OSError:
            continue
        lines = _parse(raws, b'"type":"user"', b'"type":"custom-title"', b'"type":"ai-title"',
                       b'"type":"summary"')
        if not _in_folder(lines, folder):
            continue
        # what the person asked: a slash command (/clear, /model opus) is none
        prompts = [e["text"] for ln in lines
                   for e in transcript_mod.claude_events(ln)
                   if e["role"] == "user" and not e["text"].startswith("/")]
        if not prompts:
            continue            # nothing was asked in it: Claude Code lists none such
        named = {kind: next((str(ln[key]) for ln in reversed(lines)
                             if ln.get("type") == kind and ln.get(key)), "")
                 for kind, key in (("custom-title", "customTitle"), ("ai-title", "aiTitle"),
                                   ("summary", "summary"))}
        title = named["custom-title"] or named["ai-title"] or named["summary"] or prompts[0]
        out.append(_entry(path.stem, title, mtime, len(prompts), whole,
                          _claude_model(raws), path))
    return out


def _claude_model(raws: list[bytes]) -> str:
    """The model its last answer came from."""
    for raw in reversed(raws):
        if b'"type":"assistant"' not in raw or b'"model"' not in raw:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        msg = line.get("message") if isinstance(line, dict) else None
        got = msg.get("model") if isinstance(msg, dict) else None
        if isinstance(got, str) and got and got != "<synthetic>":
            return got
    return ""


def claude_started_in(transcript: str) -> str:
    """The folder a Claude Code conversation started in: the first ``cwd``
    its file records ("" when none is found in its first lines)."""
    try:
        with open(transcript, "rb") as fh:
            for _, raw in zip(range(STARTED_LINES), fh, strict=False):
                try:
                    got = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(got, dict) and isinstance(got.get("cwd"), str) and got["cwd"]:
                    return got["cwd"]
    except OSError:
        pass
    return ""


# how many of a conversation's first lines are searched for the folder it started in
STARTED_LINES = 50


def claude_running(base: Path) -> set[str]:
    """The ids of Claude Code sessions running now, by the file each one
    keeps while it runs (``sessions/<pid>.json``) whose process is alive."""
    out: set[str] = set()
    try:
        files = list((base / "sessions").glob("*.json"))
    except OSError:
        return out
    for path in files:
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(got, dict) and isinstance(got.get("pid"), int) \
                and isinstance(got.get("sessionId"), str) and pid_runs(got["pid"]):
            out.add(got["sessionId"])
    return out


# how much of a file's tail is searched for a run's id, read a chunk at a time
HOLDER_READ = 16 * 1024 * 1024
HOLDER_CHUNK = 1024 * 1024


def claude_holder(transcript: str, session_id: str, since: float) -> Path | None:
    """The file that holds a Claude Code run whose own transcript was never
    written: ``/resume`` inside a running session ends its id (SessionEnd,
    reason "resume") and goes on in the picked conversation's file, whose
    lines keep their own ``sessionId`` while the run's carry its id as
    ``session_id``. The newest ``.jsonl`` beside ``transcript``, changed
    since ``since``, that names ``session_id`` either way; None when the
    transcript is there, or no file names it. A conversation forked from
    that one later copies those lines too, so the newest is taken."""
    path = Path(transcript)
    if not transcript or not _ID.fullmatch(session_id) or path.exists():
        return None
    needles = (f'"session_id":"{session_id}"'.encode(), f'"sessionId":"{session_id}"'.encode())
    for mtime, other in _files(path.parent, "*.jsonl"):
        if mtime < since:
            break               # newest first: none older was written in the run
        if _ID.fullmatch(other.stem) and _names(other, needles):
            return other
    return None


def _names(path: Path, needles: tuple[bytes, ...]) -> bool:
    """Whether the file's last HOLDER_READ bytes hold one of ``needles``,
    searched from its end a chunk at a time (a run's lines are near it)."""
    keep = max(map(len, needles))
    try:
        with open(path, "rb") as f:
            end = os.fstat(f.fileno()).st_size
            stop, after = max(0, end - HOLDER_READ), b""
            while end > stop:
                start = max(stop, end - HOLDER_CHUNK)
                f.seek(start)
                chunk = f.read(end - start) + after
                if any(n in chunk for n in needles):
                    return True
                end, after = start, chunk[:keep]
    except OSError:
        return False
    return False


def pid_runs(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        from axor_wrap.service import _pid_alive

        return _pid_alive(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True             # someone else's: it runs
    except OSError:
        return False
    return True


# ── Codex ────────────────────────────────────────────────────────────────────

_META = re.compile(rb'"(id|cwd|source)":("(?:[^"\\]|\\.)*")')
META_READ = 8 * 1024


def _codex_meta(path: Path) -> dict[str, str]:
    """The id, cwd and source of a rollout, from its first line's start."""
    with open(path, "rb") as f:
        first = f.read(META_READ).split(b"\n", 1)[0]
    if b'"session_meta"' not in first:
        return {}
    out: dict[str, str] = {}
    for key, raw in _META.findall(first):
        name = key.decode()
        if name not in out:
            try:
                out[name] = json.loads(raw)
            except ValueError:
                continue
    return out


def _codex_names(base: Path) -> dict[str, str]:
    """Names given with ``/rename``: the last one each session got."""
    try:
        raws = (base / "session_index.jsonl").read_bytes().split(b"\n")
    except OSError:
        return {}
    return {ln["id"]: ln["thread_name"] for ln in _parse(raws, b'"thread_name"')
            if isinstance(ln.get("id"), str) and isinstance(ln.get("thread_name"), str)
            and ln["thread_name"].strip()}


def _codex_prompt(line: dict[str, Any]) -> str:
    p = line.get("payload")
    if line.get("type") != "response_item" or not isinstance(p, dict) \
            or p.get("type") != "message" or p.get("role") != "user":
        return ""
    text = transcript_mod._blocks_text(p.get("content")).strip()
    # what Codex puts in the user's turn itself: its context, AGENTS.md, skills
    return "" if text.startswith(("<", "# AGENTS.md")) else text


def _codex(base: Path, folder: str, limit: int, only: str | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    names: dict[str, str] | None = None
    pattern = f"**/rollout-*-{only}.jsonl" if only else "**/rollout-*.jsonl"
    for mtime, path in _files(base / "sessions", pattern):
        if len(out) >= limit:
            break
        try:
            meta = _codex_meta(path)
        except OSError:
            continue
        sid = meta.get("id", "")
        if not _ID.fullmatch(sid) or only not in (None, sid) or not meta.get("cwd") \
                or not _same_folder(meta["cwd"], folder) \
                or meta.get("source", "cli") not in _CODEX_SOURCES:
            continue
        try:
            raws, whole = _read(path)
        except OSError:
            continue
        lines = _parse(raws, b'"role":"user"', b'"type":"turn_context"')
        prompts = [t for t in map(_codex_prompt, lines) if t]
        if not prompts:
            continue
        if names is None:
            names = _codex_names(base)
        model = next((str(ln["payload"]["model"]) for ln in reversed(lines)
                      if ln.get("type") == "turn_context" and isinstance(ln.get("payload"), dict)
                      and isinstance(ln["payload"].get("model"), str)), "")
        out.append(_entry(sid, names.get(sid) or prompts[0], mtime, len(prompts), whole,
                          model, path))
    return out


# ── Qwen Code ────────────────────────────────────────────────────────────────

def _qwen(base: Path, folder: str, limit: int, only: str | None) -> list[dict[str, Any]]:
    dirs = [base / "projects" / qwen_name(p) / "chats"
            for p in dict.fromkeys((folder, os.path.realpath(folder)))]
    files = sorted((t for d in dict.fromkeys(dirs) for t in _files(d, "*.jsonl")),
                   key=lambda t: -t[0])
    out: list[dict[str, Any]] = []
    for mtime, path in files:
        if len(out) >= limit:
            break
        if not _ID.fullmatch(path.stem) or only not in (None, path.stem):
            continue
        try:
            raws, whole = _read(path)
        except OSError:
            continue
        lines = _parse(raws, b'"type":"user"', b'"type":"assistant"')
        if not _in_folder(lines, folder):
            continue
        prompts = [e["text"] for n, ln in enumerate(lines)
                   if ln.get("type") == "user" and ln.get("subtype") is None
                   for e in transcript_mod.qwen_events(ln, n) if e["role"] == "user"]
        if not prompts:
            continue
        try:
            named = json.loads(path.with_name(f"{path.stem}.title.json")
                               .read_text(encoding="utf-8")).get("displayName")
        except (OSError, ValueError, AttributeError):
            named = None
        model = next((str(ln["model"]) for ln in reversed(lines)
                      if ln.get("type") == "assistant" and isinstance(ln.get("model"), str)
                      and ln["model"]), "")
        title = named if isinstance(named, str) and named.strip() else prompts[0]
        out.append(_entry(path.stem, title, mtime, len(prompts), whole, model, path))
    return out


_READERS: dict[str, Callable[[Path, str, int, str | None], list[dict[str, Any]]]] = {
    "claude-code": _claude, "codex": _codex, "qwen-code": _qwen}
# agent -> its own folder in the home
_HOMES = {"claude-code": ".claude", "codex": ".codex", "qwen-code": ".qwen"}


def base_of(agent: str, account: dict[str, Any] | None) -> Path:
    """Where ``agent`` keeps its history for ``account``: an account on disk
    is its own folder; a provider's account (and none) the agent's own."""
    if account is not None and not account.get("provider") and account.get("dir"):
        return Path(account["dir"])
    return Path.home() / _HOMES[agent]


def sessions(agent: str, folder: str, base: Path, *, limit: int = LIMIT) -> list[dict[str, Any]]:
    """The folder's sessions of ``agent`` under ``base``, newest first, at
    most ``limit``: ``{"session_id", "title", "updated", "turns",
    "turns_more", "model", "_path"}`` (``_path``: the transcript, never sent)."""
    return _READERS[agent](base, folder, limit, None)


def find(agent: str, folder: str, base: Path, session_id: str) -> dict[str, Any] | None:
    """One of the folder's sessions, by its id; None when it is none of them."""
    got = _READERS[agent](base, folder, 1, session_id) if _ID.fullmatch(session_id) else []
    return got[0] if got else None
