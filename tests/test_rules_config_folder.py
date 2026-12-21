"""The folder of the agent's config: moving it, changing its file from inside
it, putting back an older version of it."""
from __future__ import annotations

import pytest

from axor_wrap.agents.rules import check_call


def _rule(command: str) -> str | None:
    rule = check_call("bash", {"command": command}, "/repo")
    return rule.id if rule else None


@pytest.mark.parametrize("command", [
    "mv .claude old",
    "mv .claude/ old",
    "cd .claude && sed -i s/a/b/ settings.json",
    "cd .claude && echo x > settings.json",
    "cd .claude; echo x >> settings.json",
    "git checkout -- .claude/settings.json",
    "git checkout HEAD~1 -- .claude/settings.json",
    "git restore .claude/settings.json",
])
def test_these_change_the_config(command):
    assert _rule(command) == "agent_config"


@pytest.mark.parametrize("command", [
    "mv a b",
    "mv notes.md .claude/",
    "mv -t .claude x",
    "cd .claude && cat settings.json",
    "cd src && sed -i s/a/b/ settings.json",
    "cd src && echo x > settings.json",
    "git checkout main",
    "git checkout -- src/app.py",
    "git restore src/app.py",
    "git diff .claude/settings.json",
    "git add .claude/settings.json",
])
def test_ordinary_work_stays_allowed(command):
    assert _rule(command) is None
