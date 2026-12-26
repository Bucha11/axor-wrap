"""What a program's task says to the agent that works on it, and what is asked
of the agent afterwards.

A program's gateway sends its tasks as JSON (``program_gateway._open``, a
review's in ``ProgramService._reviews``). :func:`brief` puts one into words.
:func:`probe` is the expectation probe (plan C3): after the work, the agent's
session is resumed once, with no tools, and asked what it was given and
whether its work passes. The gate sets the answer against what it saw
(:func:`axor_core.kernel.route.gate_verdict`); the answer never passes a gate.
"""
from __future__ import annotations

import json
import re

from axor_wrap.agents import checkpoints, deps, try_out

_VERDICT = re.compile(r"VERDICT:\s*(approve|changes)\.?", re.I)

_PROBE = ("Answer from what you know now; use no tools and change nothing. Reply with one JSON "
         'object and nothing else: {"workstream": "<the id of the workstream you were given>", '
         '"passes": <true if the acceptance check passes on your changes as they are now, '
         "false if it fails, null if you do not know>%s}")


def probe(asks: list[str]) -> str:
    """What the author is asked after its work; ``asks``: the program's own
    questions, seen by it now for the first time."""
    if not asks:
        return _PROBE % ""
    return (_PROBE % ', "answers": [<a string for each question below, in order: only the value, '
            'name, yes or no, as your changes behave now; "" if you do not know>]') + "\n\nQuestions:\n" + \
        "\n".join(f"{i}. {q}" for i, q in enumerate(asks, 1))


_NEGATED = re.compile(r"\b(?:not|no|never|none|neither|nor|without|cannot)\b|n['’]t\b")


def same_answer(said: str, expected: str) -> bool:
    """Alike but for case, spaces, quotes and a full stop; or ``said`` is a
    sentence that opens with what was expected, or holds it and denies nothing."""
    x, y = _plain(said), _plain(expected)
    if x == y or not y:
        return x == y
    at = re.search(rf"(?<![\w.-]){re.escape(y)}(?![\w-]|\.[\w.])", x)
    return at is not None and (at.start() == 0 or not _NEGATED.search(x))


def _plain(s: str) -> str:
    s = " ".join(s.casefold().split()).strip("\"'` ")
    if s.endswith(".") and not s.endswith(".."):      # "ab..." is a value
        s = s[:-1].rstrip("\"'` ")
    return s


def task_of(text: str) -> dict:
    """A program's task, or {}: a peer's plain text."""
    try:
        task = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return task if isinstance(task, dict) and task.get("program") else {}


def brief(task: dict, focus: str = "", runtime: str = "") -> str:
    """The task in words; ``focus``: what the swarm's spec says its lane does."""
    parts = [focus] if focus else []
    feature = str(task.get("feature") or "")
    review = task.get("review")
    if isinstance(review, dict):
        parts += [
            f"Review another agent's change: workstream {review.get('workstream')!r} of the "
            f"feature below. It is checked out here; see it with "
            f"`git diff {review.get('since') or 'program/' + task['program']}...HEAD`. Change nothing.",
            "You can only read: open files with your file tools, one plain command at a time in "
            "the shell. Do not run the project's check: the gate runs it after you, and not having run "
            "it is no reason to ask for changes.",
            *(["Before your verdict, run what the change does at least once, on the cases you doubt, and "
               "say what you saw: the axor_context tool try_out(script) runs a shell script on a copy "
               "of this worktree, offline and without git, and changes nothing here."
               + (f" Run the code with what the gate's check runs it with: `{deps.check_of(str(task['check']))}`"
                  " (its interpreter has the project's packages; a bare python3 may not)."
                  " Tests and examples the feature names that this check does not run are run by nobody but you: "
                  "run them all first."
                  + ("" if review.get("ended") else " Other parts of the feature may still be in the making: "
                     "one that fails only for want of them is no reason to ask for changes.")
                  if task.get("check") else "")]
              if try_out.available() else []),
            f"The feature:\n{feature}",
            *(["The change is large, and several reviewers read it side by side, each its own files. Yours:\n"
               + "\n".join(f"- {f}" for f in review["files"])
               + "\nRead all of these, and of the rest only what they need. For each, see that it keeps what its "
                 "docs and its callers promise: the types it returns, the errors it raises, the edge cases, that it "
                 "ends. Your verdict is about these files."
               + (" You, the first of them, also see whether anything the feature asks for is missing altogether."
                  if review.get("first") else "")] if review.get("files") else []),
            *([f"The rest of the change was reviewed while it was made, piece by piece. You also see to the whole, "
               f"`git diff --stat {review['whole']}...HEAD`: that where one piece calls or imports another, both mean "
               "the same, and that nothing the feature asks for is missing. Do not review the pieces again."]
              if review.get("whole") else []),
            *(["An earlier review asked for what follows. Ask for changes again if any of it was not dealt with, "
               f"whichever file it is in:\n{review['asked']}"] if review.get("asked") else []),
            *(["Look closely at these: code around the tests can hide one that fails.\n"
               + "\n".join(f"- {n}" for n in review["notes"])] if review.get("notes") else []),
            *(["What the program's owner expects, and what the author, asked after its work, "
               "answered differently. Check that the code does what the owner expects:\n"
               + "\n".join(f"- {e}" for e in review["expects"])] if review.get("expects") else []),
            "Approve it when it does its part of the feature, is correct, and weakens no test. "
            "Never ask for a test to be removed or renamed: the gate takes no such change, whoever added the test. "
            "One that is wrong or in the wrong place is mended where it is, or left. "
            "What the project's docs and docstrings said before this change is meant so. Before you ask for other "
            "behaviour, read those of every file it goes through, and ask for nothing against them unless the "
            "feature or its owner does. "
            "Otherwise say what must change, concretely: the author sees your words.\n"
            "End with exactly one line: VERDICT: approve   or   VERDICT: changes"]
        return "\n\n".join(parts)
    said = str(task.get("check") or "")
    check = deps.check_of(said)
    parts += [
        f"You work on one part of a feature, in a git worktree of your own.\n\n"
        f"The feature:\n{feature}",
        f"Your part is the workstream {task.get('workstream')!r}: change only files matching "
        f"{', '.join(map(str, task.get('paths') or []))}. Changes to any other file are left out.",
        "It is accepted when " + (f"`{check}` passes" if check else "the program's check passes")
        + " on it merged with the others' work, any acceptance check of the program's own "
          "(not shown to you) passes, no test that was there is removed, skipped or "
          "asserts less, and another agent approves it.",
        "Leave your changes in the working tree: they are committed for you when you finish. "
        "Do not push or switch branches."]
    if try_out.available():
        parts.append("To try code out, give the script to the axor_context tool try_out(script): it runs on a copy of "
                     "this worktree. A script of your own in a temporary folder, or one piped into an interpreter, "
                     "may be refused here. A refused call is no question for the person: do it with try_out and the "
                     "editing tools. Ask them only what the task itself leaves open.")
    if said != check:
        parts.append("If you change what the project depends on, change its manifest and its lock file: "
                     "the gate installs from them.")
    route = checkpoints.of(str(task["program"]), str(task.get("workstream") or ""))
    if route and runtime != "codex":                 # nobody checks them there (swarm_run)
        parts.append(checkpoints.words(route))
    if isinstance(task.get("context"), list) and task["context"]:
        from axor_wrap.agents.factory_leg import marked

        parts.append("How your part meets the others', read from the code by a program. Hold to it. "
                     + marked([str(c) for c in task["context"]]))
    if task.get("misleading"):
        parts.append(str(task["misleading"]))
    if left := [x for x in task.get("left") or [] if isinstance(x, dict)]:
        from axor_wrap.agents.factory_leg import marked

        parts.append("Work done before on files of yours did not go in, and is not in this worktree. Look at it before "
                     f"you begin (`git diff program/{task['program']}...<commit>`, where this repository has it), "
                     "take what is right in it, and mind why it was refused. " + marked([
                         f"{x.get('workstream')}, commit {x.get('head')}, changed {', '.join(map(str, x.get('files') or []))}: "
                         + "; ".join(map(str, x.get("why") or ["not said"])) for x in left]))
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
        others = previous.get("others")
        if isinstance(others, dict) and others:
            parts.append("It was also tried together with the parts below, which did not go in either: yours may need "
                         "one of them, or one of them yours. See what they changed, and fit yours to it; the next "
                         "time they are tried together again, as they are then.\n"
                         + "\n".join(f"- {w}: `git diff program/{task['program']}...{sha}`" for w, sha in sorted(others.items())))
    return "\n\n".join(parts)


def verdict_of(answer: str) -> str:
    """A reviewer's last word: approve | changes, "" when it gave none, or
    said more after it. Markdown around it changes nothing."""
    lines = [s for line in answer.splitlines() if (s := re.sub(r"[*_`#>]", "", line).strip())]
    got = _VERDICT.fullmatch(lines[-1]) if lines else None
    return got.group(1).lower() if got else ""


def probe_answer(text: str, asks: list[str] | None = None) -> dict:
    """The probe's answer, read structurally: ``{workstream, passes}`` or {}.
    ``answers``: question -> answer, when each of ``asks`` got one.
    ``passes`` is None when the agent does not know: no belief to set against."""
    start, end = text.find("{"), text.rfind("}")
    try:
        got = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    if not isinstance(got, dict) or not isinstance(got.get("workstream"), str) or \
            "passes" not in got or not isinstance(got["passes"], bool | None):
        return {}
    answers = got.get("answers")
    return {"workstream": got["workstream"][:64], "passes": got["passes"],
            **({"answers": {q: str(a)[:300] for q, a in zip(asks, answers, strict=True)}}
               if asks and isinstance(answers, list) and len(answers) == len(asks) else {})}
