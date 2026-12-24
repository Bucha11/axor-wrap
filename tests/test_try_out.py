"""The sandbox a read-only node tries code out in: the only code it may run."""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from axor_wrap.agents.context_mcp import handle
from axor_wrap.agents.try_out import available, run_in_copy


def call(script, where, monkeypatch):
    monkeypatch.chdir(where)
    got = handle("", {"id": 1, "method": "tools/call", "params": {
        "name": "try_out", "arguments": {"script": script}}})["result"]
    body = json.loads(got["content"][0]["text"])
    assert body["provenance"] == {"untrusted": False, "sources": []}
    return body["exit"], body["output"].strip(), got["isError"]


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_it_runs_on_a_copy_and_changes_nothing(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("print('ran')\n")
    os.mkfifo(tmp_path / ".mcp.json")        # no file, as what claude's sandbox hides
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert call("python3 a.py > out; cat out", tmp_path, monkeypatch) == (0, "ran", False)
    assert call("exit 3", tmp_path, monkeypatch) == (3, "", False)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", ".mcp.json", "a.py"]
    outside = tmp_path / "x"
    code, said = run_in_copy(["sh", "-c", f"ls -a; touch {outside}"], tmp_path)
    assert code != 0 and "a.py" in said and ".git" not in said.split("\n") and not outside.exists()


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_it_runs_where_the_agent_is_and_leaves_nothing_behind(tmp_path, monkeypatch):
    work, tmp = tmp_path / "w", tmp_path / "tmp"
    (work / "sub").mkdir(parents=True)
    tmp.mkdir()
    (work / "sub" / "b").write_text("here")
    script = "cat b; mkdir -p m/x; echo 1 > m/x/f; chmod 555 m/x m"
    monkeypatch.setattr("tempfile.tempdir", str(tmp))
    code, said, failed = call(script, work / "sub", monkeypatch)
    assert code is None and failed and "git worktree only" in said
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    assert call(script, work / "sub", monkeypatch) == (0, "here", False)
    # but for the places checks queue in (agents/limits)
    assert [p for p in tmp.iterdir() if not p.name.startswith("axor-checks-")] == []


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_long_output_keeps_its_ends(tmp_path):
    code, said = run_in_copy(["sh", "-c", "echo first; yes | head -c 3000000; echo last"], tmp_path)
    assert code == 0 and said.startswith("first") and said.endswith("last\n") and len(said) < 21_000


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_one_that_hangs_is_stopped(tmp_path):
    code, said = run_in_copy([shutil.which("sleep"), "60"], tmp_path, timeout=0.5)
    assert code is None and "did not finish" in said
