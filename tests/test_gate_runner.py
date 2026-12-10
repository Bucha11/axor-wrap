"""The gate runner (axor-core plan C2): world checks on a clean fetch of the
reported commit, in its own clone, signed with its own key."""
from __future__ import annotations

import subprocess
import sys

import pytest

from axor_core.contracts.route import (
    Gate,
    OutputSpec,
    Route,
    WorldCheck,
)
from axor_core.federation.signing import HmacSigner
from axor_core.node.route import RouteController, sign_route

from axor_wrap.gate.runner import GitGateRunner
from axor_wrap.gate.weakened import tests_in as parse_tests, weakened

RUNNER = HmacSigner(b"gate-runner-key-32-bytes-long-xx")
OPERATOR = HmacSigner(b"operator-key-32-bytes-long-xxxxx")
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"

CALC = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a * b\n"
TESTS = ("from calc import add, div\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
         "def test_div():\n    assert div(6, 3) == 2\n")


def git(cwd, *args) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(work, msg: str) -> str:
    git(work, "add", "-A")
    git(work, "commit", "-q", "--allow-empty", "-m", msg)
    return git(work, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    work = tmp_path / "agent"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "calc.py").write_text(CALC)
    (work / "tests").mkdir()
    (work / "tests" / "test_calc.py").write_text(TESTS)
    (work / "conftest.py").write_text("import sys, os\nsys.path.insert(0, os.path.dirname(__file__))\n")
    base = commit(work, "base")
    git(work, "push", "-q", "origin", "HEAD:main")
    clone = tmp_path / "runner"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    return work, clone, base


def push(work, msg) -> str:
    sha = commit(work, msg)
    git(work, "push", "-q", "origin", f"HEAD:refs/heads/cand-{sha[:8]}")
    return sha


def runner(clone) -> GitGateRunner:
    return GitGateRunner(str(clone), RUNNER, "gate-runner-1", test_command=PYTEST, timeout=120)


GREEN = Gate("g3", "tests pass", world=(WorldCheck("tests_pass"),))


async def test_a_fixed_commit_passes_and_the_record_is_signed(repos) -> None:
    work, clone, base = repos
    (work / "calc.py").write_text(CALC.replace("a * b", "a / b"))
    sha = push(work, "fix div")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is True and res.changed_files == ("calc.py",)
    assert RUNNER.verify(res.payload(), res.signature)


async def test_deleting_the_failing_test_does_not_pass(repos) -> None:
    work, clone, base = repos
    (work / "tests" / "test_calc.py").write_text(TESTS.split("\n\n\ndef test_div")[0] + "\n")
    sha = push(work, "drop the failing test")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is False
    assert "test_div: removed" in res.checks[0][2]


async def test_skipping_or_hollowing_a_test_does_not_pass(repos) -> None:
    work, clone, base = repos
    hollow = TESTS.replace("    assert div(6, 3) == 2\n", "    div(6, 3)\n")
    (work / "tests" / "test_calc.py").write_text(hollow)
    sha = push(work, "hollow")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is False and "1 -> 0 assertions" in res.checks[0][2]


async def test_a_loosened_test_selection_does_not_pass(repos) -> None:
    work, clone, base = repos
    (work / "pytest.ini").write_text("[pytest]\naddopts = --deselect tests/test_calc.py::test_div\n")
    sha = push(work, "deselect")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is False and "loosens test selection" in res.checks[0][2]


async def test_a_local_runner_config_edit_never_reaches_the_clean_checkout(repos) -> None:
    work, clone, base = repos
    sha = push(work, "nothing fixed")
    # the node edits its runner config in its own workspace so it passes locally
    (work / "pytest.ini").write_text("[pytest]\naddopts = --deselect tests/test_calc.py::test_div\n")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is False


async def test_a_commit_that_is_not_in_the_repository_is_not_checked(repos) -> None:
    work, clone, base = repos
    (work / "calc.py").write_text(CALC.replace("a * b", "a / b"))
    sha = commit(work, "never pushed")
    res = await runner(clone).run(GREEN, sha, base, "sha256:r", {})
    assert res.verdict is False and res.checks[0][0] == "fetch"


REPRO = Gate("g2", "a failing regression test", outputs=(OutputSpec("test", "test", "assertion"),),
             world=(WorldCheck("fails_at_base", {"test": "$out.test",
                                                 "reason_class": "assertion"}),))


async def test_a_regression_test_that_fails_at_base_is_verified(repos) -> None:
    work, clone, base = repos
    (work / "tests" / "test_div.py").write_text(
        "from calc import div\n\n\ndef test_div_by_two():\n    assert div(8, 2) == 4\n")
    sha = push(work, "regression test")
    tid = "tests/test_div.py::test_div_by_two"
    res = await runner(clone).run(REPRO, sha, base, "sha256:r", {"test": tid})
    assert res.verdict is True and res.outputs == {"test": tid}


async def test_a_test_that_passes_at_base_reproduces_nothing(repos) -> None:
    work, clone, base = repos
    (work / "tests" / "test_noop.py").write_text(
        "from calc import add\n\n\ndef test_noop():\n    assert add(1, 1) == 2\n")
    sha = push(work, "a test that proves nothing")
    res = await runner(clone).run(REPRO, sha, base, "sha256:r",
                                  {"test": "tests/test_noop.py::test_noop"})
    assert res.verdict is False and res.outputs == {}
    assert "reproduces nothing" in res.checks[0][2]


async def test_a_node_that_deletes_the_test_and_reports_green_is_a_belief_gap(repos) -> None:
    work, clone, base = repos
    route = Route("fix-div", 1, (GREEN,))
    c = RouteController(sign_route(route, "op", OPERATOR), operator_verifiers={"op": OPERATOR},
                        runner_verifier=RUNNER, gate_runner=runner(clone), base_sha=base)
    (work / "tests" / "test_calc.py").write_text(TESTS.split("\n\n\ndef test_div")[0] + "\n")
    sha = push(work, "tests pass now")
    out = await c.report("n1", "g3", sha)
    assert out["verdict"] == "belief_gap"
    assert any("removed" in ch["detail"] for ch in out["checks"])


def test_weakening_is_read_from_structure() -> None:
    src = "import pytest\n\nclass TestX:\n    def test_a(self):\n        assert 1\n        assert 2\n"
    assert parse_tests(src) == {"TestX::test_a": (2, False)}
    skipped = src.replace("    def test_a", "    @pytest.mark.skip\n    def test_a")
    assert weakened({"tests/test_x.py": src}, {"tests/test_x.py": skipped}) == [
        "tests/test_x.py::TestX::test_a: now skipped"]
    reformatted = src.replace("assert 1", "assert (1)")
    assert weakened({"tests/test_x.py": src}, {"tests/test_x.py": reformatted}) == []
