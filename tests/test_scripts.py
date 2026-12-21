"""files_run and target_lines: what a shell line runs from files."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from axor_wrap.agents.scripts import files_run, target_lines


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "sub").mkdir()
    for name in ("a.sh", "sub/b.sh"):
        (tmp_path / name).write_text("echo hi\n")
    (tmp_path / "x.sh").write_text("#!/bin/sh\necho hi\n")
    (tmp_path / "x.sh").chmod(0o755)
    (tmp_path / "a.py").write_text("#!/usr/bin/env python3\nprint(1)\n")
    (tmp_path / "a.py").chmod(0o755)
    (tmp_path / "a.js").write_text("1\n")
    (tmp_path / "plain").write_text("echo hi\n")
    (tmp_path / "plain").chmod(0o755)
    return tmp_path


def _run(repo: Path, line: str) -> list[str]:
    return files_run(line, str(repo))


@pytest.mark.parametrize("line,rel", [
    ("bash a.sh", ["a.sh"]),
    ("sh -e -x a.sh", ["a.sh"]),
    ("zsh a.sh && dash a.sh", ["a.sh"]),
    ("./x.sh", ["x.sh"]),
    ("./plain", ["plain"]),
    ("source a.sh", ["a.sh"]),
    (". ./a.sh", ["a.sh"]),
    ("sh < a.sh", ["a.sh"]),
    ("cat a.sh | sh", ["a.sh"]),
    ("sh -c 'bash a.sh'", ["a.sh"]),
    ("bash -ec \"./x.sh\"", ["x.sh"]),
    ("sudo bash a.sh", ["a.sh"]),
    ("sudo -u root ./x.sh", ["x.sh"]),
    ("env A=1 bash a.sh", ["a.sh"]),
    ("nohup bash a.sh &", ["a.sh"]),
    ("timeout 5 bash a.sh", ["a.sh"]),
    ("A=1 bash a.sh", ["a.sh"]),
    ("cd sub && bash b.sh", ["sub/b.sh"]),
    ("cd sub && ./../x.sh", ["x.sh"]),
    ("bash a.sh; ./x.sh; bash a.sh", ["a.sh", "x.sh"]),
    ("bash a.sh 2>&1 | tee out", ["a.sh"]),
])
def test_runs(repo: Path, line: str, rel: list[str]) -> None:
    assert _run(repo, line) == [str(repo / r) for r in rel]


@pytest.mark.parametrize("line", [
    "python3 a.py", "node a.js", "./a.py", "cat a.sh", "bash -n a.sh",
    "bash missing.sh", "./missing", "echo bash a.sh", "bash sub", "(cd sub); bash b.sh",
    "ls a.sh", "", "'unterminated", "bash -c",
])
def test_not_runs(repo: Path, line: str) -> None:
    assert _run(repo, line) == []


# the hosted Windows runners are several times slower
SLOW = 5 if os.name == "nt" else 1


def test_never_raises_and_fast(repo: Path) -> None:
    assert files_run(None, str(repo)) == []  # type: ignore[arg-type]
    for big in ("a;" * 500_000, "a " * 500_000, "bash a.sh && " * 80_000,
                "sh -c '" * 100_000, "(" * 500_000):
        for fn in (files_run, target_lines):
            t = time.process_time()
            fn(big, str(repo))
            assert time.process_time() - t < 1.0 * SLOW


def test_make(repo: Path) -> None:
    (repo / "Makefile").write_text(
        "CC = gcc\n.PHONY: all\nall: build\n\techo all\n\nbuild: gen\n\t@echo build\n"
        "\t-rm x\n\t+echo plus\ngen: all\n\techo gen\nother:\n\techo other\n")
    # build -> gen -> all -> build is a loop: every recipe once, and it ends
    assert sorted(target_lines("make build", str(repo))) == sorted(
        ["echo all", "echo gen", "echo build", "rm x", "echo plus"])
    assert target_lines("make other", str(repo)) == ["echo other"]
    assert "echo other" not in target_lines("make", str(repo))     # the first target, not .PHONY
    assert "echo all" in target_lines("make", str(repo))
    assert target_lines("make nothing", str(repo)) == []


def test_make_folder_and_names(repo: Path) -> None:
    (repo / "sub" / "GNUmakefile").write_text("t:\n\techo t\n")
    assert target_lines("make -C sub t", str(repo)) == ["echo t"]
    assert target_lines("cd sub && make t", str(repo)) == ["echo t"]
    assert target_lines("make t", str(repo)) == []


def test_npm(repo: Path) -> None:
    (repo / "package.json").write_text(json.dumps({"scripts": {
        "pretest": "echo pre", "test": "echo test", "posttest": "echo post",
        "start": "node a.js", "build": "echo build"}}))
    for line in ("npm test", "pnpm run test", "yarn test", "npm run test -- x"):
        assert target_lines(line, str(repo)) == ["echo pre", "echo test", "echo post"]
    assert target_lines("npm start", str(repo)) == ["node a.js"]
    assert target_lines("npm run build && true", str(repo)) == ["echo build"]
    assert target_lines("npm run nope", str(repo)) == []
    assert target_lines("yarn install", str(repo)) == []


def test_npm_prefix_and_unreadable(repo: Path) -> None:
    (repo / "sub" / "package.json").write_text('{"scripts": {"x": "echo x"}}')
    assert target_lines("npm --prefix sub run x", str(repo)) == ["echo x"]
    assert target_lines("cd sub && npm run x", str(repo)) == ["echo x"]
    (repo / "package.json").write_text("{not json")
    assert target_lines("npm test", str(repo)) == []
    assert target_lines("npm test", str(repo / "nowhere")) == []
    assert target_lines("make", os.devnull) == []


def test_target_lines_many_make_words_is_fast(repo: Path) -> None:
    (repo / "Makefile").write_text("a:\n\techo a\n")
    t = time.process_time()
    out = target_lines("make a;" * 200000, str(repo))
    assert time.process_time() - t < 3 * SLOW
    assert out[:1] == ["echo a"]


def test_target_lines_deep_dependency_chain(repo: Path) -> None:
    n = 20000
    rules = [f"t{i}: t{i + 1}\n\techo {i}\n" for i in range(n)]
    (repo / "Makefile").write_text("".join(rules))
    out = target_lines("make t0", str(repo))
    assert len(out) == n
    assert out[0] == f"echo {n - 1}" and out[-1] == "echo 0"


@pytest.mark.parametrize("line,rel", [
    ("sh 'a.sh", []),                                  # the shell refuses the line
    ('bash a.sh; echo "open', []),
    ("bash a.sh\necho 'open", ["a.sh"]),               # the line before it ran
    ("bash 'a.sh'", ["a.sh"]),
    ("bash a.sh # it's fine", ["a.sh"]),
    ("cat > n <<'EOF'\nit's done\nEOF\nbash a.sh", ["a.sh"]),
    ("cat <<EOF\nit's\nEOF\nbash 'a.sh'", ["a.sh"]),
    ("bash <<EOF\nsh a.sh\nEOF\necho 'open", ["a.sh"]),
])
def test_a_line_with_a_quote_left_open_runs_nothing(repo: Path, line: str, rel: list[str]) -> None:
    assert _run(repo, line) == [str(repo / r) for r in rel]
