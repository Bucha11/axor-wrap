"""An agent's transcript, read as it grows, as chat events for the phone.

Claude Code writes each session to a JSONL file (``transcript_path`` in every
hook event): one object per line, ``type`` "user" / "assistant" / others, the
message under ``message`` with ``content`` a string or a list of blocks
(``text``, ``tool_use``, ``tool_result``, ``thinking``). Codex writes a
"rollout" JSONL with ``response_item`` payloads (``message``,
``function_call``, ``function_call_output``). Qwen Code writes Gemini-style
records (``~/.qwen/projects/<folder>/chats/<session>.jsonl``): ``type`` "user" /
"assistant" / "tool_result" / "system", the message under ``message`` as
``{"role", "parts": [{"text"}, {"functionCall"}, {"functionResponse"}, {"thought"}]}``.

None of these formats is documented, so the reader is forgiving by design: a line it
does not understand is skipped, never fatal, and a half-written last line is
left for the next read.

Where a read stopped is a *cursor* the phone keeps with the chat it caches: the
byte offset in the file and a fingerprint of the file there, so it means the
same after the host restarts, and a file rewritten (or another one) does not
pass for it. Asked for what came after it, the host reads from that offset.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
import re
import threading
from dataclasses import dataclass
from typing import Any

MAX_TEXT = 20_000   # a long answer arrives whole (sealed it is a few hundred KB at most)
MAX_READ = 2 * 1024 * 1024       # a first read takes the file's tail, at least
FIRST_EVENTS = 200               # ...and further back, until it has this many events
# a cursor is followed this far: a turn with screenshots writes megabytes of
# lines that are no events, and a phone back after one still gets what was said
MAX_CATCHUP = 32 * 1024 * 1024
CURSOR_PROBE = 64                # bytes before a cursor's offset, in its fingerprint


# Claude Code keeps what was pasted into its prompt between these tags (the
# phone's message arrives as a paste): the person's words are what is inside
_PASTED = re.compile(r'\n?</?pasted_content(?: id="[^"]*")?>\n?')


def _unpasted(text: object) -> str:
    """A message of the person's as they wrote it: without the tags around
    what they pasted (or what the phone typed, which is pasted)."""
    return _PASTED.sub("\n", str(text)).strip()


def _cut(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _blocks_text(content: Any) -> str:  # noqa: ANN401 - transcript JSON
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content
                         if isinstance(b, dict) and b.get("type") in ("text", "input_text",
                                                                       "output_text"))
    return ""


def _tool_summary(name: str, args: Any) -> str:  # noqa: ANN401
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return f"{name}: {_cut(args, 300)}"
    if isinstance(args, dict):
        for key in ("command", "cmd", "file_path", "path", "pattern", "url", "query",
                    "description", "prompt", "files"):
            value = args.get(key)
            if isinstance(value, list):
                value = " ".join(map(str, value))
            if isinstance(value, str) and value:
                return f"{name}: {_cut(value, 300)}"
    return name


def _event(eid: str, role: str, text: str, ts: str, tool: str = "",
           is_error: bool = False) -> dict[str, Any]:
    return {"id": eid, "role": role, "text": _cut(text), "tool": tool,
            "is_error": is_error, "ts": ts}


_NOTE = re.compile(r"<(summary|event|status|result)>(.*?)</\1>", re.S)


_COMMAND = re.compile(r"<command-name>\s*(/?[\w:.-]+)\s*</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_COMMAND_OUT = re.compile(r"\A<local-command-stdout>(.*?)</local-command-stdout>\s*\Z", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _slash(uid: str, text: str, ts: str) -> list[dict[str, Any]]:
    """A slash command typed into Claude Code (``/model opus``, from the
    laptop or sent from the phone) as the person's own line, and what it
    printed as a note: they were dropped, and a command sent from the phone
    stayed "sent" in its chat for good."""
    m = _COMMAND.search(text)
    if m and text.startswith("<command-name>"):
        name = m[1] if m[1].startswith("/") else f"/{m[1]}"
        a = _COMMAND_ARGS.search(text)
        args = a[1].strip() if a else ""
        return [_event(uid, "user", f"{name} {args}".strip(), ts)]
    out = _COMMAND_OUT.match(text)
    said = _ANSI.sub("", out[1]).strip() if out else ""
    return [_event(uid, "tool", said, ts, "notification")] if said else []


_BASH_IN = re.compile(r"\A<bash-input>(.*?)</bash-input>\s*\Z", re.S)
_BASH_OUT = re.compile(r"\A<bash-stdout>(.*?)</bash-stdout>\s*(?:<bash-stderr>(.*?)</bash-stderr>)?\s*\Z", re.S)


def _bash_mode(uid: str, text: str, ts: str) -> list[dict[str, Any]] | None:
    """A ``!`` command typed into Claude Code (its bash mode) and what it
    printed: the person's ``! command``, as typed, and the output as a tool
    result — not tags in the person's bubble. None for any other text."""
    m = _BASH_IN.match(text)
    if m:
        return [_event(uid, "user", f"! {m.group(1).strip()}", ts)]
    m = _BASH_OUT.match(text)
    if m:
        out, err = m.group(1).strip(), (m.group(2) or "").strip()
        said = "\n".join(x for x in (out, err) if x) or "(no output)"
        return [_event(uid, "tool_result", said, ts, "Bash", is_error=bool(err) and not out)]
    return None


def _notice(text: str) -> str | None:
    """What Claude Code put in the user's turn itself (a background task's or
    a monitor's ``<task-notification>``, a ``<system-reminder>``): one short
    line for the chat, not the person's words. None: it is the person's."""
    if text.startswith("<system-reminder>"):
        return ""
    if text.startswith("<agent-message"):
        # a subagent's report, handed back inside Claude Code's own frame
        body = text.split("The report follows:", 1)[-1].split("</agent-message>", 1)[0]
        body = " ".join(body.split()) or "(empty)"
        return _cut(f"a subagent reported: {body}", 300)
    if not text.startswith("<task-notification>"):
        return None
    parts = {k: " ".join(v.split()) for k, v in _NOTE.findall(text)}
    said = parts.get("summary") or parts.get("status") or "a background task"
    more = parts.get("event") or parts.get("result") or ""
    return _cut(f"{said}: {more}" if more else said, 300)


def claude_events(line: dict[str, Any]) -> list[dict[str, Any]]:
    kind = line.get("type")
    if kind == "attachment" and not line.get("isSidechain"):
        # a message typed while the agent worked: Claude Code queues it and
        # writes it, when the agent takes it, as this — not as a user line
        att = line.get("attachment")
        prompt = att.get("prompt") if isinstance(att, dict) and att.get("type") == "queued_command" \
            else None
        if isinstance(prompt, list):
            # with a picture: its text blocks (the picture is the agent's alone)
            prompt = "\n".join(str(b.get("text") or "") for b in prompt
                               if isinstance(b, dict) and b.get("type") == "text")
        if not isinstance(prompt, str) or not prompt.strip():
            return []
        uid, ts, text = str(line.get("uuid") or ""), str(line.get("timestamp") or ""), _unpasted(prompt)
        note = _notice(text)        # a queued task notification is no message of the person's
        if note is None:
            return [_event(uid, "user", text, ts)]
        return [_event(uid, "tool", note, ts, "notification")] if note else []
    if kind == "system" and line.get("subtype") == "local_command" \
            and isinstance(line.get("content"), str):
        # a slash command its person turned down in its dialog ("Kept model as
        # Opus 5.5"): kept as a system line, not as the person's
        return _slash(str(line.get("uuid") or ""), line["content"].strip(),
                      str(line.get("timestamp") or ""))
    if kind not in ("user", "assistant") or line.get("isSidechain") or line.get("isMeta"):
        return []
    msg = line.get("message")
    if not isinstance(msg, dict):
        return []
    uid = str(line.get("uuid") or "")
    ts = str(line.get("timestamp") or "")
    if line.get("isCompactSummary"):
        # the summary Claude Code writes when it compacts the context: the
        # agent's own notes, not the person's words — one line in the chat
        return [_event(uid, "tool", "context compacted: the earlier conversation was summarized",
                       ts, "notification")]
    content = msg.get("content")
    if isinstance(content, str):
        text = _unpasted(content) if kind == "user" else content.strip()
        if kind == "user" and (text.startswith("<command-name>")
                               or text.startswith("<local-command-stdout>")):
            return _slash(uid, text, ts)
        if not text or text.startswith("<command-") or text.startswith("<local-command"):
            return []
        bash = _bash_mode(uid, text, ts) if kind == "user" else None
        if bash is not None:
            return bash
        note = _notice(text) if kind == "user" else None
        if note is not None:
            return [_event(uid, "tool", note, ts, "notification")] if note else []
        return [_event(uid, kind, text, ts)]
    out: list[dict[str, Any]] = []
    for n, block in enumerate(content if isinstance(content, list) else []):
        if not isinstance(block, dict):
            continue
        eid = f"{uid}:{n}"
        btype = block.get("type")
        if btype == "text" and str(block.get("text", "")).strip():
            text = _unpasted(block["text"]) if kind == "user" else str(block["text"]).strip()
            note = _notice(text) if kind == "user" else None
            if note is None:
                out.append(_event(eid, kind, text, ts))
            elif note:
                out.append(_event(eid, "tool", note, ts, "notification"))
        elif btype == "image" and kind == "user":
            # a picture the person pasted: its kind and size only — the phone
            # asks for the picture itself when it shows it (host.py's "image")
            src = block.get("source") if isinstance(block.get("source"), dict) else {}
            data = src.get("data") if src.get("type") == "base64" else None
            if isinstance(data, str) and data:
                out.append({**_event(eid, "user", "", ts),
                            "image": {"type": str(src.get("media_type") or "image/png")[:40],
                                      "size": len(data) * 3 // 4}})
        elif btype == "tool_use":
            name = str(block.get("name") or "tool")
            out.append(_event(eid, "tool", _tool_summary(name, block.get("input")), ts, name))
        elif btype == "tool_result":
            text = _blocks_text(block.get("content"))
            out.append(_event(eid, "tool_result", text, ts,
                              is_error=bool(block.get("is_error"))))
    return out


def claude_image(path: str, eid: str) -> tuple[str, bytes] | None:
    """The picture of a Claude Code transcript's event ``<uuid>:<block>``:
    (its media type, its bytes); None when that event has none."""
    import base64

    uid, _, n = eid.rpartition(":")
    if not uid or not n.isdigit():
        return None
    needle = f'"uuid":"{uid}"'.encode()
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if needle not in raw.replace(b'": "', b'":"'):
                    continue
                line = json.loads(raw)
                content = (line.get("message") or {}).get("content")
                block = content[int(n)] if isinstance(content, list) and int(n) < len(content) else None
                src = block.get("source") if isinstance(block, dict) else None
                if isinstance(src, dict) and src.get("type") == "base64":
                    return str(src.get("media_type") or "image/png"), base64.b64decode(src["data"])
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def codex_events(line: dict[str, Any], at: int) -> list[dict[str, Any]]:
    if line.get("type") != "response_item":
        return []
    p = line.get("payload")
    if not isinstance(p, dict):
        return []
    ts = str(line.get("timestamp") or "")
    eid = str(p.get("id") or p.get("call_id") or f"codex-{at}")   # the line's offset
    ptype = p.get("type")
    if ptype == "message" and p.get("role") in ("user", "assistant"):
        text = _blocks_text(p.get("content")).strip()
        if not text or text.startswith("<environment_context>") \
                or text.startswith("<user_instructions>"):
            return []
        return [_event(eid, p["role"], text, ts)]
    if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
        name = str(p.get("name") or ptype)
        return [_event(eid, "tool", _tool_summary(name, p.get("arguments") or p.get("input")
                                                  or p.get("action")), ts, name)]
    if ptype in ("function_call_output", "custom_tool_call_output"):
        out = p.get("output")
        if isinstance(out, dict):
            out = out.get("content") or json.dumps(out)
        return [_event(f"{eid}:out", "tool_result", str(out or ""), ts)]
    return []


def qwen_events(line: dict[str, Any], at: int) -> list[dict[str, Any]]:
    kind = line.get("type")
    if kind not in ("user", "assistant", "tool_result") \
            or line.get("subtype") not in (None, "mid_turn_user_message"):
        return []   # a system record, or a user record that is no prompt (a slash command, …)
    msg = line.get("message")
    parts = msg.get("parts") if isinstance(msg, dict) else None
    if not isinstance(parts, list):
        return []
    uid = str(line.get("uuid") or f"qwen-{at}")
    ts = str(line.get("timestamp") or "")
    status = (line.get("toolCallResult") or {}).get("status") \
        if isinstance(line.get("toolCallResult"), dict) else None
    out: list[dict[str, Any]] = []
    for n, part in enumerate(parts):
        if not isinstance(part, dict) or part.get("thought"):
            continue
        eid = f"{uid}:{n}"
        if isinstance(part.get("text"), str) and part["text"].strip() and kind != "tool_result":
            text = part["text"].strip()
            if kind == "user" and text.startswith("<system-reminder>"):
                continue
            out.append(_event(eid, kind, text, ts))
        elif isinstance(part.get("functionCall"), dict):
            call = part["functionCall"]
            name = str(call.get("name") or "tool")
            out.append(_event(eid, "tool", _tool_summary(name, call.get("args")), ts, name))
        elif isinstance(part.get("functionResponse"), dict):
            response = part["functionResponse"].get("response")
            if isinstance(response, dict):
                text = response.get("output", response.get("error", response.get("content")))
                text = text if isinstance(text, str) else json.dumps(response, ensure_ascii=False)
            else:
                text = str(response or "")
            out.append(_event(eid, "tool_result", text, ts,
                              is_error=status in ("error", "cancelled")
                              or isinstance(response, dict) and "error" in response))
    return out


def events_of(agent: str, line: dict[str, Any], at: int) -> list[dict[str, Any]]:
    """One transcript line as chat events, read as ``agent`` writes it."""
    if agent == "claude-code":
        return claude_events(line)
    if agent == "qwen-code":
        return qwen_events(line, at)
    return codex_events(line, at)


TOPIC_READ = 256 * 1024          # the head (first prompt) and tail (latest summary) read
TOPIC_LEN = 80
# what an agent's pane is called before it has a topic of its own
_UNTITLED = {"", "claude", "claude code", "codex", "node", "qwen", "qwen code"}


def pane_topic(title: str) -> str:
    """A pane title as a topic: "✳ WSS-5372" → "WSS-5372" (the leading status
    glyph — ✳, ◐, a spinner — stripped); "" for a title that is no topic."""
    text = re.sub(r"^[\W_]+", "", title.strip()).strip()
    return "" if text.lower() in _UNTITLED else _cut(" ".join(text.split()), TOPIC_LEN)


def topic(path: str, agent: str) -> str:
    """A session's topic from its transcript: Claude Code's latest summary
    line, else the first prompt; "" when there is neither."""
    try:
        with open(path, "rb") as f:
            head = f.read(TOPIC_READ)
            size = os.fstat(f.fileno()).st_size
            f.seek(max(size - TOPIC_READ, len(head)))
            tail = f.read(TOPIC_READ)
    except OSError:
        return ""
    lines = []
    for chunk in (head, tail):
        for raw in chunk.split(b"\n"):
            try:
                line = json.loads(raw)
            except ValueError:
                continue                 # a cut line at a chunk's edge
            if isinstance(line, dict):
                lines.append(line)
    summary = next((str(ln["summary"]) for ln in reversed(lines)
                    if ln.get("type") == "summary" and ln.get("summary")), "")
    text = summary
    if not text:
        for n, line in enumerate(lines):
            events = events_of(agent, line, n)
            # a slash command (/login, /model opus) is no topic
            text = next((e["text"] for e in events if e["role"] == "user"
                         and not e["text"].startswith("/")), "")
            if text:
                break
    return _cut(" ".join(untagged(text).split()), TOPIC_LEN)


def untagged(text: str) -> str:
    """A prompt as a topic reads it: markup a client wraps around what it
    pastes ("<pasted_content …>…</pasted_content>") left out, its text kept."""
    return re.sub(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?/?>", " ", text)


_SET = re.compile(r"\s*<local-command-stdout>Set (?P<what>model to|effort level to) "
                  r"(?P<to>`[^`]+`|\S+)")
_NAMED = re.compile(r"([A-Z][a-z]+) (\d+)\.(\d+)")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _tail_lines(path: str) -> Iterator[dict[str, Any]]:
    """The transcript's last lines, newest first: its answers and what its
    commands printed."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - TOPIC_READ))
            tail = f.read(TOPIC_READ)
    except OSError:
        return
    for raw in reversed(tail.split(b"\n")):
        if b'"assistant"' not in raw and b"<local-command-stdout>Set " not in raw:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict):
            yield line


def _was_set(line: dict[str, Any], what: str) -> str:
    """What a ``/model`` or ``/effort`` of the person set, as Claude Code said
    it back; "" for any other line, one that quotes such words among them."""
    message = line.get("message")
    said = message.get("content") if line.get("type") == "user" and isinstance(message, dict) \
        else line.get("content") if line.get("subtype") == "local_command" else None
    m = _SET.match(said) if isinstance(said, str) else None
    return m["to"].strip("`") if m and m["what"].startswith(what) else ""


def model(path: str) -> str:
    """The model a session talks to, as its transcript says it: the newest of
    its last answer's (an assistant line's ``message.model``; Qwen Code's
    ``model``, beside its message) and a ``/model`` since, which no answer
    has named yet. With another provider behind the agent, the provider's own
    id. "" when none is there."""
    for line in _tail_lines(path):
        chosen = _was_set(line, "model")
        if chosen:
            named = _NAMED.fullmatch(chosen)        # "Opus 5.6": its id, as an answer has it
            return f"claude-{named[1].lower()}-{named[2]}-{named[3]}" if named else chosen[:128]
        message = line.get("message")
        got = message.get("model") if isinstance(message, dict) else None
        got = got or line.get("model")
        if line.get("type") == "assistant" and isinstance(got, str) and got \
                and got != "<synthetic>":
            return got[:128]
    return ""


def set_model(settings: str) -> str:
    """The model Claude Code's settings start a session on (``model``: an id or
    a family, "opus"); "" when they name none. A new session has no answer to
    name its model yet: this is the one it talks to."""
    try:
        held = json.loads(Path(settings).read_text(encoding="utf-8")) if settings else {}
    except (OSError, ValueError):
        return ""
    got = held.get("model") if isinstance(held, dict) else None
    return got[:128] if isinstance(got, str) and got.strip() else ""


def effort(path: str, model_id: str = "", settings: str = "") -> str:
    """A Claude Code session's effort: the newest of its last answer's
    (``effort`` on the line) and an ``/effort`` since, else Claude Code's own
    setting for that model, else its default one. "" when none says it."""
    for line in _tail_lines(path):
        got = _was_set(line, "effort") or (line.get("effort") if line.get("type") == "assistant" else "")
        if got in EFFORTS:
            return str(got)
    try:
        held = json.loads(Path(settings).read_text(encoding="utf-8")) if settings else {}
    except (OSError, ValueError):
        held = {}
    if not isinstance(held, dict):
        return ""
    per = held.get("modelSettings")
    per = per.get(model_id) if isinstance(per, dict) and model_id else None
    got = per.get("effortLevel") if isinstance(per, dict) else None
    got = got or held.get("effortLevel")
    return got if got in EFFORTS else ""


def cursor_at(path: str, offset: int) -> str:
    """The cursor for ``offset`` in the file as it is now."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset - CURSOR_PROBE))
            before = f.read(min(offset, CURSOR_PROBE))
    except OSError:
        before = b""
    digest = hashlib.sha256(path.encode() + b"\0" + before).hexdigest()[:16]
    return f"{offset}:{digest}"


def offset_of(path: str, cursor: Any) -> int | None:  # noqa: ANN401 - the phone's JSON
    """The offset a cursor names, if it still fits the file: not past its end,
    the same bytes before it. None: rewritten, another file, or not a cursor."""
    if not isinstance(cursor, str) or ":" not in cursor:
        return None
    head = cursor.split(":", 1)[0]
    if not head.isdigit():
        return None
    offset = int(head)
    try:
        if offset > os.path.getsize(path):
            return None
    except OSError:
        return None
    return offset if cursor_at(path, offset) == cursor else None


@dataclass
class Reader:
    """Incremental: ``read()`` returns the events added since the last call."""

    path: str
    agent: str
    offset: int = 0

    @classmethod
    def after(cls, path: str, agent: str, cursor: Any) -> Reader | None:  # noqa: ANN401
        """A reader that starts where ``cursor`` stopped; None when the cursor
        no longer fits the file, or what came after it is more than
        :data:`MAX_CATCHUP` (the phone starts over from the tail then)."""
        offset = offset_of(path, cursor)
        try:
            if offset is None or os.path.getsize(path) - offset > MAX_CATCHUP:
                return None
        except OSError:
            return None
        return cls(path, agent, offset)

    def cursor(self) -> str:
        """Where the last read stopped."""
        return cursor_at(self.path, self.offset)

    def grew(self) -> bool:
        """Whether the file is not where the last read stopped."""
        try:
            return os.path.getsize(self.path) != self.offset
        except OSError:
            return False

    def read(self) -> list[dict[str, Any]]:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:            # rewritten (compaction): start over
            self.offset = 0
        if self.offset == 0 and size > MAX_READ:
            return self._first(size)
        return self._read_from(self.offset, skip_partial=False)

    def _first(self, size: int) -> list[dict[str, Any]]:
        """The file's tail: 2 MB, and twice as far back while that holds fewer
        than FIRST_EVENTS (a turn's screenshots are megabytes of lines that
        are no events: 2 MB of them was a chat of twenty lines)."""
        back = MAX_READ
        while True:
            start = max(0, size - back)
            events = self._read_from(start, skip_partial=start > 0)
            if len(events) >= FIRST_EVENTS or start == 0 or back >= MAX_CATCHUP:
                return events
            back *= 2

    def _read_from(self, offset: int, *, skip_partial: bool) -> list[dict[str, Any]]:
        self.offset = offset
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        start = self.offset
        self.offset += end + 1
        events: list[dict[str, Any]] = []
        for raw in data[:end].split(b"\n"):
            at, start = start, start + len(raw) + 1
            if skip_partial:
                skip_partial = False          # the cut line in the middle of the file
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict):
                continue
            events.extend(events_of(self.agent, line, at))
        return events


USAGE_READ = 4 * 1024 * 1024     # a read of the usage takes at most this much at once
_USAGE_KEYS = 24


def _token_fields(usage: Any) -> dict[str, int]:  # noqa: ANN401 - transcript JSON
    """A message's ``usage`` as flat token counts — its own names, one level
    of nesting kept as ``outer.inner`` (``cache_creation.ephemeral_1h_input_tokens``,
    ``prompt_tokens_details.cached_tokens``): the plane's catalog tells one
    provider's fields from another's, in one place."""
    out: dict[str, int] = {}
    if not isinstance(usage, dict):
        return out
    for k, v in usage.items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                if "tokens" in str(k2) and isinstance(v2, int) and not isinstance(v2, bool):
                    out[f"{k}.{k2}"[:80]] = max(0, v2)
        elif "tokens" in str(k) and isinstance(v, int) and not isinstance(v, bool):
            out[str(k)[:80]] = max(0, v)
    return dict(list(out.items())[:_USAGE_KEYS])


def _qwen_fields(meta: Any) -> dict[str, int]:  # noqa: ANN401 - transcript JSON
    """Qwen Code's ``usageMetadata`` in the OpenAI names it was made from
    (its OpenAI converter: ``candidatesTokenCount`` is ``completion_tokens``,
    reasoning included; ``cachedContentTokenCount`` the cached prompt)."""
    names = {"promptTokenCount": "prompt_tokens", "candidatesTokenCount": "completion_tokens",
             "cachedContentTokenCount": "prompt_tokens_details.cached_tokens"}
    if not isinstance(meta, dict):
        return {}
    return {name: max(0, meta[k]) for k, name in names.items()
            if isinstance(meta.get(k), int) and not isinstance(meta[k], bool)}


class Usage:
    """What a Claude Code session spent, per model, read from its transcript
    as it grows: each assistant message's ``usage`` once (a message is
    written a line per content block, each carrying it — the last one
    counts). A Qwen Code transcript's ``usageMetadata`` the same, per line.
    ``read`` goes on from where it stopped."""

    def __init__(self) -> None:
        self.path = ""
        self.pos = 0
        self.messages: dict[str, tuple[str, dict[str, int]]] = {}

    def read(self, path: str) -> dict[str, dict[str, int]]:
        """``{model: {field: tokens}}`` for the whole session so far."""
        if path != self.path:
            self.path, self.pos, self.messages = path, 0, {}
        try:
            with open(path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < self.pos:              # rewritten: read it again
                    self.pos, self.messages = 0, {}
                f.seek(self.pos)
                chunk = f.read(USAGE_READ)
        except OSError:
            return self.totals()
        end = chunk.rfind(b"\n")
        if end < 0:
            return self.totals()
        for raw in chunk[:end].split(b"\n"):
            if b'"usage' not in raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            message = line.get("message") if isinstance(line, dict) else None
            if line.get("type") != "assistant" or not isinstance(message, dict):
                continue
            if "usageMetadata" in line:          # Qwen Code's: one line per response
                model, fields = line.get("model"), _qwen_fields(line["usageMetadata"])
            else:
                model, fields = message.get("model"), _token_fields(message.get("usage"))
            if not isinstance(model, str) or not model or model == "<synthetic>" or not fields:
                continue
            key = str(message.get("id") or line.get("requestId") or line.get("uuid") or "")
            self.messages[key or f"@{self.pos}:{len(self.messages)}"] = (model[:128], fields)
        self.pos += end + 1
        return self.totals()

    def totals(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for model, fields in self.messages.values():
            into = out.setdefault(model, {})
            for k, v in fields.items():
                into[k] = into.get(k, 0) + v
        return out


# the keys whose value names a folder or a file an agent worked in: Claude
# Code's line ``cwd`` and its Edit / Write / NotebookEdit inputs, Codex's
# ``cwd`` and its calls' ``workdir`` (inside the JSON string ``arguments``),
# Qwen Code's ``file_path`` / ``path`` args
_FOLDER_KEYS = {"cwd", "workdir", "file_path", "notebook_path", "path", "absolute_path"}
MAX_FOLDERS = 500


def _paths_in(value: Any, out: set[str]) -> None:  # noqa: ANN401 - transcript JSON
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, str) and k in _FOLDER_KEYS and os.path.isabs(v):
                out.add(v)
            elif isinstance(v, str) and k == "arguments" and v.startswith("{"):
                try:
                    _paths_in(json.loads(v), out)
                except ValueError:
                    pass
            elif isinstance(v, (dict, list)):
                _paths_in(v, out)
    elif isinstance(value, list):
        for v in value:
            _paths_in(v, out)


# Claude Code's tool that sends its person a file (``files``: their paths)
SEND_FILE_TOOLS = ("SendUserFile",)


def sent_files(path: str) -> set[str]:
    """The files a session's agent sent its person with SendUserFile, as its
    transcript names them: each may be downloaded wherever it lies, as the
    agent meant it for them."""
    out: set[str] = set()
    try:
        with open(path, "rb") as f:
            for raw in f:
                if b"SendUserFile" not in raw:
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                content = (entry.get("message") or {}).get("content") \
                    if isinstance(entry, dict) and isinstance(entry.get("message"), dict) else None
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use" \
                            and block.get("name") in SEND_FILE_TOOLS \
                            and isinstance(block.get("input"), dict):
                        files = block["input"].get("files")
                        out.update(str(x) for x in files if isinstance(x, str)) \
                            if isinstance(files, list) else None
    except OSError:
        pass
    return out


class Folders:
    """The folders and files a session's agent worked in, read from its
    transcript as it grows (``read`` goes on from where it stopped): where its
    changes may be, the repository it started in or any other. Absolute paths
    only, at most :data:`MAX_FOLDERS`."""

    def __init__(self) -> None:
        self.path = ""
        self.pos = 0
        self.found: set[str] = set()
        self._lock = threading.Lock()

    def read(self, path: str) -> list[str]:
        with self._lock:
            if path != self.path:
                self.path, self.pos, self.found = path, 0, set()
            try:
                with open(path, "rb") as f:
                    if os.fstat(f.fileno()).st_size < self.pos:      # rewritten
                        self.pos, self.found = 0, set()
                    f.seek(self.pos)
                    chunk = f.read()
            except OSError:
                return sorted(self.found)
            end = chunk.rfind(b"\n")
            for raw in chunk[:end + 1].split(b"\n") if end >= 0 else []:
                if len(self.found) >= MAX_FOLDERS:
                    break
                try:
                    _paths_in(json.loads(raw), self.found)
                except ValueError:
                    continue
            self.pos += end + 1
            return sorted(self.found)
