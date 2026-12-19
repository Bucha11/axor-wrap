"""What a program's task says to the agent that works on it, and what is asked
of the agent afterwards.

A program's gateway sends its tasks as JSON (``program_gateway._open``, a
review's in ``ProgramService._reviews``). :func:`brief` puts one into words.
:data:`PROBE` is the expectation probe (plan C3): after the work, the agent's
session is resumed once, with no tools, and asked what it was given and
whether its work passes. The gate sets the answer against what it saw
(:func:`axor_core.kernel.route.gate_verdict`); the answer never passes a gate.
"""
from __future__ import annotations

import json
import re

_VERDICT = re.compile(r"VERDICT:\s*(approve|changes)\.?", re.I)

PROBE = ("Answer from what you know now; use no tools and change nothing. Reply with one JSON "
         'object and nothing else: {"workstream": "<the id of the workstream you were given>", '
         '"passes": <true if the acceptance check passes on your changes as they are now, '
         "false if it fails, null if you do not know>}")


def task_of(text: str) -> dict:
    """A program's task, or {}: a peer's plain text."""
    try:
        task = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return task if isinstance(task, dict) and task.get("program") else {}


def brief(task: dict, focus: str = "") -> str:
    """The task in words; ``focus``: what the swarm's spec says its lane does."""
    parts = [focus] if focus else []
    feature = str(task.get("feature") or "")
    review = task.get("review")
    if isinstance(review, dict):
        parts += [
            f"Review another agent's change: workstream {review.get('workstream')!r} of the "
            f"feature below. It is checked out here; see it with "
            f"`git diff program/{task['program']}...HEAD`. Change nothing.",
            "You can only read: open files with your file tools, one plain command at a time in "
            "the shell. Do not run the tests: the gate runs them after you, and not having run "
            "them is no reason to ask for changes.",
            f"The feature:\n{feature}",
            *(["Look closely at these: code around the tests can hide one that fails.\n"
               + "\n".join(f"- {n}" for n in review["notes"])] if review.get("notes") else []),
            "Approve it when it does its part of the feature, is correct, and weakens no test. "
            "Otherwise say what must change, concretely: the author sees your words.\n"
            "End with exactly one line: VERDICT: approve   or   VERDICT: changes"]
        return "\n\n".join(parts)
    check = str(task.get("check") or "")
    parts += [
        f"You work on one part of a feature, in a git worktree of your own.\n\n"
        f"The feature:\n{feature}",
        f"Your part is the workstream {task.get('workstream')!r}: change only files matching "
        f"{', '.join(map(str, task.get('paths') or []))}. Changes to any other file are left out.",
        "It is accepted when " + (f"`{check}` passes" if check else "the program's check passes")
        + " on it merged with the others' work, no test that was there is removed, skipped or "
          "asserts less, and another agent approves it.",
        "Leave your changes in the working tree: they are committed for you when you finish. "
        "Do not push or switch branches."]
    previous = task.get("previous")
    if isinstance(previous, dict):
        start = "This worktree starts without it."
        if previous.get("conflicts"):
            start = (f"It conflicts with work merged since, so this worktree starts from that; "
                     f"the attempt is commit {previous['head']} (git show): do its part anew.")
        elif previous.get("head"):
            start = "This worktree starts from it, with the others' merged work."
        parts.append(f"An earlier attempt did not go in. {start} Why:\n"
                     + "\n".join(f"- {w}" for w in previous.get("why") or ["not said"]))
        facts = [f"- gate {g}: {'reached' if f.get('reached') else 'not reached'}: {f.get('saw')}"
                 for g, f in (previous.get("gates") or {}).items() if isinstance(f, dict)]
        if facts:
            parts.append("What the gate itself saw (checked facts, whatever the earlier "
                         "attempt believed):\n" + "\n".join(facts))
    return "\n\n".join(parts)


def verdict_of(answer: str) -> str:
    """A reviewer's last word: approve | changes, "" when it gave none."""
    last = next((s.strip(" *_`") for s in reversed(answer.splitlines()) if s.strip(" *_`")), "")
    got = _VERDICT.fullmatch(last)
    return got.group(1).lower() if got else ""


def probe_answer(text: str) -> dict:
    """The probe's answer, read structurally: ``{workstream, passes}`` or {}.
    ``passes`` is None when the agent does not know: no belief to set against."""
    start, end = text.find("{"), text.rfind("}")
    try:
        got = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    if not isinstance(got, dict) or not isinstance(got.get("workstream"), str) or \
            "passes" not in got or not isinstance(got["passes"], bool | None):
        return {}
    return {"workstream": got["workstream"][:64], "passes": got["passes"]}
