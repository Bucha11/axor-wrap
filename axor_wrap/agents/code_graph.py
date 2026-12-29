"""Which files of a repository use what which others declare.

Read from what is committed, by a parser where there is one (Python,
TypeScript, JavaScript: ``tree-sitter``, of the ``plane`` extra) and by the
shape of the lines in every other language, or without the package. A file is
read once: what was found is kept by its blob in ``~/.axor/code-graph.db``.

An import is followed to the file it names, through those that only pass a name
on. Without one, a name says whose it is only when one file alone declares it.
Nothing here runs the code, so what is put together while it runs is not seen.
"""
from __future__ import annotations

import builtins
import functools
import json
import logging
import os
import posixpath
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from itertools import combinations, takewhile
from pathlib import Path
from typing import Any

from axor_wrap.agents import safe_git

log = logging.getLogger(__name__)
VERSION = 1                   # of what is kept of a file
KEPT = 300_000                # files kept, of all repositories
LARGEST = 500_000             # bytes of a file: what is larger was made by a program
HOW = 500                     # characters of one declaration
PROSE = (".md", ".rst", ".txt", ".json", ".jsonl", ".lock", ".csv", ".tsv", ".svg", ".xml", ".html", ".css", ".scss",
         ".snap", ".po", ".pem", ".ipynb", ".map")
SCRIPT = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
DECLARED = re.compile(
    r"^(?:(?:export|default|public|pub(?:\([a-z]+\))?|internal|abstract|final|sealed|data|open|async|static|unsafe)\s+)*"
    r"(?:def|class|function|func|fn|type|interface|struct|enum|trait|object|record|module)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w{3,})")
RETURNS = re.compile(r"^\s*(?:/?\*+\s*)?(?:(?:Returns|Yields|Raises):?\s*$|@returns?\b|:returns?:)")
# what every list, text or promise has too: ``x.get`` names nobody's own
MAP = 8_000                   # characters of the map one agent reads
STRONG = 3                    # names, and one in TENTH of what is declared, each of two pieces takes of the other
TENTH = 10
TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|[/._-])(test|spec)[._-]|[._-](test|spec)\.", re.IGNORECASE)
COMMON = frozenset(n for t in (dict, list, set, str, bytes, int, float, tuple) for n in dir(t)) | frozenset((
    "push", "shift", "unshift", "slice", "concat", "map", "filter", "forEach", "reduce", "some", "every", "includes", "find", "has",
    "indexOf", "then", "catch", "finally", "next", "call", "apply", "bind", "toString", "trim", "test", "exec", "match", "read",
    "write", "close", "open", "length", "size", "entries", "assign", "parse", "stringify", "log", "error", "warn", "info", "name"))

PYTHON = """
(function_definition) @def
(class_definition) @def
(import_statement) @import
(import_from_statement) @import
(module (expression_statement (assignment left: (identifier) @const)))
(attribute attribute: (identifier) @attr)
(call function: (identifier) @call)
(type (identifier) @call)
(class_definition superclasses: (argument_list (identifier) @call))
(parameters (identifier) @bound)
(default_parameter name: (identifier) @bound)
(typed_parameter (identifier) @bound)
(typed_default_parameter name: (identifier) @bound)
(assignment left: (identifier) @bound)
(for_statement left: (identifier) @bound)
"""
TYPESCRIPT = """
[(function_declaration) (generator_function_declaration) (function_signature) (class_declaration)
 (abstract_class_declaration) (interface_declaration) (type_alias_declaration) (enum_declaration)
 (method_definition) (abstract_method_signature) (method_signature) (public_field_definition)] @def
(lexical_declaration (variable_declarator) @def)
(variable_declaration (variable_declarator) @def)
(import_statement) @import
(export_statement source: (string)) @import
(call_expression function: [(import) (identifier)] @loader arguments: (arguments . (string) @loaded))
(member_expression property: (property_identifier) @attr)
(call_expression function: (identifier) @call)
(new_expression constructor: (identifier) @call)
(type_identifier) @call
(required_parameter pattern: (identifier) @bound)
(optional_parameter pattern: (identifier) @bound)
(shorthand_property_identifier_pattern) @bound
"""
TAGS = """
(jsx_opening_element name: (identifier) @call)
(jsx_self_closing_element name: (identifier) @call)
"""


@dataclass(frozen=True)
class Source:
    """One file: what it declares, takes and names."""
    lang: str = ""                                    # "py" | "ts" | "" (read by its lines)
    declared: Mapping[str, str] = field(default_factory=dict)        # {name: how}, a class's methods too
    taken: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (module, names of it): none for all of it, "*" for its names
    attrs: frozenset[str] = frozenset()               # x.<name>
    calls: frozenset[str] = frozenset()               # names it does not say where from

    def kept(self) -> str:
        return json.dumps([self.lang, dict(self.declared), self.taken, sorted(self.attrs), sorted(self.calls)])

    @staticmethod
    def of(kept: str) -> Source:
        lang, declared, taken, attrs, calls = json.loads(kept)
        return Source(lang, declared, tuple((m, tuple(n)) for m, n in taken), frozenset(attrs), frozenset(calls))


# ── one file ─────────────────────────────────────────────────────────────────

@functools.cache
def _parsers() -> dict[str, tuple[Any, Any]]:
    """{suffix: (parser, query)}; none without the package, or with one that works differently."""
    try:
        import tree_sitter as ts
        import tree_sitter_python
        import tree_sitter_typescript

        def ready(language: Any, query: str) -> tuple[Any, Any]:  # noqa: ANN401
            known = ts.Language(language)
            ts.QueryCursor  # noqa: B018  (since 0.25)
            return known, ts.Query(known, query)

        python = ready(tree_sitter_python.language(), PYTHON)
        plain = ready(tree_sitter_typescript.language_typescript(), TYPESCRIPT)
        tsx = ready(tree_sitter_typescript.language_tsx(), TYPESCRIPT + TAGS)
    except Exception as exc:  # noqa: BLE001 - any of it: the lines are read instead
        log.info("no parser for the code (%s): declarations are read by the shape of their lines", exc)
        return {}
    # ``<T>x`` is a cast in .ts and a tag in all the others
    return {".py": python, ".pyi": python, **{s: plain if s in (".ts", ".mts", ".cts") else tsx for s in SCRIPT}}


def read(name: str, text: str) -> Source:
    known = _parsers().get(posixpath.splitext(name)[1])
    if known is None:
        return Source("", _by_lines(text), (), frozenset(), frozenset(used(text)))
    import tree_sitter as ts

    root = ts.Parser(known[0]).parse(text.encode()).root_node
    got = ts.QueryCursor(known[1]).captures(root)
    python = name.endswith((".py", ".pyi"))
    declared: dict[str, str] = {}
    for node in got.get("def", ()):
        if (one := _declaration(node, python)) is not None:
            declared.setdefault(*one)
    for node in got.get("const", ()):
        declared.setdefault(_text(node), _line(node.parent))
    taken = [x for node in got.get("import", ()) for x in (_python_import(node) if python else _script_import(node))]
    # require("x"), import("x"); not every call with a text
    loaders = {n.end_byte for n in got.get("loader", ()) if _text(n) in ("require", "import")}
    taken += [(_text(n).strip("'\"`"), ()) for n in got.get("loaded", ()) if n.parent.start_byte in loaders]
    own = {*declared, *map(_text, got.get("bound", ())), *(n for _, names in taken for n in names)}
    return Source("py" if python else "ts", declared, tuple(taken), frozenset(map(_text, got.get("attr", ()))),
                  frozenset(map(_text, got.get("call", ()))) - own - (_BUILT_IN if python else frozenset()))


_BUILT_IN = frozenset(dir(builtins))
_NESTED = frozenset(("function_definition", "lambda", "function_declaration", "generator_function_declaration", "arrow_function",
                     "function_expression", "method_definition", "object"))
_CLASSES = frozenset(("class_definition", "class_declaration", "abstract_class_declaration", "interface_declaration"))


def _text(node: Any) -> str:  # noqa: ANN401
    return (node.text or b"").decode(errors="replace")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _line(node: Any) -> str:  # noqa: ANN401
    return _flat(_text(node).split("\n")[0])[:200]


def _declaration(node: Any, python: bool) -> tuple[str, str] | None:  # noqa: ANN401
    """(name, how it is declared and what it says it returns); None for what no other file can name."""
    named = node.child_by_field_name("name")
    if named is None or named.type in ("object_pattern", "array_pattern"):
        return None
    up = node.parent
    while up is not None and up.type not in _CLASSES:
        if up.type in _NESTED:
            return None
        up = up.parent
    inside = f"in {_text(up.child_by_field_name('name'))}: " if up is not None and up.child_by_field_name("name") else ""
    value = node.child_by_field_name("value")
    if node.type == "public_field_definition" and (value is None or value.type != "arrow_function"):
        return None
    body = (value if value is not None and value.type in ("arrow_function", "function_expression") else node) \
        .child_by_field_name("body")
    outer = node.parent if node.type == "variable_declarator" else node
    if outer.parent is not None and outer.parent.type == "export_statement":
        outer = outer.parent
    if node.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
        said = _flat(_text(outer))                    # what is in it is the contract
    elif body is None:
        said = _line(outer) if value is not None else _flat(_text(outer))
    else:
        said = _flat((outer.text or b"")[:body.start_byte - outer.start_byte].decode(errors="replace"))
    if python and body is not None:
        if node.type == "class_definition":           # a dataclass's fields
            said = " ".join([said, *(f"{_line(x)};" for s in body.named_children for x in s.named_children[:1]
                                     if x.type == "assignment" and x.child_by_field_name("type") is not None)])
        else:
            said = " ".join([said, *_returns(_text(body).splitlines()[:120])])
    elif not python and (before := outer.prev_named_sibling) is not None and before.type == "comment":
        said = " ".join([said, *_returns(_text(before).splitlines())])
    return _text(named), f"{inside}{said}"[:HOW]


def _returns(lines: list[str]) -> list[str]:
    """What a docstring says it returns."""
    at = next((k for k, x in enumerate(lines) if RETURNS.match(x)), None)
    return [] if at is None else [y.strip() for y in takewhile(lambda x: x.strip() not in ("", "*/", '"""', "'''"), lines[at:at + 6])
                                  if y.strip().strip("-")]


def _python_import(node: Any) -> list[tuple[str, tuple[str, ...]]]:  # noqa: ANN401
    def name(x: Any) -> str:  # noqa: ANN401
        return _text(x.child_by_field_name("name") if x.type == "aliased_import" else x)

    names = [name(x) for x in node.children_by_field_name("name")]
    if node.type == "import_statement":
        return [(n, ()) for n in names]
    star = any(x.type == "wildcard_import" for x in node.named_children)
    return [(_text(node.child_by_field_name("module_name")), ("*",) if star else tuple(names))]


def _script_import(node: Any) -> list[tuple[str, tuple[str, ...]]]:  # noqa: ANN401
    source = node.child_by_field_name("source")
    if source is None:
        return []
    names: list[str] = []
    todo = [x for x in node.named_children if x != source]
    while todo:
        x = todo.pop()
        if x.type in ("import_specifier", "export_specifier"):
            names.append(_text(x.child_by_field_name("name")))
        elif x.type == "identifier" and x.parent.type == "import_clause":
            names.append(_text(x))                    # the default, mostly under its own name
        else:
            todo += x.named_children
    if node.type == "export_statement" and not names:
        names = ["*"]
    return [(_text(source).strip("'\"`"), tuple(names))]


def _by_lines(text: str) -> dict[str, str]:
    """{name: how it is declared, and what it says it returns}, of any language
    that names them at the start of a line."""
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
        out[got[1]] = " ".join([*said, *_returns(body)])[:HOW]
    return out


def _compound(name: str) -> bool:
    return "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name) is not None


def used(text: str) -> set[str]:
    """The names a text uses; a plain word only where it is called or taken from somewhere."""
    return {w for w in re.findall(r"\w+", text) if _compound(w)} \
        | set(re.findall(r"\.(\w+)", text)) | set(re.findall(r"\b(\w+)[ \t]*\(", text)) \
        | {w for line in text.splitlines() if "import" in line for w in re.findall(r"\w+", line)}


# ── the repository ───────────────────────────────────────────────────────────

def _git(repo: Path, *args: str, said: str | None = None) -> bytes:
    got = safe_git.run(repo, *args, text=False, **({} if said is None else {"input": said.encode()}))
    if got.returncode:
        raise OSError(got.stderr.decode(errors="replace")[:200])
    return got.stdout


def _there(repo: Path, ref: str) -> dict[str, str]:
    """{file: its blob} of the code that is there, no links."""
    there = {}
    for line in _git(repo, "ls-tree", "-r", "-l", "-z", ref).decode(errors="replace").split("\0"):
        said, _, name = line.partition("\t")
        mode, kind, sha, size = (said.split() + [""] * 4)[:4]
        if kind == "blob" and mode != "120000" and int(size) <= LARGEST and not name.lower().endswith(PROSE):
            there[name] = sha
    return there


def _blobs(repo: Path, shas: list[str]) -> Iterable[tuple[str, bytes]]:
    for i in range(0, len(shas), 500):                # not a whole repository in memory
        raw, at = _git(repo, "cat-file", "--batch", said="".join(f"{s}\n" for s in shas[i:i + 500])), 0
        for sha in shas[i:i + 500]:
            end = raw.index(b"\n", at)
            size = int(raw[at:end].split()[-1])
            yield sha, raw[end + 1:end + 1 + size]
            at = end + size + 2


def store() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir() / "code-graph.db"


def _sources(repo: Path, there: dict[str, str]) -> dict[str, Source]:
    # what a file is read as goes by its name: the same blob may be both
    def key(name: str) -> str:
        suffix = posixpath.splitext(name)[1]
        return f"{VERSION}{suffix if suffix in _parsers() else ''}:{there[name]}"

    wanted = {key(f): f for f in there}
    got: dict[str, Source] = {}
    try:
        got = _recall(list(wanted))
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        log.warning("what was read of the code before is not to be had, it is read again: %s", exc)
    names: dict[str, list[str]] = {}
    for k, f in wanted.items():
        if k not in got:
            names.setdefault(there[f], []).append(k)
    new = {}
    for sha, raw in _blobs(repo, list(names)):
        text = "" if b"\0" in raw[:8000] else raw.decode(errors="replace")
        for k in names[sha]:
            new[k] = read(wanted[k], text) if text else Source()
    if new:
        try:
            _remember(new)
        except (sqlite3.Error, OSError) as exc:
            log.warning("what was read of the code could not be kept: %s", exc)
    return {f: got.get(k := key(f)) or new[k] for f in there}


def _open() -> sqlite3.Connection:
    path = store()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))      # it says how private code is declared
    db = sqlite3.connect(path, timeout=20)
    db.execute("CREATE TABLE IF NOT EXISTS files (key TEXT PRIMARY KEY, said TEXT NOT NULL)")
    return db


def _recall(keys: list[str]) -> dict[str, Source]:
    out: dict[str, Source] = {}
    with closing(_open()) as db:
        for i in range(0, len(keys), 500):
            some = keys[i:i + 500]
            out.update((k, Source.of(said)) for k, said in db.execute(
                f"SELECT key, said FROM files WHERE key IN ({','.join('?' * len(some))})", some))
    return out


def _remember(new: dict[str, Source]) -> None:
    with closing(_open()) as db, db:
        db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?)", [(k, s.kept()) for k, s in new.items()])
        db.execute("DELETE FROM files WHERE rowid <= (SELECT MAX(rowid) FROM files) - ?", (KEPT,))


class Graph:
    """``uses[f][g]``: the names ``f`` takes of what ``g`` declares; none when
    it only imports it."""

    def __init__(self, files: dict[str, Source]) -> None:
        self.files = files
        self.uses: dict[str, dict[str, set[str]]] = {f: {} for f in files}
        self._modules: dict[str, list[str]] = {}
        self._ends: dict[str, list[str]] = {}         # a script's path without its suffix, by its last part
        for f, s in files.items():
            if s.lang == "py":
                for name in self._names(f):
                    self._modules.setdefault(name, []).append(f)
            elif s.lang == "ts":
                stem = _stem(f)
                self._ends.setdefault(stem.rsplit("/", 1)[-1], []).append(f)
        self.where: dict[str, list[str]] = {}
        for f, s in files.items():
            for name in s.declared:
                self.where.setdefault(name, []).append(f)
        for f in files:
            self._link(f)
        self.users: dict[str, dict[str, set[str]]] = {}
        for f, others in self.uses.items():
            for g, names in others.items():
                self.users.setdefault(g, {})[f] = names

    def _names(self, f: str) -> list[str]:
        """The names a Python file is imported by: from its package's folder up."""
        parts = f.rsplit(".", 1)[0].split("/")
        if parts[-1] == "__init__":
            parts.pop()
        last = len(parts) - 1
        while last > 0 and "/".join([*parts[:last], "__init__.py"]) in self.files:
            last -= 1
        return [".".join(parts[i:]) for i in range(last + 1) if parts]

    def _module(self, f: str, module: str) -> str | None:
        """The file ``f`` means by ``module``."""
        if self.files[f].lang == "ts":
            return self._script(f, module)
        if module.startswith("."):
            rest = module.lstrip(".")
            base = posixpath.normpath(posixpath.join(posixpath.dirname(f), *[".."] * (len(module) - len(rest) - 1)))
            at = posixpath.normpath(posixpath.join(base, *rest.split(".")))
            return next((g for g in (f"{at}.py", f"{at}/__init__.py", f"{at}.pyi", "__init__.py" if at == "." else "")
                         if g in self.files), None)
        found = self._modules.get(module, [])
        if "." not in module:                         # ``json.py`` in some folder is not the json others import
            found = [g for g in found if g.endswith("/__init__.py") or _over(g, f)]
        return _nearest(f, found)

    def _script(self, f: str, module: str) -> str | None:
        if module.startswith("."):
            at = posixpath.normpath(posixpath.join(posixpath.dirname(f), module))
            bare = posixpath.splitext(at)[0] if at.endswith(SCRIPT) else at      # "./x.js" is x.ts before it is built
            return next((g for stem in (at, bare) for g in (stem, *(f"{stem}{s}" for s in (*SCRIPT, ".d.ts")),
                                                            *(f"{stem}/index{s}" for s in SCRIPT)) if g in self.files), None)
        # "@/lib/x", "app/lib/x": by the end of its path, when that is one file's
        want = _stem(re.sub(r"^[@~]/", "", module))
        if "/" not in module:
            return None
        ends = [g for g in (*self._ends.get(want.rsplit("/", 1)[-1], ()), *self._ends.get("index", ()))
                if f"/{_stem(g)}".endswith((f"/{want}", f"/{want}/index"))]
        return ends[0] if len(ends) == 1 else None

    def _declares(self, f: str, name: str, seen: set[str]) -> str | None:
        """The file that declares what ``f`` has under ``name``, through those that pass it on."""
        if name in self.files[f].declared:
            return f
        seen.add(f)
        for module, names in self.files[f].taken:
            if (name in names or "*" in names) and (g := self._module(f, module)) and g not in seen \
                    and (found := self._declares(g, name, seen)):
                return found
        return None

    def _link(self, f: str) -> None:
        s, to = self.files[f], self.uses[f]
        loose = set(s.calls)
        for module, names in s.taken:
            g = self._module(f, module)
            for name in names:
                if s.lang == "py" and name != "*" and (
                        sub := self._module(f, module + ("" if module.endswith(".") else ".") + name)):
                    to.setdefault(sub, set())
                elif g is None:
                    loose.add(name)
                elif name != "*" and (h := self._declares(g, name, set())):
                    to.setdefault(h, set()).add(name)
                else:
                    to.setdefault(g, set())
            if g is not None and not names:
                to.setdefault(g, set())
        to.pop(f, None)
        for g, names in to.items():
            names |= {n for n in s.attrs if n in self.files[g].declared and n not in COMMON}
        # nobody said where it is from: it is whose it can only be
        for name in loose | {n for n in s.attrs if _compound(n)}:
            only = self.where.get(name, ())
            if len(only) != 1 or only[0] == f or len(name) < 4 or name in COMMON:
                continue
            theirs = self.files[only[0]]
            # another language's name is another's; what is no class's is imported where it is taken from a module
            if s.lang and theirs.lang and (s.lang != theirs.lang or name not in loose and not theirs.declared[name].startswith("in ")):
                continue
            to.setdefault(only[0], set()).add(name)


def _stem(f: str) -> str:
    return re.sub(r"(\.d)?\.[a-z]+$", "", f) if f.endswith(SCRIPT) else f


def _over(g: str, f: str) -> bool:
    """Whether ``g`` lies in a folder ``f`` is in, or in its ``src``."""
    folder = posixpath.dirname(g)
    folder = posixpath.dirname(folder) if posixpath.basename(folder) in ("src", "lib") else folder
    return not folder or f.startswith(f"{folder}/")


def _nearest(f: str, found: list[str]) -> str | None:
    def shared(g: str) -> int:
        return len(posixpath.commonprefix([f.split("/"), g.split("/")]))

    return min(found, key=lambda g: (-shared(g), len(g), g)) if found else None


@functools.lru_cache(maxsize=4)
def _graph(repo: str, _tree: str) -> Graph:
    return Graph(_sources(Path(repo), _there(Path(repo), _tree)))


def seen(work: Path, ref: str = "HEAD") -> Graph | None:
    """:func:`graph`, or None where it cannot be had: the work goes on without."""
    try:
        return graph(work, ref)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("which file uses which could not be read: %s", exc)
        return None


def graph(repo: Path, ref: str) -> Graph:
    """Of what is committed at ``ref``; OSError when that cannot be read."""
    return _graph(str(repo), _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}").decode().strip())


def beside(repo: Path, ref: str, mine: str, is_mine: Callable[[str], bool]) -> Graph:
    """:func:`graph` of ``ref`` with one piece's own files as they are at ``mine``."""
    there = {f: b for f, b in _there(repo, ref).items() if not is_mine(f)}
    return Graph(_sources(repo, there | {f: b for f, b in _there(repo, mine).items() if is_mine(f)}))


# ── what is told of it ───────────────────────────────────────────────────────

def _some(names: Iterable[str], most: int) -> str:
    names = list(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def outline(known: Graph, text: str, most: int = MAP) -> str:
    """The map for one who cuts the work ``text`` asks for: a line a file, those
    it names and their neighbours first, then those that most others use."""
    code = {f for f, s in known.files.items() if s.declared and not TEST.search(f)}
    if len(code) < 2:
        return ""
    words, paths = used(text), set(re.findall(r"[\w./-]+\.\w+", text))
    named = {f for f in code if any(f"/{f}".endswith(f"/{p.lstrip('./')}") for p in paths)} \
        | {known.where[w][0] for w in words if len(known.where.get(w, ())) == 1 and w not in COMMON}
    near = {g for f in named for g in (*known.uses.get(f, ()), *known.users.get(f, ()))}
    order = sorted(code, key=lambda f: (f not in named, f not in near, -len(known.users.get(f, ())), f))
    lines, size = [], 0
    for f in order:
        to, by = known.uses[f], known.users.get(f, {})
        uses = sorted((g for g in to if g in code), key=lambda g: (-len(to[g]), g))
        taken = [n for names in by.values() for n in names]       # what others take of it says most of what it is
        own = sorted((n for n in known.files[f].declared if not n.startswith("__")), key=lambda n: (-taken.count(n), n.startswith("_")))
        line = f"{f} declares {_some(own, 6)}"
        if uses:
            line += "; uses " + _some((f"{g} (which uses it too)" if g in by else g for g in uses), 5)
        if users := sorted(g for g in by if g in code and g not in to):
            line += f"; used by {_some(users, 4)}"
        if size + len(line) > most:
            break
        lines.append(line)
        size += len(line) + 1
    left = f"\n({len(order) - len(lines)} more files are not in this list)" if len(order) > len(lines) else ""
    return "which file uses which now, read from the code:\n" + "\n".join(lines) + left


def tangled(known: Graph, pieces: Mapping[str, list[str]]) -> str:
    """Two pieces that each take much of what the other declares, or ""."""
    from axor_core.kernel.program_gate import matches

    of: dict[str, str] = {}
    for f in known.files:
        if not TEST.search(f) and (w := next((w for w, paths in pieces.items() if matches(f, paths)), None)):
            of[f] = w
    takes: dict[tuple[str, str], set[str]] = {}
    for f, w in of.items():
        for g, names in known.uses[f].items():
            if of.get(g, w) != w:
                takes.setdefault((w, of[g]), set()).update(names)
    size = {w: sum(len(known.files[f].declared) for f, v in of.items() if v == w) for w in pieces}
    for a, b in combinations(pieces, 2):
        ab, ba = takes.get((a, b), set()), takes.get((b, a), set())
        if len(ab) >= max(STRONG, size[b] / TENTH) and len(ba) >= max(STRONG, size[a] / TENTH):
            return f"{a} uses {_some(sorted(ab), 4)} of {b}, and {b} uses {_some(sorted(ba), 4)} of {a}"
    return ""


def seams(known: Graph, pieces: Mapping[str, list[str]], most: int = 12) -> list[str]:
    """Where pieces meet: what the files of one take of another's, for who looks at the whole."""
    from axor_core.kernel.program_gate import matches

    of = {f: w for f in known.files if not TEST.search(f) for w, paths in pieces.items() if matches(f, paths)}
    said = [f"{of[f]}'s {f} uses {_some(sorted(names), 5)} of {of[g]}'s {g}" for f in sorted(of)
            for g, names in sorted(known.uses[f].items()) if names and of.get(g, of[f]) != of[f]]
    return said[:most] + ([f"and {len(said) - most} more"] if len(said) > most else [])
