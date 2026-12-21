"""What Axor puts first on Claude Code's command line (axor_wrap.agents.hooks_on)."""
from __future__ import annotations

from axor_wrap.agents.hooks_on import kept


def claude(*args: str) -> list[str]:
    return ["claude", *on(), *args]


def on() -> list[str]:
    return kept("claude-code", [], {})[0]
