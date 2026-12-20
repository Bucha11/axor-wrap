"""The sandbox a read-only node tries code out in: the only code it may run."""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from axor_wrap.agents.taxonomy import read_only_command
from axor_wrap.agents.try_out import COMMAND, available, run_in_copy

CALL = f"{COMMAND} <<'END'\npython3 a.py > out; cat out\nEND"


def test_a_read_only_node_may_run_it_and_nothing_next_to_it():
    for same in (CALL, CALL + "\n", "cd /repo/sub && " + CALL):
        assert read_only_command(same), same
    for other in ("cd $(rm a) && " + CALL, "cd x && rm a && " + CALL, CALL + "; rm a", CALL + "\nrm a", "cd x; " + CALL, "A=1 " + CALL,
                  CALL.replace("'END'", "END"), CALL.replace("END'\n", "END' > f\n"),
                  f"{COMMAND} <<'END'\ntrue\nEND\nrm a\nEND", f"{COMMAND} < s.sh",
                  "\u00a0" + CALL, "python3 a.py", CALL.replace("-P ", "")):
        assert not read_only_command(other), other


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_it_runs_on_a_copy_and_changes_nothing(tmp_path):
    (tmp_path / "a.py").write_text("print('ran')\n")
    os.mkfifo(tmp_path / ".mcp.json")        # no file, as what claude's sandbox hides
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    ran = subprocess.run(CALL, shell=True, cwd=tmp_path, capture_output=True, text=True)
    assert (ran.returncode, ran.stdout.strip()) == (0, "ran"), ran.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", ".mcp.json", "a.py"]
    outside = tmp_path / "x"
    code, said = run_in_copy(["sh", "-c", f"ls -a; touch {outside}"], tmp_path)
    assert code != 0 and "a.py" in said and ".git" not in said.split("\n") and not outside.exists()


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_it_runs_where_the_agent_is_and_leaves_nothing_behind(tmp_path):
    work, tmp = tmp_path / "w", tmp_path / "tmp"
    (work / "sub").mkdir(parents=True)
    tmp.mkdir()
    (work / "sub" / "b").write_text("here")
    call = f"{COMMAND} <<'END'\ncat b; mkdir -p m/x; echo 1 > m/x/f; chmod 555 m/x m\nEND"
    env = {**os.environ, "TMPDIR": str(tmp)}
    ran = subprocess.run(call, shell=True, cwd=work / "sub", env=env, capture_output=True, text=True)
    assert "git worktree only" in ran.stdout and ran.returncode == 1
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    ran = subprocess.run(call, shell=True, cwd=work / "sub", env=env, capture_output=True, text=True)
    assert (ran.returncode, ran.stdout.strip()) == (0, "here"), ran.stderr
    assert list(tmp.iterdir()) == []


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_long_output_keeps_its_ends(tmp_path):
    code, said = run_in_copy(["sh", "-c", "echo first; yes | head -c 3000000; echo last"], tmp_path)
    assert code == 0 and said.startswith("first") and said.endswith("last\n") and len(said) < 21_000


@pytest.mark.skipif(not available(), reason="no sandbox here")
def test_one_that_hangs_is_stopped(tmp_path):
    code, said = run_in_copy([shutil.which("sleep"), "60"], tmp_path, timeout=0.5)
    assert code is None and "did not finish" in said
