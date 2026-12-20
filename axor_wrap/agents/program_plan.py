"""Checkpoints drafted for a swarm's work before its Start (a program_plan
job): for each workstream, commands its gate runs and questions its author is
asked after the work, with the answers expected. The laptop's agent reads the
repository and proposes them; the console shows them in the form, where the
owner changes them and signs them with the Start. The author never sees them
before its work (:mod:`axor_core.contracts.route`, ``context``).

The agent runs once, read-only, in a worktree of its own at ``main``, where
the swarm's agents start too.
"""
from __future__ import annotations

import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from axor_wrap.agents.recipe_draft import DraftError, ask_once, forget_sessions_in, json_object

MAX_EACH = 3
MAX_CHECK = 2000

PROMPT = """\
Other agents will build the feature below in this repository, each its own part. \
Read the code you need and write the checkpoints that show whether each part was \
understood as the feature asks, not only whether it runs. Change nothing and do \
not build the feature. Answer only with one JSON object, nothing before or after it:

{{"parts": {{"<part>": {{"checks": ["<command>", ...], \
"asks": [{{"q": "<question>", "a": "<answer>"}}, ...]}}, ...}}}}

For each part, at most {each} of each:
- "checks": commands that exit 0 only when the part does what the feature asks. \
Each runs from the repository's root, offline, without a shell (no pipes, && or \
redirects) and without git (the files are there, their history is not), on this part merged with the parts it waits for, and no other. Write it \
on one line of at most {longest} characters: a longer one is dropped. Use \
the interpreter or tool of the command that checks everything: {check}. Check only \
behaviour the feature states, by the names it states; never a name, message or \
format the author is free to choose.
- "asks": questions put to the part's author after the work. Each has one short \
exact answer that follows from the feature (a value, a name, yes or no), about the \
point most easily misread: an edge case, a limit, what must not change. The author \
must be able to tell it from its own code without running it.
Leave out what the feature does not settle: a wrong check stops good work.

The parts, the files each may change, and what it waits for:
{parts}

The feature:
{feature}
"""


def read_plan(answer: str, parts: dict[str, Any]) -> dict[str, dict[str, list]]:
    """``{checks: {part: [command]}, asks: {part: [{q, a}]}}`` from the
    agent's answer; what does not have that form is left out."""
    said = json_object(answer, "checkpoints").get("parts")
    out: dict[str, dict[str, list]] = {"checks": {}, "asks": {}}
    for part, got in (said.items() if isinstance(said, dict) else ()):
        if part not in parts or not isinstance(got, dict):
            continue
        checks = [c.strip() for c in _list(got.get("checks")) if _command(c)]
        asks = [{"q": " ".join(q["q"].split()), "a": " ".join(q["a"].split())}
                for q in _list(got.get("asks")) if isinstance(q, dict) and all(
                    isinstance(q.get(k), str) and 0 < len(q[k].strip()) <= 500
                    and "=>" not in q[k] for k in "qa")]      # what the form splits them at
        if checks:
            out["checks"][part] = checks[:MAX_EACH]
        if asks:
            out["asks"][part] = asks[:MAX_EACH]
    if not out["checks"] and not out["asks"]:
        raise DraftError("The agent proposed no checkpoint — say more of what the swarm builds")
    return out


def _list(v: object) -> list:
    return v if isinstance(v, list) else []


def _command(c: object) -> bool:
    # one line: the form shows a command on each
    if not isinstance(c, str) or len(c) > MAX_CHECK or "\n" in c.strip():
        return False
    try:
        return bool(shlex.split(c))
    except ValueError:
        return False


def draft_plan(spec: dict[str, Any], root: Path, *, agent: str = "claude-code") -> dict[str, Any]:
    parts = spec["workstreams"]
    after = spec.get("after") or {}
    listed = "\n".join(f"- {ws}: {', '.join(paths)}"
                       + (f" (after {', '.join(after[ws])})" if after.get(ws) else "")
                       for ws, paths in parts.items())
    work = Path(tempfile.mkdtemp(prefix="axor-plan-"))
    git = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), "worktree"]
    try:
        made = subprocess.run([*git, "add", "--quiet", "--detach", str(work), "refs/heads/main"],
                              capture_output=True, text=True, check=False)
        if made.returncode:
            raise DraftError(f"{root} has no branch main to read: {made.stderr.strip()[:200]}")
        answer = ask_once(agent, PROMPT.format(each=MAX_EACH, longest=MAX_CHECK, check=spec["check"], parts=listed,
                                               feature=spec["feature"]), work, role="program-plan")
    finally:
        subprocess.run([*git, "remove", "--force", str(work)], capture_output=True, check=False)
        shutil.rmtree(work, ignore_errors=True)
        forget_sessions_in(work)
    return {**read_plan(answer, parts), "agent": agent}
