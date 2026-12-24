"""What a program's root hands down to its agents of what is already known.

The agent that leads leaves notes on the code (agents/factory_leg); what each
agent said of a piece that went in is kept beside them, as it came back over the
federation. With each task the program's gateway sends out goes the slice that
bears on that piece: chosen here by its files, cut to a budget by the kernel's
own rule for a child (ContextSelector.select_child_slice). It travels in the
signed envelope, so an agent on another machine gets it as well.

Claude Code's agents get more: they start as copies of the root's own session
(``root`` in the task), with all it read, for the price of a cache read. The
slice is for those that cannot: another runtime, another machine.

It all came of a task from outside: it is handed as marked data. A reviewer
gets none of it: it judges the change, not what its author says of it.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from pathlib import Path

from axor_wrap.windows import write_private

COPY = """\
From here on you are a copy of the agent that read this repository and cut the work: what it knows, you know. You no \
longer lead. You do one of the pieces, and other copies do the others at the same time. You may change files now. You \
work in {at}: the folder you read in is gone, so use this one's paths; the code here is the same as you read, \
but for what was merged since. Do not read again what you have read, but for the lines you change."""
TOKENS = 3_000                # of context with one task
NOTES, NOTE = 15, 400         # the lead's notes, characters of one


def _path(program: str) -> Path:
    return Path.home() / ".axor" / "routes" / f"{program}.context.json"


def _load(program: str) -> list[dict]:
    try:
        got = json.loads(_path(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return got if isinstance(got, list) else []


def notes(program: str, said: object, read: set[str]) -> None:
    """The lead's notes, in place of its earlier ones: the code has moved on.
    ``read``: the files it opened; a note on another is unverified."""
    kept = [n for n in said if isinstance(n, dict) and str(n.get("claim") or "").strip()] if isinstance(said, list) else []
    _path(program).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(_path(program), [
        *({"by": "lead", "file": str(n.get("file") or "")[:200],
           "text": ("" if n.get("file") in read else "(unverified) ") + " ".join(str(n["claim"]).split())[:NOTE]}
          for n in kept[:NOTES]),
        *(n for n in _load(program) if n["by"] != "lead")])


def words(program: str, piece: str, said: str) -> None:
    """What the agent of a piece said of it, once it is in. Only where an agent leads."""
    if said.strip() and _path(program).exists():
        write_private(_path(program), [*(n for n in _load(program) if n["by"] != piece),
                                       {"by": piece, "file": "", "text": said.strip()}])


def forget(program: str) -> None:
    _path(program).unlink(missing_ok=True)
    _root(program).unlink(missing_ok=True)


# ── the root's own session: its agents start as copies of it ──

def _root(program: str) -> Path:
    return Path.home() / ".axor" / "routes" / f"{program}.root.json"


def keep_root(program: str, session: str, model: str) -> None:
    if session:
        _root(program).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(_root(program), {"session": session, "model": model})


def root_of(program: str) -> dict:
    """{session, model} of the agent that leads, {} when there is none."""
    try:
        got = json.loads(_root(program).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def copy_from(program: str, said: object, model: str) -> str:
    """The session a task says to start from, when it is here and is that
    program's root on the same model; "" otherwise (another machine's, or a
    session of this person's that is nobody else's to name)."""
    if not isinstance(said, dict) or said.get("model") != model or \
            not re.fullmatch(r"[0-9a-f-]{36}", str(said.get("session"))):
        return ""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    slug = re.sub(r"[^A-Za-z0-9]", "-", program)
    return str(said["session"]) if any(home.glob(f"*axor-decide-{slug}-????????/{said['session']}.jsonl")) else ""


def handed(program: str, piece: str, paths: list[str]) -> list[str]:
    """The slice for ``piece``, which changes ``paths``."""
    from axor_core.context.selector import ContextSelector
    from axor_core.context.symbol_table import SymbolTable
    from axor_core.contracts.context import ContextFragment

    # a file is named in words by its name, or by its stem when that is long enough to tell
    names = {Path(p).name for p in paths if "*" not in Path(p).name} \
        | {s for p in paths if len(s := Path(p).stem.strip("*")) > 3}
    known = [ContextFragment(kind="parent_export", content=text, token_estimate=len(text) // 4 + 1, source=n["by"])
             for n in _load(program)
             if any(fnmatch.fnmatch(n["file"], p) for p in paths) or any(s in n["text"] for s in names)
             for text in [f"{n['by']}: {n['file']} {n['text']}"]]
    total = sum(f.token_estimate for f in known)
    if not total:
        return []
    return [f.content for f in ContextSelector(SymbolTable()).select_child_slice(
        known, " ".join([piece, *paths]), min(1.0, TOKENS / total))]
