"""Claude Code on Windows names a file as Git Bash does (``/c/work/app/x.md``).
The governor read that as rooted on no drive and joined it to the
repository's (``C:/c/work/app/x.md``): a write into the repository read as one
outside it, refused once the path held a word from outside text (a ticket key)."""
from __future__ import annotations

import pytest

from axor_wrap.agents import rules, taxonomy


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "IS_WINDOWS", True)


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize(("tool", "args"), [
    ("Write", {"file_path": "/c/work/app/docs/KEY-1-plan.md", "content": "x"}),
    ("Edit", {"file_path": "/c/work/app/docs/KEY-1-plan.md", "new_string": "x"}),
    ("Read", {"file_path": "/c/work/app/docs/KEY-1-plan.md"}),
    ("Bash", {"command": "cat > /c/work/app/docs/KEY-1-plan.md <<'EOF'\nx\nEOF"}),
])
def test_a_git_bash_path_reaches_the_governor_with_its_drive(tool: str, args: dict) -> None:
    _, seen = taxonomy.canonical("claude-code", tool, args)
    assert seen["path"] == "C:/work/app/docs/KEY-1-plan.md"


@pytest.mark.usefixtures("windows")
def test_a_windows_path_stays_as_written_with_forward_slashes() -> None:
    _, seen = taxonomy.canonical("claude-code", "Write", {"file_path": "C:\\work\\app\\a.md"})
    assert seen["path"] == "C:/work/app/a.md"


def test_elsewhere_a_path_is_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "IS_WINDOWS", False)
    _, seen = taxonomy.canonical("claude-code", "Write", {"file_path": "/c/work/app/a.md"})
    assert seen["path"] == "/c/work/app/a.md"
