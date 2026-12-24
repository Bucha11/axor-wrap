"""A tree recipe drafted from words: the console's "describe it" (a
recipe_draft job). The laptop's agent reads what its owner wrote and answers
with a recipe's nodes, checked here as a queued tree's are; the console opens
them in the node editor, where its owner changes or saves them.

The agent runs once, read-only, in an empty folder of its own: it needs no
repository, only the words and what a node may say.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.agents.tree import TreeSpecError, parse_tree

TIMEOUT_S = 300.0
MAX_NODES = 8


class DraftError(Exception):
    """No recipe came of the words; the error is the sentence the console shows."""

PROMPT = """\
Turn the description below into a recipe: a tree of coding agents that a tool \
runs on a coding task given later. Do not use any tool and do not do the task: \
answer only with one JSON object, nothing before or after it:

{{"name": "<a short name, at most 60 characters>",
  "about": "<one line: what the recipe does>",
  "nodes": {{"<node name>": {{...}}, ...}}}}

Nodes run in the order written; a node waits for the one before it unless it \
says "after". 1 to {max_nodes} nodes. A node name is letters, digits, _ or -, \
at most 32 (plan, build, review, ...). A node has:
- "agent": "claude-code", "codex" or "qwen-code" (required)
- "model": a model name, only if the description names one
- "access": "read" for a node that only reads (plans, reviews); leave it out \
for one that changes files
- "out": "plan" for a planning node whose answer the next nodes follow; \
"findings" for a reviewer's list; leave it out otherwise
- "after": the list of earlier node names it waits for; [] for a node that \
starts at once, alongside the first
- "count": 2 to 8 to run it that many times side by side (each attempt in a \
worktree of its own); the next single node then compares them: leave its \
"access" out (it merges the kept attempt by hand when git cannot) and say in its \
prompt to end its answer with a line `KEEP: <number>`
- "prompt": what this node should do, when its name does not say it
- "fallback": the other agent ("codex" for a claude-code node, "claude-code" \
otherwise), which takes the node over when its own agent cannot work; add it \
unless the description says otherwise

Description:
{text}
"""


def json_object(answer: str, what: str = "a recipe") -> dict[str, Any]:
    """The JSON object in an agent's answer: the whole answer, a fenced block,
    or the span from the first { to the last }."""
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", answer, re.S)
    for text in (answer.strip(), fenced.group(1) if fenced else "",
                 answer[answer.find("{"):answer.rfind("}") + 1]):
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise DraftError(f"The agent did not answer with {what} — describe it again, "
                     "perhaps in other words")


def read_draft(answer: str) -> dict[str, Any]:
    """A recipe from the agent's answer: {name, about, nodes}, its nodes
    checked as a queued tree's are (no command: a node is an agent)."""
    found = json_object(answer)
    nodes = found.get("nodes")
    if not isinstance(nodes, dict) or not 1 <= len(nodes) <= MAX_NODES:
        raise DraftError(f"The agent's recipe has no nodes, or more than {MAX_NODES} — "
                         "describe it again")
    if any(not isinstance(n, dict) or "command" in n for n in nodes.values()):
        raise DraftError("The agent's recipe has a node that is not an agent — describe it again")
    try:
        parse_tree({"task": "t", "nodes": nodes})
    except TreeSpecError as exc:
        raise DraftError(f"The agent's recipe does not hold together: {exc} — describe it "
                         "again") from None
    return {"name": " ".join(str(found.get("name") or "").split())[:60],
            "about": " ".join(str(found.get("about") or "").split())[:200],
            "nodes": nodes}


def draft_recipe(text: str, *, agent: str = "claude-code") -> dict[str, Any]:
    """Ask the agent for a recipe described by ``text``; what read_draft
    makes of its answer, and the answer itself."""
    work = Path(tempfile.mkdtemp(prefix="axor-recipe-"))
    try:
        answer = ask_once(agent, PROMPT.format(text=text, max_nodes=MAX_NODES), work,
                          role="recipe-draft")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        forget_sessions_in(work)
    return {**read_draft(answer), "agent": agent}


def ask_once(agent: str, prompt: str, work: Path, *, role: str, model: str = "",
             within: float = TIMEOUT_S, root: str = "", session: Callable[[str], None] | None = None) -> str:
    """One read-only run of ``agent`` in ``work``, governed as any node: its answer.
    ``root``: the session it goes on from; ``session`` is told its own."""
    from axor_wrap.agents import client
    from axor_wrap.agents.contract import refusal

    if (why := refusal(agent)) is not None:      # plan R1: only a governed runtime
        raise ValueError(why)
    from axor_wrap.agents.runners import (
        QWEN_DEFAULTS_ENV,
        copy_of,
        default_argv,
        governed,
        parse_output,
        session_of,
        write_qwen_settings,
    )
    from axor_wrap.windows import cli_argv

    env = dict(os.environ)
    env.update({"AXOR_NODE_ID": f"{role}.{agent}.{uuid.uuid4().hex[:8]}",
                "AXOR_ROLE": role, "AXOR_ACCESS": "read"})
    client.ensure_sidecar(client.workspace_root(str(work)))
    client.issue_node(client.workspace_root(str(work)), env["AXOR_NODE_ID"], env)
    fd, last = tempfile.mkstemp(prefix="axor-last-", suffix=".txt")
    os.close(fd)
    settings = write_qwen_settings(env) if agent == "qwen-code" else ""
    if settings:
        env[QWEN_DEFAULTS_ENV] = settings
    argv, env = governed(agent, default_argv(agent, model, prompt, read_only=True,
                                             last_message_file=last, services=False), env)
    argv = cli_argv(copy_of(root, argv) if root and agent == "claude-code" else argv)
    try:
        proc = subprocess.run(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=within, check=False)
        answer, _ = parse_output(agent, proc.stdout, Path(last).read_text(errors="replace"))
        if proc.returncode != 0:
            said = answer or proc.stderr.strip()[-400:]
            raise DraftError(f"The agent exited {proc.returncode}: {said}")
        if session is not None:
            session(session_of(agent, proc.stdout))
    except subprocess.TimeoutExpired:
        raise DraftError(f"The agent did not answer within {within:.0f}s — try again") from None
    finally:
        os.unlink(last)
        if settings:
            os.unlink(settings)
    return answer


def forget_sessions_in(work: Path) -> None:
    """The draft's own agent session (its hooks recorded it, in a scratch
    folder now gone) is no session of the person's: off the machine's list."""
    from axor_wrap.remote import registry

    for rec in registry.load_all():
        if rec.get("cwd") == str(work):
            registry.forget(str(rec.get("agent") or ""), str(rec.get("session_id") or ""))
