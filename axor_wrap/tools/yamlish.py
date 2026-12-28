"""The little YAML that Gnomish's files are written in, read and edited by line.

No YAML library is a dependency of axor-wrap, and an edit has to keep the
person's comments and layout as they wrote them (Gnomish does the same to its
own project files). Block maps, block lists, scalars and one-line flow lists:
what ``project.yaml`` and ``pipeline.yaml`` hold. Anything else is read as text.
"""
from __future__ import annotations

import re
from typing import Any

_KEY = re.compile(r"^(?P<indent> *)(?P<key>[^\s#:'\"][^:#]*?|'[^']*'|\"[^\"]*\")\s*:(?:\s+(?P<value>.*?))?\s*$")
_ITEM = re.compile(r"^(?P<indent> *)-(?:\s+(?P<value>.*?))?\s*$")


def _strip(line: str) -> str:
    """The line without its comment: a # at the start or after a space, outside quotes."""
    quote = ""
    for i, c in enumerate(line):
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def scalar(text: str) -> Any:  # noqa: ANN401
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        return [scalar(x) for x in text[1:-1].split(",") if x.strip()]
    if text in ("{}",):
        return {}
    return text


def _lines(text: str) -> list[tuple[int, str]]:
    out = []
    for raw in text.splitlines():
        line = _strip(raw.replace("\t", "  "))
        if line.strip() and not line.lstrip().startswith("---"):
            out.append((len(line) - len(line.lstrip(" ")), line))
    return out


def load(text: str) -> Any:  # noqa: ANN401
    """The document as dicts, lists and strings."""
    lines = _lines(text)
    got, _ = _block(lines, 0, lines[0][0] if lines else 0)
    return got


def _block(lines: list[tuple[int, str]], at: int, indent: int) -> tuple[Any, int]:  # noqa: ANN401
    if at >= len(lines):
        return None, at
    if _ITEM.match(lines[at][1]) and lines[at][0] == indent:
        items: list[Any] = []
        while at < len(lines) and lines[at][0] == indent and (m := _ITEM.match(lines[at][1])):
            value, at = m.group("value"), at + 1
            if value and _KEY.match(" " * (indent + 2) + value):
                # "- key: value" begins a map whose keys line up after the dash
                sub = [(indent + 2, " " * (indent + 2) + value)]
                while at < len(lines) and lines[at][0] > indent:
                    sub.append(lines[at])
                    at += 1
                items.append(_block(sub, 0, indent + 2)[0])
            elif value:
                items.append(scalar(value))
            elif at < len(lines) and lines[at][0] > indent:
                got, at = _block(lines, at, lines[at][0])
                items.append(got)
            else:
                items.append(None)
        return items, at
    out: dict[str, Any] = {}
    while at < len(lines) and lines[at][0] == indent:
        m = _KEY.match(lines[at][1])
        if not m:
            return out, at + 1
        key, value, at = str(scalar(m.group("key"))), m.group("value"), at + 1
        if value not in (None, "") and value not in ("|", ">", "|-", ">-"):
            out[key] = scalar(value)
        elif at < len(lines) and (lines[at][0] > indent or (lines[at][0] == indent and _ITEM.match(lines[at][1]))):
            out[key], at = _block(lines, at, lines[at][0])
        else:
            out[key] = None
    return out, at


def get(doc: Any, *path: str) -> Any:  # noqa: ANN401
    for key in path:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(key)
    return doc


# ── edits that keep every other line ──

def _span(lines: list[str], path: tuple[str, ...]) -> tuple[int, int, int] | None:
    """(the key's line, its indent, the line after its block) of a block map key."""
    start, end, indent = 0, len(lines), -1
    found = None
    for key in path:
        found = None
        for i in range(start, end):
            body = _strip(lines[i])
            if not body.strip():
                continue
            ind = len(body) - len(body.lstrip(" "))
            if ind <= indent:
                break
            m = _KEY.match(body)
            if m and str(scalar(m.group("key"))) == key and (found is None and ind == _first_indent(lines, start, end, indent)):
                found = (i, ind)
                break
        if found is None:
            return None
        i, ind = found
        stop = i + 1
        while stop < len(lines):
            body = _strip(lines[stop])
            if body.strip() and len(body) - len(body.lstrip(" ")) <= ind and not (
                    _ITEM.match(body) and len(body) - len(body.lstrip(" ")) == ind):
                break
            stop += 1
        while stop > i + 1 and not _strip(lines[stop - 1]).strip():
            stop -= 1
        start, end, indent = i + 1, stop, ind
    assert found is not None
    return found[0], found[1], end


def _first_indent(lines: list[str], start: int, end: int, above: int) -> int:
    for i in range(start, end):
        body = _strip(lines[i])
        if body.strip():
            ind = len(body) - len(body.lstrip(" "))
            if ind > above:
                return ind
    return above + 2


def set_scalar(text: str, path: tuple[str, ...], value: str) -> str:
    """``path`` set to ``value``; the maps on the way made where missing."""
    lines = text.splitlines()
    have = _span(lines, path)
    if have is not None:
        i, ind, end = have
        lines[i:end] = [f"{' ' * ind}{path[-1]}: {value}"]
        return "\n".join(lines) + "\n"
    return _insert(lines, path, [f"{path[-1]}: {value}"])


def add_items(text: str, path: tuple[str, ...], items: list[str]) -> str:
    """``items`` added to the list at ``path``, each once; the list made where missing."""
    lines = text.splitlines()
    have = _span(lines, path)
    if have is None:
        return _insert(lines, path, [f"{path[-1]}:", *(f"  - {x}" for x in items)])
    i, ind, end = have
    m = _KEY.match(_strip(lines[i]))
    inline = m.group("value") if m else None
    held = scalar(inline) if inline else load("\n".join(lines[i + 1:end]) or "[]")
    held = held if isinstance(held, list) else []
    new = [x for x in items if x not in held]
    if not new:
        return "\n".join(lines) + "\n"
    if inline:
        lines[i:end] = [f"{' ' * ind}{path[-1]}:", *(f"{' ' * (ind + 2)}- {x}" for x in [*held, *new])]
    else:
        dash = next((len(b) - len(b.lstrip(" ")) for b in map(_strip, lines[i + 1:end]) if _ITEM.match(b)), ind + 2)
        lines[end:end] = [f"{' ' * dash}- {x}" for x in new]
    return "\n".join(lines) + "\n"


def _insert(lines: list[str], path: tuple[str, ...], block: list[str]) -> str:
    """``block`` (written for indent 0) put under the deepest parent of ``path`` there is."""
    for depth in range(len(path) - 1, -1, -1):
        parent = _span(lines, path[:depth]) if depth else (-1, -2, len(lines))
        if parent is None:
            continue
        i, ind, end = parent
        child = _first_indent(lines, i + 1, end, ind) if depth else 0
        missing = path[depth:-1]
        made = [f"{' ' * (child + 2 * k)}{key}:" for k, key in enumerate(missing)]
        deep = child + 2 * len(missing)
        lines[end:end] = [*made, *(f"{' ' * deep}{x}" for x in block)]
        return "\n".join(lines) + "\n"
    raise AssertionError("the top always holds")
