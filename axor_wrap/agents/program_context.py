"""What an agent's code uses of the others' files, and is declared otherwise by now.

Taken by code from the branch all pieces go into (agents/code_graph): nobody
writes it and no agent reads it first. agents/live tells it to the agent, and
whose a question of a checkpoint is goes by it too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from axor_wrap.agents import code_graph

TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|[/._-])(test|spec)[._-]|[._-](test|spec)\.", re.IGNORECASE)


def owners(repo: Path, ref: str, pieces: dict[str, list[str]], text: str) -> set[str]:
    """The pieces whose files at ``ref`` declare what ``text`` names, tests aside:
    what the others say of it is a guess (agents/probing)."""
    from axor_core.kernel.program_gate import matches

    known, named = code_graph.graph(repo, ref), code_graph.used(text)
    return {w for w, paths in pieces.items() for f, src in known.files.items()
            if not TEST.search(f) and matches(f, paths) and named & src.declared.keys()}


@dataclass(frozen=True)
class Moved:
    """One name a piece uses of another's file, declared otherwise than before."""
    file: str
    name: str
    was: str | None
    now: str | None
    users: tuple[str, ...]


def moved(repo: Path, old: str, new: str, mine: str, paths: list[str]) -> list[Moved]:
    """What the files of ``paths``, as they are at ``mine``, use of the rest and
    is declared otherwise at ``new`` than at ``old``."""
    from axor_core.kernel.program_gate import matches

    def is_mine(f: str) -> bool:
        return matches(f, paths)

    before, after = (code_graph.beside(repo, ref, mine, is_mine) for ref in (old, new))
    used: dict[tuple[str, str], set[str]] = {}
    for known in (before, after):
        for f, others in known.uses.items():
            for g, names in others.items() if is_mine(f) else ():
                for name in names if not is_mine(g) else ():
                    used.setdefault((g, name), set()).add(f)

    def said(known: code_graph.Graph, g: str, name: str) -> str | None:
        return known.files[g].declared.get(name) if g in known.files else None

    return [Moved(g, name, was, now, tuple(sorted(users))) for (g, name), users in sorted(used.items())
            if (was := said(before, g, name)) != (now := said(after, g, name))]
