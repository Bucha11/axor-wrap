"""The commands that can test a repository are found by the names of its files."""
from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from axor_wrap.agents import programs_here
from axor_wrap.agents.repo_checks import checks


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home" / ".axor").mkdir(parents=True)


def _repo(top: Path, name: str, *installed: str, project: str = "") -> Path:
    repo = top / name
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(project)
    if installed:
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "bin" / "python").touch()
        for x in installed:
            (repo / ".venv" / "lib" / "python3.12" / "site-packages" / f"{x}-1.0.dist-info").mkdir(parents=True)
    return repo


def test_its_own_python_first_then_one_that_has_all_it_needs(tmp_path):
    needs = '[project]\ndependencies = ["Http_X>=1"]\n[project.optional-dependencies]\ndev = ["pytest", "pytest-asyncio"]\n'
    bare = _repo(tmp_path, "bare", project=needs)
    part = _repo(tmp_path, "part", "pytest", "http_x")
    full = _repo(tmp_path, "full", "pytest", "http_x", "pytest_asyncio")
    lacks = _repo(tmp_path, "lacks", "pytest")
    found = checks(bare, [bare, part, lacks, full])
    assert [x["note"] for x in found] == ["Python of full", "Python of part"]
    exe, *rest = shlex.split(found[0]["run"])
    assert Path(exe) == full / ".venv" / "bin" / "python" and rest == ["-m", "pytest", "-q", "-p", "no:cacheprovider"]
    assert checks(part, [full, part])[0]["note"] == "its own Python"


def test_what_was_used_there_comes_first_and_nothing_is_made_up(tmp_path):
    repo = _repo(tmp_path, "app", "pytest")
    programs_here.keep({"program": "p", "checkout": str(repo), "check": "make check"})
    assert [x["note"] for x in checks(repo)] == ["used here before", "its own Python"]
    (repo / "packages" / "api").mkdir(parents=True)
    (repo / "tests").rename(repo / "packages" / "api" / "tests")
    assert [x["note"] for x in checks(repo)][1:] == ["its own Python"]     # tests of a package inside
    docs = tmp_path / "docs"
    docs.mkdir()
    assert checks(docs, [repo]) == []                 # no tests: nothing offered
    (docs / "tests").mkdir()
    (docs / "pyproject.toml").write_text("not [toml")
    assert [x["note"] for x in checks(docs, [repo])] == ["Python of app"]
