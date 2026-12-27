"""Which file uses which, read from the code: with a parser, and without."""
from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext

import pytest

from axor_wrap.agents import code_graph, factory_leg, factory_plan, program_context


@pytest.fixture
def made(tmp_path):
    code_graph._graph.cache_clear()
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def commit(**files):
        for name, text in files.pop("of", files).items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        for args in (["add", "-A"], ["-c", "user.name=a", "-c", "user.email=a@b.invalid", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        return code_graph.graph(repo, "HEAD")

    commit.repo = repo
    return commit


@pytest.fixture
def by_lines(monkeypatch):
    monkeypatch.setattr(code_graph, "_parsers", dict)


def test_the_parsers_are_there():
    """The queries fit the grammars installed: else all is quietly read by its lines."""
    assert {".py", ".ts", ".tsx", ".js", ".mjs"} <= code_graph._parsers().keys()


PY = {
    "app/__init__.py": "",
    "app/store/__init__.py": "from .tree import Store, span as grow\nfrom .odd import *\n",
    "app/store/tree.py": '''
import os
LIMIT = 5

@cached
class Store(Base):
    size: int = 3
    name: str

    async def save_all(self, x: int,
                       y=None) -> int:
        """Saves.

        Returns
        -------
        int
            how many
        """
        def inner(): pass

    def get(self): pass

if LIMIT:
    def span(a): pass
''',
    "app/store/odd.py": "def wide(z): return z\n",
    "app/ui.py": "from app.store import Store, wide\nfrom app import far\nimport json\n"
                 "def show(s: Store, handler):\n    s.save_all(1); s.get(); far.away(); handler(); open('x')\n",
    "app/far.py": "def away(): pass\ndef unused(): pass\n",
    "app/other.py": "def handler(): pass\ndef take(s):\n    return s.save_all(2) + s.away\n",
    "tools/json.py": "def dumps(x): pass\n",
    "tools/run.py": "import json\njson.dumps(1)\n",
}


def test_python_is_read_through_its_imports_methods_and_what_passes_a_name_on(made):
    g = made(of=PY)
    tree = g.files["app/store/tree.py"].declared
    assert set(tree) == {"Store", "save_all", "get", "span", "LIMIT"}         # what is in a function is nobody else's
    assert tree["Store"] == "class Store(Base): size: int = 3; name: str;"
    assert tree["save_all"] == "in Store: async def save_all(self, x: int, y=None) -> int: Returns int how many"
    assert g.uses["app/ui.py"] == {"app/store/tree.py": {"Store", "save_all"}, "app/store/odd.py": {"wide"},
                                   "app/far.py": {"away"}}       # ``get`` is every dict's; ``handler`` its own; json the library's
    # it says not where its ``s`` is from: only one class has a save_all, and ``away`` is a plain word
    assert g.uses["app/other.py"] == {"app/store/tree.py": {"save_all"}}
    assert g.uses["tools/run.py"] == {"tools/json.py": {"dumps"}}


TS = {
    "web/src/api.ts": '''
/**
 * Loads one.
 * @returns the view
 */
export const loadOne = async (id: string): Promise<View> => { return go(id) }
export interface View { id: string; at?: number }
export type Way = "a" | "b"
export const LIMIT = 5, OTHER = 6
export class Client { private send = (x: string) => x; close(): void {} fetchAll(n: number): View[] { return [] } }
const odd = <View>x
''',
    "web/src/lib/index.ts": "export * from '../api'\nexport { Button as Press } from './button'\n",
    "web/src/lib/button.tsx": "export default function Button(p: { on: () => void }) { return <b onClick={p.on}/> }\n",
    "web/src/page.tsx": "import React from 'react'\nimport { loadOne, type View } from './lib'\nimport Button from '@/lib/button'\n"
                        "import './side.js'\nexport function Page() { c.fetchAll(1); return <Button on={() => loadOne('1')}/> }\n",
    "web/src/side.ts": "const { send } = require('./api.js')\nconst late = import('./page')\nother('./lib/button')\n",
}


def test_typescript_is_read_with_its_arrows_types_and_files_that_only_pass_on(made):
    g = made(of=TS)
    api = g.files["web/src/api.ts"].declared
    assert api["loadOne"] == "export const loadOne = async (id: string): Promise<View> => @returns the view".replace(
        "@returns", "* @returns")
    assert api["View"] == "export interface View { id: string; at?: number }" and api["Way"] == 'export type Way = "a" | "b"'
    assert api["LIMIT"] == "export const LIMIT = 5, OTHER = 6" and "OTHER" in api and "odd" in api
    assert api["fetchAll"] == "in Client: fetchAll(n: number): View[]" and "send" in api
    assert g.uses["web/src/page.tsx"] == {"web/src/api.ts": {"loadOne", "View", "fetchAll"}, "web/src/side.ts": set(),
                                          "web/src/lib/button.tsx": {"Button"}}
    assert g.uses["web/src/side.ts"].keys() == {"web/src/api.ts", "web/src/page.tsx"}


def test_files_that_import_each_other_end(made):
    g = made(of={"p/__init__.py": "from p.a import *\nfrom p.b import nowhere\n", "p/a.py": "from p.b import *\nfrom p import nowhere\ndef one(): two()\n",
                 "p/b.py": "from p.a import *\nfrom p import nowhere\ndef two(): one()\n",
                 "x.ts": "export * from './y'\nimport {gone} from './y'\n", "y.ts": "export * from './x'\nimport {gone} from './x'\n"})
    assert "p/b.py" in g.uses["p/a.py"] and "p/a.py" in g.uses["p/b.py"] and "y.ts" in g.uses["x.ts"]
    assert "p/b.py (which uses it too)" in code_graph.outline(g, "")


def test_a_file_with_an_error_in_it_still_says_what_can_be_read(made):
    g = made(of={"a.py": "def fine_one(x): return x\n\ndef broken(:\n  <<<<<<< HEAD\nclass After: pass\n", "b.py": "from a import fine_one\nfine_one(1)\n",
                 "c.ts": "export function good(a: string) { return a }\nexport const = = {{{\n", "d.ts": "import { good } from './c'\n",
                 "bin.py": "x = 1\0\0", "e.py": "\ufeff# \udce9".encode("utf-8", "ignore").decode()})
    assert g.uses["b.py"] == {"a.py": {"fine_one"}} and g.uses["d.ts"] == {"c.ts": {"good"}}
    assert not g.files["bin.py"].declared


def test_another_language_and_a_machine_without_the_parsers_are_read_by_their_lines(made, by_lines):
    g = made(of={"a.go": "package a\nfunc SpanTree(g Graph) int {\n", "b.go": "package a\nfunc run() { SpanTree(x) }\n",
                 "c.py": "def lay_out(\n    a,\n):\n    pass\n", "d.py": "lay_out(1)\n", "n.md": "SpanTree\n"})
    assert g.uses["b.go"] == {"a.go": {"SpanTree"}} and g.uses["d.py"] == {"c.py": {"lay_out"}}
    assert g.files["c.py"].declared == {"lay_out": "def lay_out( a, ):"} and "n.md" not in g.files


def test_a_file_is_read_once_whatever_its_name_and_a_broken_store_costs_only_time(made, monkeypatch):
    reads, read = [], code_graph.read
    monkeypatch.setattr(code_graph, "read", lambda name, text: reads.append(name) or read(name, text))
    first = made(of={"a.py": "def one_of(): pass\n", "b.py": "from a import one_of\n", "c.ts": "def one_of(): pass\n"})
    assert sorted(reads) == ["a.py", "b.py", "c.ts"]                   # the same text in another language is another file
    code_graph._graph.cache_clear()
    again = made(of={"d.py": "from a import one_of\n", "moved/b.py": "x = 1\n"})
    assert reads[3:] == ["moved/b.py"] and again.uses["d.py"] == first.uses["b.py"] == {"a.py": {"one_of"}}
    code_graph.store().write_bytes(b"not a database" * 100)
    code_graph._graph.cache_clear()
    assert made(of={"e.py": "y = 1\n"}).uses["b.py"] == first.uses["b.py"]


def test_a_large_repository_is_mapped_within_what_an_agent_reads(made):
    files = {f"pkg/m{i}.py": f"from pkg.m{i // 2} import work_{i // 2}\ndef work_{i}(): work_{i // 2}()\n" for i in range(1, 3000)}
    g = made(of={"pkg/__init__.py": "", "pkg/m0.py": "def work_0(): pass\n", **files})
    said = code_graph.outline(g, "Mend work_2741, see `pkg/m17.py`.")
    assert len(said) < code_graph.MAP + 200 and "more files are not in this list" in said
    lines = said.splitlines()[1:]
    assert {x.split()[0] for x in lines[:2]} == {"pkg/m17.py", "pkg/m2741.py"}               # what it names, then what is next to it
    assert {"pkg/m8.py", "pkg/m34.py", "pkg/m35.py", "pkg/m1370.py"} <= {x.split()[0] for x in lines[2:8]}


TIED = {"a/x.py": "from b.y import b1, b2, b3\ndef a1(): b1()\ndef a2(): b2()\ndef a3(): b3()\n",
        "b/y.py": "def b1():\n    from a.x import a1, a2, a3\ndef b2(): pass\ndef b3(): pass\n",
        "c/z.py": "from a.x import a1, a2, a3\ndef c1(): pass\n", "tests/test_c.py": "from c.z import c1\n"}


def test_two_pieces_that_need_one_another_are_named_and_one_way_is_fine(made):
    g = made(of=TIED)
    assert code_graph.tangled(g, {"a": ["a/**"], "b": ["b/**"]}) == "a uses b1, b2, b3 of b, and b uses a1, a2, a3 of a"
    assert code_graph.tangled(g, {"a": ["a/**", "b/**"], "c": ["c/**", "tests/**"]}) == ""
    # what two whole packages have in common is little of either
    g = made(of={"b/more.py": "".join(f"def more_{i}(): pass\n" for i in range(40))})
    assert code_graph.tangled(g, {"a": ["a/**"], "b": ["b/**"]}) == ""


ROUTE = [{"id": "all", "goal": "g", "world": [{"kind": "tests_pass", "args": {}}], "outputs": [], "questions": []}]
APART = [{"id": "a", "does": "x", "paths": ["a/**"]}, {"id": "b", "does": "y", "paths": ["b/**"]}]
ONE = [{"id": "ab", "does": "x", "paths": ["a/**", "b/**"]}, {"id": "c", "does": "y", "paths": ["c/**"]}]


@pytest.mark.parametrize("then, ids", [(ONE, ["ab", "c"]), (APART, ["a", "b"]), (None, ["a", "b"])])
def test_the_lead_has_the_map_and_hears_once_that_its_pieces_need_one_another(made, monkeypatch, then, ids):
    made(of=TIED)
    monkeypatch.setattr(factory_plan, "worktree", lambda *_a: nullcontext(made.repo))
    monkeypatch.setattr(factory_plan, "heard_outside", lambda _w: False)
    asked, answers = [], [json.dumps({"parts": APART}), *[json.dumps({"parts": then}) if then else "no idea"] * 2]
    monkeypatch.setattr(factory_leg, "ask_once", lambda _a, prompt, *_r, **_k: asked.append(prompt) or answers.pop(0))
    got = factory_leg.leg({"checkout": "c", "branch": "b", "program": "p", "agent": "claude-code", "most": 3, "route": ROUTE,
                           "at": 0, "facts": [], "text": "t"})
    assert "a/x.py declares a1, a2, a3; uses b/y.py (which uses it too)" in asked[0] and "Nothing is done yet." in asked[0]
    assert "a uses b1, b2, b3 of b" in asked[1] and [p["id"] for p in got["parts"]] == ids


def test_a_planner_that_cuts_what_belongs_together_leaves_it_to_the_lead(made, monkeypatch):
    made(of=TIED)
    asked = []

    def ask(_agent, prompt, *_r, **_k):
        asked.append(prompt)
        return json.dumps({"way": "swarm", "why": "w", "route": ROUTE, "cut": {"parts": cut}})

    monkeypatch.setattr(factory_plan, "ask_once", ask)
    monkeypatch.setattr(factory_plan, "worktree", lambda *_a: nullcontext(made.repo))
    monkeypatch.setattr(factory_plan, "heard_outside", lambda _w: False)
    job = {"checkout": "c", "base": "main", "repo": "a/b", "program": "p", "agent": "claude-code", "text": "t", "swarm": "cut", "most": 3}
    for cut, kept in ((APART, False), (ONE, True)):
        got = factory_plan.decide({**job, "ways": ["swarm"]})
        assert ("cut" in got) is kept and "a/x.py declares" in asked[-1]
    factory_plan.read(json.dumps({"way": "tree", "why": "w", "route": ROUTE}))
    cut = ONE
    monkeypatch.setattr(code_graph, "graph", lambda *_a: (_ for _ in ()).throw(OSError("no git")))
    assert "cut" in factory_plan.decide({**job, "ways": ["swarm"]}) and "BEGIN MAP" not in asked[-1]


def test_a_neighbour_is_told_of_methods_and_arrows(made):
    made(of={**PY, **TS})
    pieces = {"ui": ["app/ui.py", "web/src/page.tsx"], "rest": ["app/store/**", "web/src/api.ts"]}
    said = program_context.handed(made.repo, "HEAD", pieces, "ui")
    assert any(x.startswith("app/store/tree.py (piece rest): in Store: async def save_all(self") for x in said)
    assert any(x.startswith("web/src/api.ts (piece rest): export const loadOne = async") for x in said)
    assert any("app/other.py" in x for x in program_context.handed(made.repo, "HEAD", pieces, "rest"))
