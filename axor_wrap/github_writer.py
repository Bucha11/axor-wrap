"""Whether a person may write to a repository now, by GitHub's own word.

The role GitHub shows beside a comment (`author_association`) does not say it:
a member of the organization or an invited collaborator may have read or
triage access only. The factory asks for whom it hears (agents/factory), a
team runner for who asked for its job on GitHub (axor_wrap.worker)."""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


def gh(argv: list[str]) -> str:
    try:
        got = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{argv[0]} did not run: {type(exc).__name__}") from None
    if got.returncode:
        raise RuntimeError(got.stderr.strip()[:200] or f"{argv[0]} exited {got.returncode}")
    return got.stdout


def may_write(repo: str, login: str, run: Callable[[list[str]], str] = gh) -> bool:
    """Triage and read are not enough, whatever they are called there. Raises
    RuntimeError when GitHub does not say, so nobody is let in or passed over."""
    if not login or not _REPO.fullmatch(repo):
        return False
    try:
        said = json.loads(run(["gh", "api", f"repos/{repo}/collaborators/{quote(login, safe='')}/permission"]))
        return said["permission"] in ("admin", "write")
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):                    # no such person
            return False
        raise RuntimeError(f"GitHub did not say whether {login} may write to {repo}: {exc}") from None
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"GitHub did not say whether {login} may write to {repo}") from None
