"""``axor_context`` — the tree's context as an MCP server (stdio).

A node is handed a ranked, budgeted slice of what its ancestors produced; this
is how it pulls the rest. Two tools:

* ``search(query, limit)`` — items whose text, file or node match, one line each
* ``get(ref)`` — one item in full

…and, given a file to leave it in (the runner's, per run), a third:

* ``ask(question)`` — a question to the person who started the tree. A node
  runs headless: nobody can answer it mid-run. The question is left in the
  file, the agent is told to end its turn, and the tree waits for the
  person's answer, which starts a new run of the step (agents.tree).

…and, where there is a sandbox, ``try_out(script)``: a shell script run on a
copy of the node's worktree (:mod:`axor_wrap.agents.try_out`).

…and, for an agent of a program that works beside others, ``ask_lead`` and
``need_help`` (:mod:`axor_wrap.agents.live`).

…and, for the lead of a tree of agents, ``start_agent``, ``send_context``,
``stop_agent``, ``collect`` and ``finish`` (:mod:`axor_wrap.agents.lead_run`).

Every answer carries ``provenance``: whether the item (or any result) is
untrusted. The sidecar reads that from the tool's response and marks the pull
as an untrusted read in the puller's session — so untrusted context reaches a
node only by an act its governor sees. Excised items are refused.

Run by the agent CLI: ``python -m axor_wrap.agents.context_mcp <store.json> [<ask file>]``.
"""
from __future__ import annotations

import json
import signal
import os
import time
import uuid
import sys
from pathlib import Path
from typing import Any

from axor_wrap.agents import try_out
from axor_wrap.agents.context import ContextStore

PROTOCOL = "2025-06-18"

TOOLS = [
    {"name": "search",
     "description": "Search what earlier nodes of this tree found (plan, findings, "
                    "answers). Returns refs with one line each; get(ref) for the whole item.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"}, "limit": {"type": "integer", "default": 10}},
         "required": ["query"]}},
    {"name": "get",
     "description": "One item of the tree's context in full, by ref (e.g. read#2/f3).",
     "inputSchema": {"type": "object", "properties": {"ref": {"type": "string"}},
                     "required": ["ref"]}},
]
ASK_TOOL = {
    "name": "ask",
    "description": "Ask the person who started this tree a question you cannot go on "
                   "without (a choice only they can make, something missing from the task). "
                   "Nobody can answer while you run: after calling this, end your turn at "
                   "once. The tree waits for their answer and runs this step again with it.",
    "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}},
                    "required": ["question"]}}
TRY_TOOL = {
    "name": "try_out",
    "description": "Run a shell script on a copy of your worktree, to see what the code does. "
                   "Offline, without git, at most 90 seconds; the copy is gone afterwards and "
                   "nothing here changes. Returns the exit code and the output.",
    "inputSchema": {"type": "object", "properties": {"script": {"type": "string"}},
                    "required": ["script"]}}
GATE_TOOL = {
    "name": "report_gate",
    "description": "Say that you are at a checkpoint of your work, by its id, naming the outputs it asks "
                   "for. Your worktree is checked as it is now and you are told whether the checkpoint is "
                   "reached and what to do next. It can take a few minutes: wait for the answer.",
    "inputSchema": {"type": "object", "properties": {
        "gate": {"type": "string"},
        "outputs": {"type": "object", "additionalProperties": {"type": "string"}}},
        "required": ["gate"]}}
LEAD_TOOL = {
    "name": "ask_lead",
    "description": "Ask how your piece of the work meets the others': what a function, class or file of another "
                   "piece is called with, returns or will be, who does what. Code answers from what is declared; "
                   "with to_lead, whoever leads this work does. It can take a few minutes: wait for the answer.",
    "inputSchema": {"type": "object", "properties": {
        "question": {"type": "string"}, "to_lead": {"type": "boolean", "default": False}},
        "required": ["question"]}}
HELP_TOOL = {
    "name": "need_help",
    "description": "Say that your piece of the work is too large for one agent: why, and what of it is left. You then "
                   "leave what you have in a state that holds and end; the lead gives what is left out anew.",
    "inputSchema": {"type": "object", "properties": {"why": {"type": "string"}, "left": {"type": "string"}},
                    "required": ["why", "left"]}}
_TEXT, _MANY = {"type": "string"}, {"type": "integer", "minimum": 1}
LEAD_TOOLS = [
    {"name": "start_agent",
     "description": "Start an agent on a piece of your work, in a worktree of its own that begins at your branch. It knows the "
                    "task and what you write in \"does\", nothing else. A name that ended before goes on from what that one "
                    "left. It answers at once: started, or why not. What the agent made comes with collect.",
     "inputSchema": {"type": "object", "properties": {
         "name": {**_TEXT, "description": "short, like parser-errors"},
         "does": {**_TEXT, "description": "what this piece must do, with every name, type and format it shares with others"},
         "paths": {"type": "array", "items": _TEXT, "description": "all files it may change, its tests too; globs may be used"},
         "leads": {"type": "boolean", "description": "it leads agents of its own: only for a piece too large for one"},
         "where": {**_TEXT, "description": "another computer that does it instead, by its name; with leads, a lead there and its agents"},
         "agents": {**_MANY, "description": "for one that leads: agents at once, itself counted; on another computer, of that one's"},
         "neighbours": {"type": "array", "items": _TEXT, "description": "for one that leads: which other computers it may give pieces to, by "
                        "name; left out, those you may"},
         "starts": {**_MANY, "description": "for one that leads: agents it may start altogether"},
         "tokens": {**_MANY, "description": "at most; left out, a fair part of yours"},
         "minutes": {**_MANY, "description": "at most"},
         "engine": {**_TEXT, "description": "another tool does the piece instead of an agent, by its name; it does it whole by itself "
                    "(no leads, no where) and hears from you only when it asks"}},
         "required": ["name", "does", "paths"]}},
    {"name": "send_context",
     "description": "Tell an agent you started something it should know now, or answer its question. It hears it with its next tool result.",
     "inputSchema": {"type": "object", "properties": {"name": _TEXT, "text": _TEXT}, "required": ["name", "text"]}},
    {"name": "stop_agent",
     "description": "End an agent, and all it started. What it did is kept: the same name can go on from there.",
     "inputSchema": {"type": "object", "properties": {"name": _TEXT, "why": _TEXT}, "required": ["name", "why"]}},
    {"name": "collect",
     "description": "Wait until something came from your agents or from above: a piece merged or refused, a question, a word. Up to "
                    "nine minutes; when nothing came, call it again. With it comes where every piece is and what you have left.",
     "inputSchema": {"type": "object", "properties": {"wait": {"type": "boolean", "default": True}}}},
    {"name": "finish",
     "description": "Say that your part is done; it is checked, and you are told what is missing or that you may end. Or, with "
                    "\"question\", that you cannot go on without an answer from above you.",
     "inputSchema": {"type": "object", "properties": {
         "summary": {**_TEXT, "description": "what was made, for whoever reads the change"},
         "outputs": {"type": "object", "additionalProperties": _TEXT, "description": "the outputs a checkpoint asks for, by name"},
         "question": _TEXT}, "required": ["summary"]}},
]
GATE_WAIT_S = 1800.0
ASKED = ("Your question is with the person. End your turn now, saying only that you wait "
         "for their answer: this step runs again with it.")
MAX_QUESTION = 2000


def _lead_tools() -> list[dict]:
    """What this lead may: of its share only what may come of it is offered."""
    if not os.environ.get("AXOR_LEAD_DIR"):
        return []
    may = set(os.environ.get("AXOR_LEAD_MAY", "").split(","))        # there: a neighbour of it has several agents
    engines = [x for x in os.environ.get("AXOR_LEAD_ENGINES", "").split(",") if x]
    shown = {"leads": may & {"leads", "there"}, "agents": may & {"leads", "there"}, "starts": "leads" in may, "where": "where" in may,
             "neighbours": {"leads", "where"} <= may, "engine": bool(engines)}
    first, *rest = LEAD_TOOLS
    schema = {**first["inputSchema"], "properties": {k: v for k, v in first["inputSchema"]["properties"].items() if shown.get(k, True)}}
    if engines:
        schema["properties"]["engine"] = {**schema["properties"]["engine"], "enum": engines}
    if "leads" not in may and "leads" in schema["properties"]:
        schema["properties"]["leads"] = {"type": "boolean", "description": "only with where: a lead there does it, with agents of that computer; "
                                         "only for a piece too large for one"}
    return [{**first, "inputSchema": schema}, *rest]


def _search(store: ContextStore, query: str, limit: int) -> dict:
    from axor_core.policy.keyword_relevance import extract_query_keywords

    want = extract_query_keywords(query) or {query.lower()}
    scored = []
    for item in store.items.values():
        if item.excised:
            continue
        hay = f"{item.node} {item.file} {item.text}".lower()
        hits = sum(1 for w in want if w in hay)
        if hits:
            scored.append((hits, item))
    scored.sort(key=lambda p: -p[0])
    results = [{"ref": i.ref, "node": i.node, "kind": i.kind, "line": i.pointer(),
                "untrusted": i.untrusted} for _, i in scored[:max(1, limit)]]
    untrusted = any(r["untrusted"] for r in results)
    return {"results": results,
            "provenance": {"untrusted": untrusted,
                           "sources": sorted({s for _, i in scored[:limit] for s in i.sources})}}


def _get(store: ContextStore, ref: str) -> dict:
    item = store.items.get(ref)
    if item is None:
        return {"error": f"no item {ref!r}", "provenance": {"untrusted": False, "sources": []}}
    if item.excised:
        return {"error": f"{ref} was excised by an operator",
                "provenance": {"untrusted": False, "sources": []}}
    return {"ref": item.ref, "node": item.node, "kind": item.kind, "text": item.headline(),
            "file": item.file, "line": item.line,
            "provenance": {"untrusted": item.untrusted, "sources": item.sources}}


def _handed(folder: str, said: dict) -> dict:
    """Hand it to the agent's runner (agents/checkpoints, agents/live) and wait."""
    name = uuid.uuid4().hex
    ask, answer = Path(folder, f"ask-{name}.json"), Path(folder, f"answer-{name}.json")
    part = ask.with_suffix(".part")
    part.write_text(json.dumps(said), encoding="utf-8")
    part.rename(ask)                             # seen whole or not at all
    until = time.monotonic() + GATE_WAIT_S
    while time.monotonic() < until:
        try:
            return json.loads(answer.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.5)
    return {}


def handle(store_path: str, request: dict, ask_file: str = "") -> dict | None:
    method = request.get("method")
    rid = request.get("id")
    if method == "initialize":
        result: Any = {"protocolVersion": PROTOCOL,
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "axor_context", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [*TOOLS, *([ASK_TOOL] if ask_file else []),
                            *([GATE_TOOL] if os.environ.get("AXOR_GATE_DIR") else []),
                            *([LEAD_TOOL] if os.environ.get("AXOR_LIVE_DIR") else []),
                            *([HELP_TOOL] if os.environ.get("AXOR_LIVE_DIR") and os.environ.get("AXOR_LIVE_LEAD") else []),
                            *_lead_tools(),
                            *([TRY_TOOL] if try_out.available() else [])]}
    elif method == "tools/call":
        params = request.get("params") or {}
        args = params.get("arguments") or {}
        if params.get("name") == "ask" and ask_file:
            question = str(args.get("question") or "").strip()[:MAX_QUESTION]
            if question:
                with open(ask_file, "w", encoding="utf-8") as fh:
                    fh.write(question)
            # its own provenance, like every answer here: nothing outside in it
            body = {**({"asked": ASKED} if question else {"error": "ask needs a question"}),
                    "provenance": {"untrusted": False, "sources": []}}
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(body)}],
                "isError": "error" in body}}
        if params.get("name") == "report_gate" and os.environ.get("AXOR_GATE_DIR"):
            body = {**(_handed(os.environ["AXOR_GATE_DIR"], {"gate": args.get("gate"), "outputs": args.get("outputs")})
                       or {"verdict": "refused", "tell": "Nobody answered: go on without this checkpoint."}),
                    "provenance": {"untrusted": False, "sources": []}}
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "isError": False}}
        if params.get("name") in ("ask_lead", "need_help") and os.environ.get("AXOR_LIVE_DIR"):
            # its runner says what is outside text in the answer
            body = {"provenance": {"untrusted": False, "sources": []},
                    **(_handed(os.environ["AXOR_LIVE_DIR"], {**args, "help": params["name"] == "need_help"})
                       or {"answer": "Nobody answered: go on by your task."})}
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "isError": "error" in body}}
        if params.get("name") in {t["name"] for t in LEAD_TOOLS} and os.environ.get("AXOR_LEAD_DIR"):
            body = {"provenance": {"untrusted": False, "sources": []},
                    **(_handed(os.environ["AXOR_LEAD_DIR"], {"do": params["name"], "args": args})
                       or {"error": "Nobody answered. End your turn: another begins when there is something for you."})}
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "isError": "error" in body}}
        if params.get("name") == "try_out":
            code, out = try_out.run_script(str(args.get("script") or ""))
            # the worktree's own code, offline: nothing outside in what it says
            body = {"exit": code, "output": out, "provenance": {"untrusted": False, "sources": []}}
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "isError": code is None}}
        store = ContextStore.load(store_path)   # re-read: the tree moves on
        if params.get("name") == "search":
            body = _search(store, str(args.get("query", "")), int(args.get("limit", 10)))
        elif params.get("name") == "get":
            body = _get(store, str(args.get("ref", "")))
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": "unknown tool"}}
        result = {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                  "isError": "error" in body}
    elif rid is None:
        return None  # a notification
    else:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print("usage: python -m axor_wrap.agents.context_mcp <store.json> [<ask file>]",
              file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))      # a script's copy goes with it
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rid = None
        try:
            request = json.loads(line)
            rid = request.get("id") if isinstance(request, dict) else None
            reply = handle(argv[0], request, argv[1] if len(argv) > 1 else "")
        except Exception as exc:  # noqa: BLE001 - answer, never die mid-session
            # under the request's own id: an agent waits for ever for the answer to it
            reply = {"jsonrpc": "2.0", "id": rid,
                     "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
