"""What an agent of a program is told of its neighbours' pieces.

Contracts, taken by code from the branch all pieces go into: how what its files
name is declared in the files of the others, and who among them names what its
own files declare. Nothing the root said or thought is in it; what the issue
asks, its own part and the facts of the last checkpoint are in the task itself.
Cut to a budget by the kernel's rule for a child (ContextSelector.
select_child_slice) and sent in the signed envelope, so an agent on another
machine gets it as well.

Declarations are read by their shape, not parsed: any language that names them
at the start of a line. What is not declared yet has only the task's words.
It all came of a task from outside: it is handed as marked data.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from collections import Counter
from itertools import takewhile
from pathlib import Path

from axor_wrap.windows import write_private

COPY = """\
From here on you are a copy of the agent that read this repository and cut the work: what it knows, you know. You no \
longer lead. You do one of the pieces, and other copies do the others at the same time. You may change files now. You \
work in {at}: the folder you read in is gone, so use this one's paths; the code here is the same as you read, \
but for what was merged since. Do not read again what you have read, but for the lines you change."""
TOKENS = 3_000                # of context with one task
DECLARED = re.compile(
    r"^(?:(?:export|default|public|pub(?:\([a-z]+\))?|internal|abstract|final|sealed|data|open|async|static|unsafe)\s+)*"
    r"(?:def|class|function|func|fn|type|interface|struct|enum|trait|object|record|module)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w{3,})")
RETURNS = re.compile(r"^\s*(?:\*\s*)?(?:(?:Returns|Yields|Raises):?\s*$|@returns?\b|:returns?:)")
TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|[/._-])(test|spec)[._-]|[._-](test|spec)\.", re.IGNORECASE)


def _git(repo: Path, *args: str, said: str | None = None, ok: tuple[int, ...] = (0,)) -> bytes:
    got = subprocess.run(["git", "-C", str(repo), *args], input=None if said is None else said.encode(),
                         capture_output=True, check=False)
    if got.returncode not in ok:
        raise OSError(got.stderr.decode(errors="replace")[:200])
    return got.stdout


def _files(repo: Path, ref: str, pieces: dict[str, list[str]]) -> dict[str, dict[str, str]]:
    """{piece: {file: text}} of what is there now, without the tests."""
    there = [f for f in _git(repo, "ls-tree", "-r", "-z", "--name-only", ref).decode(errors="replace").split("\0")
             if f and "\n" not in f and not TEST.search(f)]
    of = {f: w for w, paths in pieces.items() for f in there if any(fnmatch.fnmatch(f, p) for p in paths)}
    raw, at = _git(repo, "cat-file", "--batch", said="".join(f"{ref}:{f}\n" for f in of)), 0
    out: dict[str, dict[str, str]] = {w: {} for w in pieces}
    for f, w in of.items():
        end = raw.index(b"\n", at)
        size = int(raw[at:end].split()[-1])
        out[w][f] = raw[end + 1:end + 1 + size].decode(errors="replace")
        at = end + size + 2
    return out


def _declared(text: str) -> dict[str, str]:
    """{name: how it is declared, and what it says it returns}."""
    lines, out = text.splitlines(), {}
    for i, line in enumerate(lines):
        if not (got := DECLARED.match(line)):
            continue
        said, depth = [], 0
        for part in lines[i:i + 12]:
            said.append(part.strip())
            depth += sum(part.count(c) for c in "([") - sum(part.count(c) for c in ")]")
            if depth <= 0:
                break
        body = lines[i + len(said):i + 120]
        body = body[:next((k for k, x in enumerate(body) if DECLARED.match(x)), len(body))]
        for k, x in enumerate(body):
            if RETURNS.match(x):
                said += [y.strip() for y in takewhile(str.strip, body[k:k + 6]) if y.strip().strip("-")]
                break
        out[got[1]] = " ".join(said)[:500]
    return out


def _names(text: str, name: str) -> bool:
    """Whether ``text`` uses ``name``; a plain word only where it is called or taken from somewhere."""
    word = re.escape(name)
    if "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name):
        return re.search(rf"\b{word}\b", text) is not None
    return re.search(rf"\.{word}\b|\b{word}\s*\(|\bimport\b.*\b{word}\b", text) is not None


def handed(repo: Path, ref: str, pieces: dict[str, list[str]], piece: str) -> list[str]:
    """The slice for ``piece`` of ``pieces`` ({id: the files it changes})."""
    from axor_core.context.selector import ContextSelector
    from axor_core.context.symbol_table import SymbolTable
    from axor_core.contracts.context import ContextFragment

    if len(pieces) < 2:
        return []
    texts = _files(repo, ref, pieces)
    known = [(w, f, name, how) for w, files in texts.items() for f, text in files.items()
             for name, how in _declared(text).items()]
    # a name declared twice in the repository tells nothing of whose it is
    lines = _git(repo, "grep", "-hIE", r"^[a-z() ]*(def|class|function|func|fn|type|interface|struct|enum|trait|object|record|module) ",
                 ref, ok=(0, 1)).decode(errors="replace").splitlines()
    several = Counter(got[1] for x in lines if (got := DECLARED.match(x)))
    mine = "\n".join(texts[piece].values())
    said = [(w, f"{f} (piece {w}): {how}") for w, f, name, how in known
            if w != piece and several[name] < 2 and _names(mine, name)]
    for w, f, name, _ in known:
        if w == piece and several[name] < 2:
            users = [g for other, files in texts.items() if other != piece for g, text in files.items() if _names(text, name)]
            if users:
                said.append((piece, f"{name} of your {f} is used in {', '.join(users[:4])}: keep how it is called and what it returns"))
    fragments = [ContextFragment(kind="fact", content=text, token_estimate=len(text) // 4 + 1, source=w) for w, text in said]
    total = sum(f.token_estimate for f in fragments)
    return [f.content for f in ContextSelector(SymbolTable()).select_child_slice(
        fragments, " ".join([piece, *pieces[piece]]), min(1.0, TOKENS / total))] if total else []


def forget(program: str) -> None:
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
