"""Checkpoints drafted for a swarm's work before its Start (a program_plan
job): for each workstream, commands its gate runs and questions its author is
asked after the work, with the answers expected. The laptop's agent reads the
repository and proposes them; the console shows them in the form, where the
owner changes them and signs them with the Start. The author never sees them
before its work (:mod:`axor_core.contracts.route`, ``context``).

The agent runs read-only, in a worktree of its own at the branch the swarm's
agents start at (:mod:`axor_wrap.agents.base_branch`). Its checks are run there once, and it is shown what
they said and asked again: a check with a wrong name fails as one of work not
done yet, and only what it said tells them apart.
"""
from __future__ import annotations

import json
import logging
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any

from axor_wrap.agents import base_branch, safe_git, try_out
from axor_wrap.agents.recipe_draft import DraftError, ask_once, forget_sessions_in, json_object

MAX_EACH = 3
MAX_CHECK = 2000
CHECK_S = 60.0
log = logging.getLogger(__name__)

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

AGAIN = """\


You proposed the checkpoints below. Your checks were then run on the repository as it \
is now, before any of the work. A check should fail now, and only because the work is \
not done. Read what each said: one that names a wrong argument, value, path or tool \
would fail on good work too, and one that passes now shows nothing unless it guards \
what must not change. Correct those and answer with the whole JSON object again.

Your checkpoints:
{plan}

What the checks said:
{said}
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
    try:
        base = base_branch.look(root).ref
    except ValueError as exc:
        raise DraftError(str(exc)) from None
    work = Path(tempfile.mkdtemp(prefix="axor-plan-"))
    try:
        made = safe_git.run(root, "worktree", "add", "--quiet", "--detach", str(work), base)
        if made.returncode:
            raise DraftError(f"{base} of {root} cannot be read: {made.stderr.strip()[:200]}")
        safe_git.pin(work)                            # before an agent is in it
        prompt = PROMPT.format(each=MAX_EACH, longest=MAX_CHECK, check=spec["check"], parts=listed,
                               feature=spec["feature"])
        plan = read_plan(ask_once(agent, prompt, work, role="program-plan"), parts)
        if plan["checks"] and try_out.available():
            again = AGAIN.format(plan=json.dumps({"parts": {
                ws: {k: plan[k].get(ws, []) for k in ("checks", "asks")} for ws in parts}}),
                said=_said(plan["checks"], work))
            try:
                plan = _corrected(plan, ask_once(agent, prompt + again, work, role="program-plan"), parts)
            except (DraftError, OSError) as exc:
                log.warning("the checks stay as first proposed: %s", exc)
    finally:
        safe_git.run(root, "worktree", "remove", "--force", str(work))
        shutil.rmtree(work, ignore_errors=True)
        safe_git.forget(work)
        forget_sessions_in(work)
    return {**plan, "agent": agent}


def _corrected(plan: dict[str, dict], answer: str, parts: dict[str, Any]) -> dict[str, dict]:
    """``plan`` with the second answer's corrections: what it does not speak of
    stays, a list it gives empty is taken out."""
    new, said = read_plan(answer, parts), json_object(answer, "checkpoints")["parts"]
    for ws in parts:
        for k in ("checks", "asks"):
            got = said.get(ws)
            if ws in plan[k] and ws not in new[k] and not (isinstance(got, dict) and got.get(k) == []):
                new[k][ws] = plan[k][ws]
    return new


def _said(checks: dict[str, list], work: Path) -> str:
    """What each check says on the code as it is now."""
    out = []
    for ws, commands in checks.items():
        for c in commands:
            code, said = try_out.run_in_copy(shlex.split(c), work, timeout=CHECK_S)
            out.append(f"- {ws}: {c}\n  " + (f"exit {code}: " if code is not None else "") + said.strip()[-800:])
    return "\n".join(out)
