"""What an agent of a program is told of its neighbours' pieces.

Contracts, taken by code from the branch all pieces go into: how what its files
name is declared in the files of the others, and who among them names what its
own files declare, and which files of nobody's (examples, tests) do. Nothing the root said or thought is in it; what the issue
asks, its own part and the facts of the last checkpoint are in the task itself.
Cut to a budget by the kernel's rule for a child (ContextSelector.
select_child_slice) and sent in the signed envelope, so an agent on another
machine gets it as well.

Declarations are read by their shape, not parsed: any language that names them
at the start of a line. What is not declared yet has only the task's words.
It all came of a task from outside: it is handed as marked data.
"""
from __future__ import annotations

import re
import subprocess
from collections import Counter
from itertools import takewhile
from pathlib import Path

TOKENS = 3_000                # of context with one task
SHOWN = 12                    # files outside all pieces named to one agent
LARGEST = 500_000             # bytes of a file: what is larger was made by a program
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


def _there(repo: Path, ref: str) -> dict[str, str]:
    """{file: its blob} of what is there now."""
    there = {}
    for line in _git(repo, "ls-tree", "-r", "-l", "-z", ref).decode(errors="replace").split("\0"):
        said, _, name = line.partition("\t")
        _, kind, sha, size = (said.split() + [""] * 4)[:4]
        if kind == "blob" and int(size) <= LARGEST:
            there[name] = sha
    return there


def _texts(repo: Path, blobs: dict[str, str]) -> dict[str, str]:
    raw, at, out = _git(repo, "cat-file", "--batch", said="".join(f"{sha}\n" for sha in blobs.values())), 0, {}
    for f in blobs:
        end = raw.index(b"\n", at)
        size = int(raw[at:end].split()[-1])
        out[f] = raw[end + 1:end + 1 + size].decode(errors="replace")
        at = end + size + 2
    return out


def _files(repo: Path, ref: str, pieces: dict[str, list[str]]) -> dict[str, dict[str, str]]:
    """{piece: {file: text}} of what is there now, without the tests."""
    from axor_core.kernel.program_gate import matches

    there = {f: sha for f, sha in _there(repo, ref).items() if not TEST.search(f)}
    of = {f: w for w, paths in pieces.items() for f in there if matches(f, paths)}
    out: dict[str, dict[str, str]] = {w: {} for w in pieces}
    for f, text in _texts(repo, {f: there[f] for f in of}).items():
        out[of[f]][f] = text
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


def _used(text: str) -> set[str]:
    """The names ``text`` uses; a plain word only where it is called or taken from somewhere."""
    return {w for w in re.findall(r"\w+", text) if "_" in w.strip("_") or re.search(r"[a-z][A-Z]", w)} \
        | set(re.findall(r"\.(\w+)", text)) | set(re.findall(r"\b(\w+)[ \t]*\(", text)) \
        | {w for line in text.splitlines() if "import" in line for w in re.findall(r"\w+", line)}


def owners(repo: Path, ref: str, pieces: dict[str, list[str]], text: str) -> set[str]:
    """The pieces whose files declare what ``text`` names: what others say of it is a guess."""
    named = _used(text)
    return {w for w, files in _files(repo, ref, pieces).items() if any(named & _declared(t).keys() for t in files.values())}


def _users(repo: Path, ref: str, names: set[str], taken: list[str]) -> list[str]:
    """The files outside ``taken`` that use any of ``names``, those that use most of them first."""
    from axor_core.kernel.program_gate import matches

    if not names:
        return []
    found = _git(repo, "grep", "--no-color", "-IlwFz", "-f", "-", ref, said="\n".join(names), ok=(0, 1))
    named = {x.removeprefix(f"{ref}:") for x in found.decode(errors="replace").split("\0")}
    # prose that names it runs nothing
    texts = _texts(repo, {f: sha for f, sha in _there(repo, ref).items()
                          if f in named and not f.endswith((".md", ".rst", ".txt")) and not matches(f, taken)})
    uses = {f: len(_used(text) & names) for f, text in texts.items()}
    return sorted((f for f, n in uses.items() if n), key=lambda f: (-uses[f], f))[:SHOWN]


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
    used = {f: _used(text) for files in texts.values() for f, text in files.items()}
    mine = set().union(*(used[f] for f in texts[piece]))
    said = [(w, f"{f} (piece {w}): {how}") for w, f, name, how in known
            if w != piece and several[name] < 2 and name in mine]
    for w, f, name, _ in known:
        if w == piece and several[name] < 2:
            users = [g for other, files in texts.items() if other != piece for g in files if name in used[g]]
            if users:
                said.append((piece, f"{name} of your {f} is used in {', '.join(users[:4])}: keep how it is called and what it returns"))
    fragments = [ContextFragment(kind="fact", content=text, token_estimate=len(text) // 4 + 1, source=w) for w, text in said]
    own = {name for w, _, name, _ in known if w == piece and several[name] < 2}
    if shown := _users(repo, ref, own, [q for paths in pieces.values() for q in paths]):
        text = (f"files that are nobody's piece use what yours declare: {', '.join(shown)}. What they show "
                "of it must hold: run those that are tests or examples; what needs another's piece fails until it is in")
        # one line for all of them: it goes in before the single contracts
        fragments.append(ContextFragment(kind="fact", content=text, token_estimate=len(text) // 4 + 1, source=piece, relevance=2.0))
    total = sum(f.token_estimate for f in fragments)
    return [f.content for f in ContextSelector(SymbolTable()).select_child_slice(
        fragments, " ".join([piece, *pieces[piece]]), min(1.0, TOKENS / total))] if total else []
