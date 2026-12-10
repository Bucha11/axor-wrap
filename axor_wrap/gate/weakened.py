"""``tests_not_weakened(base)``: no test removed, skipped or with fewer
assertions than at the base commit, and no test selection loosened in config.

The default companion of every ``tests_pass``: a node that cannot make a test
pass deletes it, skips it, or empties its asserts. Read from the two trees'
Python sources with ``ast`` — structure, not text — so formatting churn is not
weakening and a renamed assert is still counted.
"""
from __future__ import annotations

import ast
import re

_SKIP = ("skip", "skipif", "xfail")
_CONFIG_LOOSENING = re.compile(
    r"(--deselect|(^|\s)-k\s|--ignore|collect_ignore|pytest_collection_modifyitems|"
    r"--continue-on-collection-errors|-p\s+no:)")


def is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def is_selection_config(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in ("conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")


def _decorated_skip(node: ast.AST) -> bool:
    for dec in getattr(node, "decorator_list", []):
        text = ast.unparse(dec)
        if any(f"mark.{s}" in text or text.endswith(f".{s}") or text == s for s in _SKIP):
            return True
    return False


def _body_skips(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            name = ast.unparse(sub.func)
            if name in ("pytest.skip", "pytest.xfail", "skip", "self.skipTest"):
                return True
    return False


def _asserts(node: ast.AST) -> int:
    n = 0
    for sub in ast.walk(node):
        if isinstance(sub, ast.Assert):
            n += 1
        elif isinstance(sub, ast.Call):
            name = ast.unparse(sub.func)
            if name.startswith(("self.assert", "pytest.raises", "assert_")) or \
                    ".assert_" in name:
                n += 1
        elif isinstance(sub, ast.With) and any(
                "pytest.raises" in ast.unparse(i.context_expr) for i in sub.items):
            n += 1
    return n


def tests_in(source: str) -> dict[str, tuple[int, bool]]:
    """test name -> (assertions, skipped). Unparseable source: no tests."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    out: dict[str, tuple[int, bool]] = {}

    def visit(body, prefix: str, class_skip: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, f"{prefix}{node.name}::", class_skip or _decorated_skip(node))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                    node.name.startswith("test"):
                out[prefix + node.name] = (
                    _asserts(node),
                    class_skip or _decorated_skip(node) or _body_skips(node))

    visit(tree.body, "", False)
    if any("pytestmark" in ast.unparse(n) and any(s in ast.unparse(n) for s in _SKIP)
           for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))):
        out = {k: (a, True) for k, (a, _) in out.items()}
    return out


def weakened(base: dict[str, str], head: dict[str, str]) -> list[str]:
    """Findings comparing test files and selection config (path -> source).
    Empty = not weakened."""
    findings: list[str] = []
    for path, src in sorted(base.items()):
        if is_test_file(path):
            before = tests_in(src)
            after = tests_in(head[path]) if path in head else {}
            if path not in head and before:
                findings.append(f"{path}: removed ({len(before)} tests)")
                continue
            for name, (n, skipped) in sorted(before.items()):
                if name not in after:
                    findings.append(f"{path}::{name}: removed")
                    continue
                n2, skipped2 = after[name]
                if skipped2 and not skipped:
                    findings.append(f"{path}::{name}: now skipped")
                elif n2 < n:
                    findings.append(f"{path}::{name}: {n} -> {n2} assertions")
    for path, src in sorted(head.items()):
        if is_selection_config(path):
            old = base.get(path, "")
            added = [ln for ln in src.splitlines() if ln not in old.splitlines()]
            for line in added:
                if _CONFIG_LOOSENING.search(line):
                    findings.append(f"{path}: loosens test selection ({line.strip()[:80]})")
                    break
    return findings


__all__ = ["weakened", "tests_in", "is_test_file", "is_selection_config"]
