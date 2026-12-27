"""What an agent of a program is told of its neighbours' pieces.

Contracts, taken by code from the branch all pieces go into (agents/code_graph):
how what its files use is declared in the files of the others, who among them
uses what its own files declare, and which files of nobody's (examples, tests)
do. Nothing the root said or thought is in it; what the issue
asks, its own part and the facts of the last checkpoint are in the task itself.
Cut to a budget by the kernel's rule for a child (ContextSelector.
select_child_slice) and sent in the signed envelope, so an agent on another
machine gets it as well.

What is not declared yet has only the task's words. It all came of a task from
outside: it is handed as marked data.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from axor_wrap.agents import code_graph
from axor_wrap.agents.code_graph import TEST

TOKENS = 3_000                # of context with one task
SHOWN = 12                    # files outside all pieces named to one agent


def _pieces(known: code_graph.Graph, pieces: dict[str, list[str]]) -> dict[str, str]:
    """{file: whose it is} of what is there now, without the tests."""
    from axor_core.kernel.program_gate import matches

    return {f: w for w, paths in pieces.items() for f in known.files if not TEST.search(f) and matches(f, paths)}


def owners(repo: Path, ref: str, pieces: dict[str, list[str]], text: str) -> set[str]:
    """The pieces whose files declare what ``text`` names: what others say of it is a guess."""
    known, named = code_graph.graph(repo, ref), code_graph.used(text)
    return {w for f, w in _pieces(known, pieces).items() if named & known.files[f].declared.keys()}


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


def handed(repo: Path, ref: str, pieces: dict[str, list[str]], piece: str) -> list[str]:
    """The slice for ``piece`` of ``pieces`` ({id: the files it changes})."""
    from axor_core.context.selector import ContextSelector
    from axor_core.context.symbol_table import SymbolTable
    from axor_core.contracts.context import ContextFragment
    from axor_core.kernel.program_gate import matches

    if len(pieces) < 2:
        return []
    known = code_graph.graph(repo, ref)
    of = _pieces(known, pieces)
    mine = [f for f, w in of.items() if w == piece]
    needs: dict[str, set[str]] = {}
    for f in mine:
        for g, names in known.uses[f].items():
            if of.get(g, piece) != piece:
                needs.setdefault(g, set()).update(names)
    said = [(of[g], f"{g} (piece {of[g]}): {how}") for g in sorted(needs)
            for name, how in known.files[g].declared.items() if name in needs[g]]
    shown: dict[str, int] = {}
    taken = [q for paths in pieces.values() for q in paths]
    for f in mine:
        by = known.users.get(f, {})
        for name in known.files[f].declared:
            if users := [g for g in sorted(by) if name in by[g] and of.get(g, piece) != piece]:
                said.append((piece, f"{name} of your {f} is used in {', '.join(users[:4])}: keep how it is called and what it returns"))
        for g, names in by.items():
            if names and not matches(g, taken):
                shown[g] = shown.get(g, 0) + len(names)
    fragments = [ContextFragment(kind="fact", content=text, token_estimate=len(text) // 4 + 1, source=w) for w, text in said]
    if shown:
        most = sorted(shown, key=lambda g: (-shown[g], g))[:SHOWN]
        text = (f"files that are nobody's piece use what yours declare: {', '.join(most)}. What they show "
                "of it must hold: run those that are tests or examples; what needs another's piece fails until it is in")
        # one line for all of them: it goes in before the single contracts
        fragments.append(ContextFragment(kind="fact", content=text, token_estimate=len(text) // 4 + 1, source=piece, relevance=2.0))
    total = sum(f.token_estimate for f in fragments)
    return [f.content for f in ContextSelector(SymbolTable()).select_child_slice(
        fragments, " ".join([piece, *pieces[piece]]), min(1.0, TOKENS / total))] if total else []
