"""Whether two pieces of one piece of work may change the same file.

Each piece's agent works alone, so a file two of them change is merged twice
and one of them is redone. The patterns are the program gate's own
(``axor_core.kernel.program_gate.matches``): what is there already is told by
the repository's files, what is still to be written by the patterns alone.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from itertools import combinations


def clash(pieces: Mapping[str, list[str]], files: Iterable[str] = ()) -> str:
    """Two pieces and a file, or two patterns, they have in common; "" when they share none."""
    from axor_core.kernel.program_gate import matches

    for f in files:
        both = [w for w, paths in pieces.items() if matches(f, paths)]
        if len(both) > 1:
            return f"{both[0]} and {both[1]} both change {f}"
    for (a, these), (b, those) in combinations(pieces.items(), 2):
        for p in these:
            for q in those:
                if meet(p, q):
                    return f"{a} and {b} could both change what {p} and {q} name" if p != q else f"{a} and {b} both change {p}"
    return ""


def _parts(pattern: str) -> list[str]:
    """``**/`` | ``**`` | ``*`` | ``?`` | one character, as the gate reads them."""
    out, i = [], 0
    while i < len(pattern):
        part = next((x for x in ("**/", "**") if pattern.startswith(x, i)), pattern[i])
        out.append(part)
        i += len(part)
    return out


# where a pattern stands: before part i, or inside the ``**/`` at i with a
# folder's name begun
_At = tuple[int, bool]


def _ways(parts: list[str], at: _At) -> tuple[list[_At], list[tuple[str, _At]]]:
    """Where it may stand without reading anything, and after one character:
    ("/", "" for any but a slash, "." for any, or the character itself)."""
    i, inside = at
    if i == len(parts):
        return [], []
    p, on = parts[i], (i + 1, False)
    if p == "**/":
        return ([] if inside else [on]), [(".", (i, True)), ("/", on)]
    if p == "**":
        return [on], [(".", at)]
    if p == "*":
        return [on], [("", at)]
    return [], [("" if p == "?" else p, on)]


def _same(a: str, b: str) -> bool:
    """Whether one character is both."""
    if a == "." or b == ".":
        return True
    if a == "" or b == "":
        return (a or b) != "/"
    return a == b


def meet(p: str, q: str) -> bool:
    """Whether some path is named by both patterns."""
    a, b = _parts(p), _parts(q)
    todo: list[tuple[_At, _At]] = [((0, False), (0, False))]
    seen = set(todo)
    while todo:
        x, y = todo.pop()
        if x == (len(a), False) and y == (len(b), False):
            return True
        (free_x, read_x), (free_y, read_y) = _ways(a, x), _ways(b, y)
        for nxt in (*((n, y) for n in free_x), *((x, n) for n in free_y),
                    *((n, m) for c, n in read_x for d, m in read_y if _same(c, d))):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return False
