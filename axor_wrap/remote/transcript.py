"""An agent's transcript, read as it grows, as chat events for the phone.

Claude Code writes each session to a JSONL file (``transcript_path`` in every
hook event): one object per line, ``type`` "user" / "assistant" / others, the
message under ``message`` with ``content`` a string or a list of blocks
(``text``, ``tool_use``, ``tool_result``, ``thinking``). Codex writes a
"rollout" JSONL with ``response_item`` payloads (``message``,
``function_call``, ``function_call_output``).

Neither format is documented, so the reader is forgiving by design: a line it
does not understand is skipped, never fatal, and a half-written last line is
left for the next read.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

MAX_TEXT = 4000
MAX_READ = 2 * 1024 * 1024       # a first read takes at most the file's tail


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
                    "description", "prompt"):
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


def claude_events(line: dict[str, Any]) -> list[dict[str, Any]]:
    kind = line.get("type")
    if kind not in ("user", "assistant") or line.get("isSidechain") or line.get("isMeta"):
        return []
    msg = line.get("message")
    if not isinstance(msg, dict):
        return []
    uid = str(line.get("uuid") or "")
    ts = str(line.get("timestamp") or "")
    content = msg.get("content")
    if isinstance(content, str):
        text = content.strip()
        if not text or text.startswith("<command-") or text.startswith("<local-command"):
            return []
        return [_event(uid, kind, text, ts)]
    out: list[dict[str, Any]] = []
    for n, block in enumerate(content if isinstance(content, list) else []):
        if not isinstance(block, dict):
            continue
        eid = f"{uid}:{n}"
        btype = block.get("type")
        if btype == "text" and str(block.get("text", "")).strip():
            out.append(_event(eid, kind, str(block["text"]).strip(), ts))
        elif btype == "tool_use":
            name = str(block.get("name") or "tool")
            out.append(_event(eid, "tool", _tool_summary(name, block.get("input")), ts, name))
        elif btype == "tool_result":
            text = _blocks_text(block.get("content"))
            out.append(_event(eid, "tool_result", text, ts,
                              is_error=bool(block.get("is_error"))))
    return out


def codex_events(line: dict[str, Any], n: int) -> list[dict[str, Any]]:
    if line.get("type") != "response_item":
        return []
    p = line.get("payload")
    if not isinstance(p, dict):
        return []
    ts = str(line.get("timestamp") or "")
    eid = str(p.get("id") or p.get("call_id") or f"codex-{n}")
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


@dataclass
class Reader:
    """Incremental: ``read()`` returns the events added since the last call."""

    path: str
    agent: str
    offset: int = 0
    lines: int = 0

    def read(self) -> list[dict[str, Any]]:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return []
        if size < self.offset:            # rewritten (compaction): start over
            self.offset = self.lines = 0
        if self.offset == 0 and size > MAX_READ:
            self.offset = size - MAX_READ
            skip_partial = True
        else:
            skip_partial = False
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        chunk = data[: end + 1]
        self.offset += end + 1
        raw_lines = chunk.splitlines()
        if skip_partial and raw_lines:
            raw_lines = raw_lines[1:]         # the cut line in the middle of the file
        events: list[dict[str, Any]] = []
        for raw in raw_lines:
            self.lines += 1
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict):
                continue
            events.extend(claude_events(line) if self.agent == "claude-code"
                          else codex_events(line, self.lines))
        return events
