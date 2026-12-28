"""``axor-wrap work``: hand work to the factory of a repository here, and
follow it (outside-tools §5.1). Every command is one call of the daemon's
work API; ``mcp`` and ``acp`` serve the same calls to an agent or a tool,
``gnomish`` to a stage of a Gnomish pipeline (work.gnomish).

Exit codes: 0 ok; 2 a bad request; 3 not allowed; 4 not found; 5 the daemon
is not running; 6 ``wait`` ran out of time; 7 ``result``: the item ended
without one (stuck or cancelled), its reason on stderr.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from axor_wrap.work import client

EXIT = {"bad_request": 2, "not_allowed": 3, "no_repo": 3, "over_limit": 3, "not_found": 4, "gone": 4, "off": 5,
        "busy": 1}
NO_RESULT = 7
TIMED_OUT = 6


def add(sub: Any) -> None:  # noqa: ANN401 - argparse's subparsers
    p = sub.add_parser("work", help="hand work to this computer's factory from another tool, and follow it")
    w = p.add_subparsers(dest="work_command", required=True)
    s = w.add_parser("submit", help="give the factory of the checkout's repository a task")
    s.add_argument("--checkout", type=Path, default=Path("."))
    text = s.add_mutually_exclusive_group(required=True)
    text.add_argument("--text", help="the task")
    text.add_argument("--text-file", type=Path, help="the task, from a file (- : stdin)")
    s.add_argument("--way", default="auto", help="auto, single, tree, swarm or engine:<name>")
    s.add_argument("--base", default="", help="the branch it starts from (none: the settings')")
    s.add_argument("--paths", action="append", default=[], metavar="GLOB", help="only these may change (again for more)")
    s.add_argument("--deliver", choices=["branch", "pr"], default="branch")
    s.add_argument("--title", default="")
    s.add_argument("--from", dest="from_", default="cli", help=argparse.SUPPRESS)      # a tool's own palette
    s.add_argument("--json", action="store_true")
    for name, words in (("status", "where an item is"), ("wait", "wait until it asks, ends, or changes"),
                        ("result", "what came of it"), ("cancel", "end it: what runs stops")):
        c = w.add_parser(name, help=words)
        c.add_argument("id")
        c.add_argument("--json", action="store_true")
        if name == "wait":
            c.add_argument("--until", choices=["asks", "done", "any"], default="any")
            c.add_argument("--timeout", type=float, default=540.0, help="seconds, at most 540")
        if name == "cancel":
            c.add_argument("--why", default="")
    a = w.add_parser("answer", help="answer what an item asks")
    a.add_argument("id")
    a.add_argument("ask")
    said = a.add_mutually_exclusive_group(required=True)
    said.add_argument("--text")
    said.add_argument("--text-file", type=Path)
    a.add_argument("--json", action="store_true")
    g = w.add_parser("go", help="a person's go for an item that waits for one (typed here, not by an agent)")
    g.add_argument("id")
    g.add_argument("--json", action="store_true")
    ls = w.add_parser("list", help="the items here, newest first")
    ls.add_argument("--checkout", type=Path, default=None)
    ls.add_argument("--limit", type=int, default=50)
    ls.add_argument("--json", action="store_true")
    for name, words, default in (("mcp", "the work API as an MCP server (stdio), for an agent", "mcp"),
                                 ("acp", "axor as an ACP agent (stdio), for a tool that offers ACP agents", "acp")):
        m = w.add_parser(name, help=words)
        # the tool that starts it, when it says so (T3 Code's settings: --from t3code)
        m.add_argument("--from", dest="from_", type=_caller, default=default, help=argparse.SUPPRESS)
    gn = w.add_parser("gnomish", help="a Gnomish program executor: a stage's work goes to the factory here")
    gn.add_argument("operation", choices=["describe", "start", "poll"], help="what Gnomish asks (it adds the word)")


def run(args: argparse.Namespace) -> int:
    cmd = args.work_command
    if cmd == "mcp":
        from axor_wrap.work import mcp

        return mcp.main(args.from_)
    if cmd == "acp":
        from axor_wrap.work import acp

        return acp.main(args.from_)
    if cmd == "gnomish":
        from axor_wrap.work import gnomish

        return gnomish.main(args.operation)
    if cmd == "submit":
        got = client.call("submit", "cli", checkout=str(args.checkout.resolve()), text=_text(args),
                          way=args.way, base=args.base, paths=args.paths, deliver=args.deliver,
                          title=args.title, **{"from": args.from_})
    elif cmd == "status":
        got = client.call("status", "cli", id=args.id)
    elif cmd == "wait":
        most = max(0.0, min(540.0, args.timeout))
        got = client.call("wait", "cli", timeout=most + 30, id=args.id, until=args.until, timeout_s=most)
    elif cmd == "result":
        got = client.call("result", "cli", id=args.id)
    elif cmd == "cancel":
        got = client.call("cancel", "cli", id=args.id, why=args.why)
    elif cmd == "answer":
        got = client.call("answer", "cli", id=args.id, ask=args.ask, text=_text(args))
    elif cmd == "go":
        got = client.call("go", "cli", id=args.id)
    else:
        got = client.call("list", "cli", checkout=str(args.checkout.resolve()) if args.checkout else "", limit=args.limit)
    if not got.get("ok"):
        err = got.get("error") or {}
        if args.json:
            print(json.dumps(got, ensure_ascii=False))
        print(f"error ({err.get('code')}): {err.get('message')}", file=sys.stderr)
        return EXIT.get(str(err.get("code")), 1)
    got.pop("ok")
    if args.json:
        print(json.dumps(got, ensure_ascii=False, indent=1))
    else:
        _say(cmd, got)
    if cmd == "wait" and got.get("waited"):
        return TIMED_OUT
    if cmd == "result" and got.get("state") in ("stuck", "cancelled"):
        print(f"{got['state']}: no result" + (f" ({why})" if (why := _why(args.id)) else ""), file=sys.stderr)
        return NO_RESULT
    return 0


def _caller(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", value):
        raise argparse.ArgumentTypeError("--from is the name of a tool, such as t3code")
    return value


def _text(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if str(args.text_file) == "-":
        return sys.stdin.read()
    return args.text_file.read_text(encoding="utf-8")


def _why(item_id: str) -> str:
    got = client.call("status", "cli", id=item_id)
    return str(got.get("why") or "") if got.get("ok") else ""


def _say(cmd: str, got: dict) -> None:
    if cmd == "submit":
        print(f"{got['id']}: {got['state']} — follow it with `axor-wrap work wait {got['id']}`")
    elif cmd == "list":
        for item in got["items"]:
            print(_line(item))
        if not got["items"]:
            print("no items here")
    elif cmd == "result":
        print(f"{got['state']}" + (f": {got['branch']} at {got['head']}" if got.get("head") else "")
              + (f" — {got['pr']}" if got.get("pr") else ""))
        if got.get("summary"):
            print("what its agents wrote (outside text):")
            print("\n".join(f"  {x}" for x in got["summary"].splitlines()))
        print(f"tokens: {got.get('tokens') or 0:,}; guard: {got.get('level') or '-'}")
    elif cmd == "wait" and got.get("waited"):
        print(f"still {got['state']}: wait again")
    else:
        print(_line(got))
        if got.get("why") and got["state"] not in ("done",):
            print("\n".join(f"  {x}" for x in str(got["why"]).splitlines()[:20]))
        for ask in got.get("asks") or []:
            print(f"  asks {ask['id']} ({ask['kind']}): " + " ".join(ask["text"].split())[:500])
            if ask["kind"] == "go":
                print(f"    a person gives it: axor-wrap work go {got['id']}  (in a terminal that is not an agent's)")
            else:
                print(f"    answer: axor-wrap work answer {got['id']} {ask['id']} --text '...'")
        if got.get("note"):
            print(got["note"])


def _line(item: dict) -> str:
    where = item.get("pr") or (f"{item['branch']}" + (f" at {item['head'][:12]}" if item.get("head") else "")
                              if item.get("branch") else "")
    return (f"{item['id']}  {item.get('repo')}  {item.get('way')}  {item.get('state')}"
            f"  from {item.get('from')}  {item.get('title')}" + (f"  [{where}]" if where else ""))
