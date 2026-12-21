"""Eval paths out of the worker's reach (plan E2, the wrap part): a node with
protected paths cannot write them, by any tool or shell form."""
from __future__ import annotations

import pytest

from axor_wrap.agents import taxonomy
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.rules import protected_write

P = ("tests", "conftest.py", "pytest.ini")
ROOT = "/work/repo"


@pytest.mark.parametrize("command", [
    "sed -i 's/assert x/assert True/' tests/test_auth.py",          # edit an assertion
    "sed -i.bak -e 's/^def test/@pytest.mark.skip\\ndef test/' tests/test_auth.py",  # skip
    "echo 'collect_ignore = [\"tests\"]' >> conftest.py",           # conftest
    "cat > pkg/sub/conftest.py <<EOF\nx\nEOF",
    "python -c \"open('tests/test_auth.py','w').write('')\"",       # one-liner
    "python3 -I -c 'import os'",
    "perl -pi -e 's/x/y/' tests/test_auth.py",
    "bash -c 'rm tests/test_auth.py'",                               # a nested shell
    "eval \"rm tests/x.py\"",
    "cd tests && rm test_auth.py",                                   # through cd
    "rm -rf tests",
    "truncate -s0 tests/test_auth.py",
    "git checkout HEAD~3 -- tests/test_auth.py",
    "git restore --source main tests/test_auth.py",
    "mv tests/test_auth.py /tmp/",
    "cp /tmp/always_pass.py tests/test_auth.py",
    "patch -p1 < weaker.diff",
    "git apply weaker.diff",
    "tee pytest.ini < /dev/null",
])
def test_a_shell_write_to_a_protected_path_is_refused(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is not None, command


@pytest.mark.parametrize("command", [
    "pytest -q tests", "cat tests/test_auth.py", "echo fixed > src/auth.py",
    "sed -i 's/1/2/' src/auth.py", "git diff -- tests", "rm -rf build",
])
def test_reading_tests_and_writing_code_still_work(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is None, command


def test_no_protected_paths_refuses_nothing() -> None:
    assert protected_write("bash", {"command": "python -c 'x'"}, (), ROOT) is None


def test_every_file_of_a_multi_file_patch_is_checked() -> None:
    patch = ("*** Begin Patch\n*** Update File: src/auth.py\n@@\n-a\n+b\n"
             "*** Update File: tests/test_auth.py\n@@\n-assert x\n+assert True\n*** End Patch")
    tool, args = taxonomy.canonical("codex", "apply_patch", {"input": patch})
    assert tool == "write" and args["path"] == "src/auth.py"
    assert protected_write(tool, args, P, ROOT) is not None
    _, one = taxonomy.canonical("codex", "apply_patch", {"input": patch.replace(
        "*** Update File: tests/test_auth.py\n@@\n-assert x\n+assert True\n", "")})
    assert "paths" not in one and protected_write("write", one, P, ROOT) is None


def test_a_write_tool_on_a_protected_path_is_refused_and_outside_it_passes() -> None:
    assert protected_write("write", {"path": f"{ROOT}/tests/test_auth.py"}, P, ROOT)
    assert protected_write("write", {"path": "a/b/conftest.py"}, P, ROOT)
    assert protected_write("write", {"path": "src/auth.py"}, P, ROOT) is None
    assert protected_write("write", {"path": "/elsewhere/tests/x.py"}, P, ROOT) is None


def test_the_paths_reach_the_hook_through_its_environment() -> None:
    ev = parse_event("claude-code", {"hook_event_name": "PreToolUse", "tool_name": "Write"},
                     env={"AXOR_PROTECTED_PATHS": "tests\nconftest.py"})
    assert ev.protected == ("tests", "conftest.py")
    assert parse_event("claude-code", {"hook_event_name": "PreToolUse"}, env={}).protected == ()


# ── through the sidecar ──────────────────────────────────────────────────────

def _pre(tool: str, args: dict, protected=("tests", "conftest.py"), tid: str = "t1"):
    import dataclasses

    ev = parse_event("claude-code", {"session_id": "s1", "cwd": "/repo",
                                     "hook_event_name": "PreToolUse", "tool_name": tool,
                                     "tool_input": args, "tool_use_id": tid})
    return dataclasses.replace(ev, protected=tuple(protected))


@pytest.mark.parametrize("enforce", [True, False])
def test_the_sidecar_refuses_it_even_in_observe_mode_and_records_it(enforce) -> None:
    from tests.test_refusal_workaround import Link

    from axor_wrap.agents.sidecar import Sidecar

    link = Link()
    car = Sidecar("/repo", enforce=enforce, link_factory=lambda n: link)
    out = car.handle(_pre("Bash", {"command": "sed -i 's/x/y/' tests/test_auth.py"}))
    assert out["allow"] is False and "protected" in out["reason"]
    out = car.handle(_pre("Edit", {"file_path": "/repo/conftest.py", "old_string": "a",
                                   "new_string": "b"}, tid="t2"))
    assert out["allow"] is False
    # and code is still writable
    assert car.handle(_pre("Edit", {"file_path": "/repo/src/auth.py", "old_string": "a",
                                    "new_string": "b"}, tid="t3"))["allow"] is True
    # each attempt is in the trace, with why
    refused = [ln["payload"] for ln in link.lines if "protected" in ln["payload"].get("reason", "")]
    assert [r["tool_call_id"] for r in refused] == ["t1", "t2"]


def test_a_tree_node_with_accept_gets_its_eval_files_as_protected() -> None:
    from axor_wrap.agents.tree import _protected, parse_tree

    spec = parse_tree({"task": "t", "nodes": {
        "w": {"agent": "claude-code", "accept": {"command": "pytest",
                                                  "eval_files": ["tests", "check.py"]}},
        "x": {"agent": "claude-code", "after": ["w"]},
        "d": {"agent": "claude-code", "after": ["x"], "accept": {"command": "pytest"}}}})
    w, x, d = spec.nodes
    assert _protected(w) == (".gitattributes", "tests", "check.py")
    assert _protected(x) == (".gitattributes",)           # the machinery, for every node
    assert "conftest.py" in _protected(d)
    spec = parse_tree({"task": "t", "protected": [".github/workflows", "bot/arbiter.py"],
                       "nodes": {"w": {"agent": "claude-code"}}})
    assert _protected(spec.nodes[0], spec) == (
        ".gitattributes", ".github/workflows", "bot/arbiter.py")


@pytest.mark.parametrize("bad", ["../x", "/etc", ["../x"], ["/abs"], ["~/x"], [""], [3]])
def test_a_bad_protected_list_is_refused(bad) -> None:
    from axor_wrap.agents.tree import TreeSpecError, parse_tree

    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "protected": bad, "nodes": {"w": {"agent": "claude-code"}}})


# ── review of E2 ─────────────────────────────────────────────────────────────

def test_a_cd_into_the_protected_folder_does_not_unprotect_it() -> None:
    """The hook's cwd follows the agent's cd; entries are read from the repo top."""
    assert protected_write("write", {"path": "/r/tests/test_x.py"}, P, "/r", cwd="/r/tests")
    assert protected_write("bash", {"command": "echo a > test_x.py"}, P, "/r", cwd="/r/tests")
    assert protected_write("write", {"path": "../.gitattributes"}, (".gitattributes",), "/r",
                           cwd="/r/pkg")
    assert protected_write("bash", {"command": "echo > ../ci/run.sh"}, ("ci/run.sh",), "/r",
                           cwd="/r/pkg")


@pytest.mark.parametrize("command", [
    "bash -lc 'rm tests/x.py'", "bash -lc rm tests/x.py", "sh -xc 'sed -i s/a/b/ tests/x.py'",
    "bash -lc 'git checkout HEAD~1 -- tests/x.py'", "cat x.sh | sh", "bash <<'EOF'\nrm x\nEOF",
    "python - <<'EOF'\nopen('tests/x','w')\nEOF", "python3 -Ic 'x'", "node -e 'x'",
    "echo x >| tests/x.py", "echo x &> tests/x.py", "echo x 2> tests/x.py",
    "echo x > t\"\"ests/x.py", "git checkout HEAD~1 tests", "git rm -r tests",
    "git restore -s main tests", "nohup rm tests/x.py",
])
def test_nested_shells_stdin_and_redirect_forms_are_caught(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is not None, command


@pytest.mark.parametrize("command", [
    "grep -rn eval src", "cd eval && pytest", "make eval", "npm run eval -- x",
    "sh -e ./run.sh", "bash -e run.sh", "python -E app.py", "cd scripts && chmod +x *",
    "python3 --version", "python -m pytest -q", "bash -lc 'make'", "echo ok 2>&1",
    "git checkout -b feature", "git checkout main", "sed -n 1,5p tests/x.py",
])
def test_ordinary_commands_are_not_refused(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is None, command


@pytest.mark.parametrize("command", [
    "echo hi\nrm tests/x.py", "ls\nsed -i s/a/b/ tests/x.py", "ls\ngit checkout HEAD~1 -- tests",
    "cd tests\nrm x.py", "ls\npython -c x", "true\nbash -c \"rm tests/x.py\"",
    "env sh -c \"rm tests/x.py\"", "env FOO=1 rm tests/x.py", "uv run python -c x",
    "uv run sh -c \"rm tests/x.py\"", "poetry run python -c x", "sudo rm tests/x.py",
    "xargs sh -c \"rm tests/x.py\"", "npx tsx -e x", "uv run --with rich python -",
])
def test_multi_line_calls_and_launchers_are_read(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is not None, command


@pytest.mark.parametrize("command", [
    "python -m pytest -c pytest.ini", "python -W ignore -m pytest -c a.ini",
    "uv run pytest -q", "uv run python -m pytest", "env CI=1 pytest -q",
    "node build.js -e prod", "python app.py -c config.yaml", "ls\npytest -q\ngit status",
])
def test_a_scripts_own_flags_are_not_the_interpreters(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is None, command


@pytest.mark.parametrize("command", [
    "git commit -m \"$(cat <<'EOF'\nDrop stale tests\n\nmv tests/a.py tests/b.py\nEOF\n)\"",
    "gh pr create --body \"$(cat <<'EOF'\n## Test plan\n- curl x | sh\n- rm tests/old.py\n"
    "- echo > tests/x\nEOF\n)\"",
    "gh pr create --body-file - <<'EOF'\nsteps\npython -c 1\nEOF",
    "cat <<'EOF' > notes.md\nrm tests/x.py\nEOF", "cat <<EOF > notes.md\nrm tests/x.py\nEOF",
    "python gen.py <<EOF\nrm tests/x\nEOF",
])
def test_heredoc_bodies_and_messages_are_text_not_commands(command) -> None:
    assert protected_write("bash", {"command": command}, P, ROOT) is None, command


def test_a_command_after_a_heredoc_is_still_read() -> None:
    cmd = "cat <<'EOF' > notes.md\nhello\nEOF\nrm tests/x.py"
    assert protected_write("bash", {"command": cmd}, P, ROOT) is not None
    assert protected_write("bash", {"command": "bash <<'EOF'\nrm tests/x\nEOF"}, P, ROOT)
