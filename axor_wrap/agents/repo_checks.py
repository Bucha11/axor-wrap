"""The commands that can test a repository on this computer, so nobody types
one on a phone: what was used here before, then pytest under a Python that has
it and all the project needs — the repository's own environment, else another
repository's. Only names of files are read; nothing is run."""
from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Iterable
from pathlib import Path

MOST = 5
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DEV = ("dev", "test", "tests", "testing")


def _names(found: Iterable) -> set[str]:
    return {re.sub(r"[-_.]+", "-", m.group()).lower() for x in found
            if isinstance(x, str) and (m := _NAME.match(x.strip()))}


def _needs(repo: Path) -> tuple[set[str], set[str]]:
    """What the project needs to run, and what its tests need besides."""
    try:
        made = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
        project = made.get("project") or {}
        extras = {**(project.get("optional-dependencies") or {}), **(made.get("dependency-groups") or {})}
        return _names(project.get("dependencies") or []), _names(x for k in _DEV for x in extras.get(k) or [])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        return _names((repo / "requirements.txt").read_text(encoding="utf-8").splitlines()), set()
    except (OSError, ValueError):
        return set(), set()


def _pythons(repo: Path) -> list[tuple[Path, set[str]]]:
    """Its environments: (the Python, the names of what is installed)."""
    out = []
    for name in (".venv", "venv", "env"):
        exe = next((p for p in (repo / name / "bin" / "python", repo / name / "Scripts" / "python.exe") if p.exists()), None)
        if exe is not None:
            has = {re.sub(r"[-_.]+", "-", d.name.split("-")[0]).lower() for shape in ("lib/python*", "Lib")
                   for d in (repo / name).glob(f"{shape}/site-packages/*.dist-info")}
            out.append((exe, has))
    return out


def _tested(repo: Path) -> bool:
    return any((repo / d).is_dir() for d in ("tests", "test")) or any(repo.glob("test_*.py"))


def checks(repo: Path, others: Iterable[Path] = ()) -> list[dict[str, str]]:
    """[{run, note}], the best first."""
    from axor_wrap.agents import factory, programs_here

    out: dict[str, str] = {}
    for e in [*factory.entries(), *reversed(programs_here.entries())]:
        if e.get("checkout") == str(repo) and e.get("check"):
            out.setdefault(str(e["check"]), "used here before")
    own, lent = [(0, exe, "its own Python") for exe, has in _pythons(repo) if "pytest" in has], []
    if _tested(repo):
        needs, wants = _needs(repo)
        lent = sorted(((1 + len(wants - has), exe, f"Python of {o.name}") for o in others if o != repo
                       for exe, has in _pythons(o) if "pytest" in has and needs <= has), key=lambda x: x[0])
    elif not any(repo.glob("*/*/tests")) and not any(repo.glob("*/tests")):       # of several packages
        own = []
    for _, exe, note in [*own, *lent]:
        out.setdefault(f"{shlex.quote(str(exe))} -m pytest -q -p no:cacheprovider", note)
    if (repo / "go.mod").is_file():
        out.setdefault("go test ./...", "Go")
    return [{"run": run, "note": note} for run, note in list(out.items())[:MOST]]
