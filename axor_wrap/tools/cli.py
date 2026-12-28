"""``axor-wrap tools list|connect|disconnect|check|register-worktree``
(outside-tools §10)."""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

from axor_wrap.tools import adapter, detect, report, worktrees

EXIT_OK, EXIT_FAILED, EXIT_BAD = 0, 1, 2
ENGINES = ("gnomish", "legion")


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("tools", help="your own tools beside axor (Orca, bb, T3 Code, Gnomish, Legion): "
                                     "connect them, check axor's guard in them")
    t = p.add_subparsers(dest="tools_command", required=True)
    ls = t.add_parser("list", help="what is installed here, its version, the guard's level")
    ls.add_argument("--json", action="store_true")
    c = t.add_parser("connect", help="hand work from the tool to axor, and put axor's guard on its agents")
    c.add_argument("tool", choices=detect.TOOLS)
    c.add_argument("--yes", action="store_true", help="ask nothing: do every step")
    c.add_argument("--image", default=None, help="Gnomish: the image's name (default axor-gnomish:<version>)")
    c.add_argument("--write", action="store_true", help="Gnomish: change its project file, keeping a copy")
    c.add_argument("--dir", type=Path, default=None, help="Gnomish: the clone it knows (default: here)")
    c.add_argument("--no-check", action="store_true", help="connect without the check (its level stays none)")
    c.add_argument("--workflow", type=Path, action="append", default=None,
                   help="Symphony: a WORKFLOW.md it runs (default: the ones a running Symphony uses, ./WORKFLOW.md)")
    d = t.add_parser("disconnect", help="undo what connect did (Gnomish: its project file as it was)")
    d.add_argument("tool", choices=detect.TOOLS)
    d.add_argument("--yes", action="store_true")
    k = t.add_parser("check", help="one small task through the tool, with your sign-in: measures the guard")
    k.add_argument("tool", choices=detect.TOOLS)
    k.add_argument("--json", action="store_true")
    k.add_argument("--runtime", choices=["claude-code", "codex"])
    k.add_argument("--dir", type=Path, default=None, help="Gnomish: the clone it knows (default: here)")
    r = t.add_parser("register-worktree", help=argparse.SUPPRESS)       # the tools' plugins call it
    r.add_argument("path", type=Path)
    r.add_argument("--tool", required=True, choices=detect.TOOLS)


def run(args: argparse.Namespace) -> int:
    cmd = args.tools_command
    if cmd == "list":
        return _list(args.json)
    if cmd == "register-worktree":
        try:
            got = worktrees.register(args.path, args.tool)
        except ValueError as exc:
            print(f"not registered: {exc}", file=sys.stderr)
            return EXIT_BAD
        print(f"{got['path']}: the journal of {got['repo']} knows it")
        return EXIT_OK
    if args.tool in ENGINES:
        code = _engine(args)
        report.forget()
        return code
    one = adapter.adapter(args.tool)
    if one is None:
        print(f"this axor-wrap cannot {cmd} {detect.WORDS[args.tool]} yet — update axor-wrap",
              file=sys.stderr)
        return EXIT_BAD
    if cmd == "connect":
        if args.image or args.write or args.dir:
            print("--image, --write and --dir are Gnomish's", file=sys.stderr)
            return EXIT_BAD
        if args.workflow:
            if not hasattr(one, "given_workflows"):
                print("--workflow is Symphony's", file=sys.stderr)
                return EXIT_BAD
            one.given_workflows(args.workflow)
        code = one.connect(ask=adapter.asker(args.yes), run_check=not args.no_check)
    elif cmd == "disconnect":
        code = one.disconnect(ask=adapter.asker(args.yes))
    else:
        code = adapter.run_checks(args.tool, args.runtime, as_json=args.json,
                                  say=(lambda line: print(line, file=sys.stderr)) if args.json else print)
    report.forget()
    return code


def _engine(args: argparse.Namespace) -> int:
    """Gnomish and Legion: tools axor hands a piece to (axor_wrap.tools.engine);
    their own modules connect, disconnect and check them, with the same steps
    as the console's jobs (axor_wrap.tools.jobs)."""
    import importlib

    module = importlib.import_module(f"axor_wrap.tools.{args.tool}")
    cmd = args.tools_command
    if cmd == "check":
        args.runtime = args.runtime or "claude-code"
        return module.check(args)
    if cmd == "connect":
        return module.connect(args)
    return module.disconnect(args)


def _list(as_json: bool) -> int:
    report.forget()
    entries = report.tools()
    if as_json:
        print(json.dumps({"tools": entries}, indent=1))
        return EXIT_OK
    if not entries:
        print("none of Orca, bb, T3 Code, Gnomish, Legion is on this computer")
        return EXIT_OK
    for e in entries:
        when = datetime.datetime.fromtimestamp(e["checked_ts"]).strftime("%Y-%m-%d %H:%M") \
            if e.get("checked_ts") else "never"
        print(f"{detect.WORDS.get(e['name'], e['name'])} {e['version'] or '?'}"
              f"{'' if e['tested'] else ' (not tested with axor)'} · level {e['level']} · checked {when}"
              f" · connected: {', '.join(e['connected']) or 'no'}")
        if e.get("note"):
            print(f"  {e['note']}")
    return EXIT_OK
