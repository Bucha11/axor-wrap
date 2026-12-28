"""``axor_work`` — the work API as an MCP server (stdio): an agent hands
work to the factory of a repository on this computer and follows it.

The calls of outside-tools §3.2 with the caller ``mcp`` (or the tool that
gave it to its agents, ``--from t3code``), and no ``go``: that
is a person's. Every answer carries ``provenance`` as ``axor_context``'s
does: what the factory's agents wrote (a summary, a question, its log) is
outside text for the agent that reads it, and the sidecar marks it so.

Run by the agent CLI: ``axor-wrap work mcp`` (``agents install <runtime> --work``).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from typing import Any

from axor_wrap.work import client

PROTOCOL = "2025-06-18"
SERVER = "axor_work"
_ID = {"id": {"type": "string", "description": "the item's id, w-…"}}

TOOLS = [
    {"name": "axor_submit",
     "description": "Give a task to axor's factory for the repository of a checkout on this computer: agents work "
                    "on it there in their own worktrees, every change checked, and it comes back as a branch "
                    "(or a pull request). Use it only when the person asked for the work to go to axor. Returns "
                    "the item's id and state; follow it with axor_wait. A swarm waits for a person's go.",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "the task, as a person would write it"},
         "checkout": {"type": "string", "description": "the repository's folder; none: this one"},
         "way": {"type": "string", "enum": ["auto", "single", "tree", "swarm"],
                 "description": "auto: axor chooses; single: one agent; tree: one agent plans, builds, reviews; "
                                "swarm: one agent leads others"},
         "base": {"type": "string", "description": "the branch it starts from; none: the factory's"},
         "paths": {"type": "array", "items": {"type": "string"}, "description": "globs: only these may change"},
         "deliver": {"type": "string", "enum": ["branch", "pr"]},
         "title": {"type": "string"}},
         "required": ["text"]}},
    {"name": "axor_status", "description": "Where an item is: its state, what it asks, its branch.",
     "inputSchema": {"type": "object", "properties": _ID, "required": ["id"]}},
    {"name": "axor_wait",
     "description": "Wait until the item asks something, ends, or changes; at most 540 seconds, then call again.",
     "inputSchema": {"type": "object", "properties": {
         **_ID, "until": {"type": "string", "enum": ["asks", "done", "any"]},
         "timeout_s": {"type": "number", "description": "at most 540"}}, "required": ["id"]}},
    {"name": "axor_answer",
     "description": "Answer an agent's question on the item (an ask of kind question). A go or an allow is a "
                    "person's: your words to one are passed on, and let nothing through.",
     "inputSchema": {"type": "object", "properties": {
         **_ID, "ask": {"type": "string", "description": "the ask's id"}, "text": {"type": "string"}},
         "required": ["id", "ask", "text"]}},
    {"name": "axor_cancel", "description": "End the item: what runs of it stops.",
     "inputSchema": {"type": "object", "properties": {**_ID, "why": {"type": "string"}}, "required": ["id"]}},
    {"name": "axor_result",
     "description": "What came of the item: its branch and head (or pull request), what its agents wrote, the "
                    "checks, the tokens.",
     "inputSchema": {"type": "object", "properties": _ID, "required": ["id"]}},
    {"name": "axor_list", "description": "The items here, newest first.",
     "inputSchema": {"type": "object", "properties": {
         "checkout": {"type": "string", "description": "only this repository's; none: all"},
         "limit": {"type": "integer", "description": "at most 200"}}}},
]
_OPS = {t["name"]: t["name"].removeprefix("axor_") for t in TOOLS}
_ARGS = {t["name"]: set(t["inputSchema"]["properties"]) for t in TOOLS}


def _provenance(answer: dict) -> dict:
    """Untrusted where the factory's agents had their say: anything of an item."""
    ids = sorted({str(x) for x in [answer.get("id"), *(i.get("id") for i in answer.get("items") or [])] if x})
    agents = bool(answer.get("asks") or answer.get("summary") or answer.get("log") or answer.get("told")
                  or answer.get("items") or answer.get("why"))
    return {"untrusted": agents, "sources": [f"axor_work:{x}" for x in ids] if agents else []}


def call(name: str, args: dict, ask: Callable[..., dict] = client.call, caller: str = "mcp") -> dict:
    op = _OPS[name]
    body = {k: v for k, v in args.items() if k in _ARGS[name] and v not in (None, "")}
    if op == "submit":
        body["checkout"] = os.path.abspath(str(body.get("checkout") or os.getcwd()))
    if op == "list" and body.get("checkout"):
        body["checkout"] = os.path.abspath(str(body["checkout"]))
    wait = op == "wait"
    if wait:
        try:
            body["timeout_s"] = max(0.0, min(540.0, float(body.get("timeout_s", 540))))
        except (TypeError, ValueError):
            body["timeout_s"] = 540.0
    got = ask(op, caller, timeout=(body["timeout_s"] + 30) if wait else 60.0, **body)
    if not got.get("ok"):
        return {"error": (got.get("error") or {}).get("message") or "no answer",
                "code": (got.get("error") or {}).get("code") or "", "provenance": {"untrusted": False, "sources": []}}
    got.pop("ok")
    return {**got, "provenance": _provenance(got)}


def handle(request: dict, ask: Callable[..., dict] = client.call, caller: str = "mcp") -> dict | None:
    method, rid = request.get("method"), request.get("id")
    if rid is None:
        return None                                   # a notification
    if method == "initialize":
        result: Any = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                       "serverInfo": {"name": SERVER, "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name", ""))
        if name not in _OPS:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown tool"}}
        body = call(name, dict(params.get("arguments") or {}), ask, caller)
        result = {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False, indent=1)}],
                  "isError": "error" in body}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main(caller: str = "mcp") -> int:
    lock = threading.Lock()

    def one(request: dict) -> None:
        try:
            reply = handle(request, caller=caller)
        except Exception as exc:  # noqa: BLE001 - answer, never die mid-session
            reply = {"jsonrpc": "2.0", "id": request.get("id"), "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            with lock:
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    threads = []
    for line in sys.stdin:                            # a wait does not hold the others
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if isinstance(request, dict):
            t = threading.Thread(target=one, args=(request,), daemon=True)
            t.start()
            threads.append(t)
    for t in threads:                                 # stdin closed: what was asked is still answered
        t.join(timeout=600)
    return 0
