"""What a swarm host starts for one spawn: the coding agent its lane runs
(the signed spawn's labels), on the machine's own account for it, as any axor
session starts.

A lane names ``agent`` (claude-code | codex | qwen-code), ``provider`` and
``model``. With no provider — or the agent's own (anthropic for Claude Code,
openai for Codex, qwen for Qwen Code) and no provider account of it here —
the agent runs on the machine's sign-in: the subscription its person is
logged in with (``axor_wrap.remote.accounts``). Another provider (qwen,
deepseek, kimi, glm, openrouter, …) is one of the machine's provider
accounts, its key sealed to this machine and opened as the agent starts
(``accounts.spawn_env``), as for every session started on it.

It starts as a tree node starts (``axor_wrap.agents.runners.default_argv``):
non-interactive, the axor hooks on — the sidecar sees and governs each of its
calls, and its transcript says what it spent (``axor_wrap.swarm.spend``).

What the agent is told to do — the lane's focus, how to hand in a PR and
answer the gate's probes — is :func:`prompt`.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from axor_wrap.swarm.spend import SIGN_IN, Prices

AGENT_KINDS = ("claude-code", "codex", "qwen-code")


class Refused(Exception):  # noqa: N818 - said to the operator as it is
    """This host cannot start the spawn as its lane says: why, in words."""


@dataclass
class Plan:
    argv: list[str]
    env: dict[str, str | None] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)   # name in the work dir -> text
    agent: str = ""                 # claude-code | codex | qwen-code ("": the host's --run)
    provider: str = ""              # what its tokens are priced as
    model: str = ""


def prompt(agent: str, lane: str, focus: str, origin: str) -> str:
    """The standing task of a swarm agent: its lane's focus, and the host's
    protocol (the same for every agent, whatever model runs it)."""
    safe = agent.replace("/", "-").replace("#", "-")
    return f"""You are {agent}, one agent of a swarm working on one repository, in lane '{lane}'.

Your lane's focus:
{focus or "(none given: improve the repository where its tests and code show it needs it)"}

How you work here:
- ./repo is your clone of the swarm's repository (remote 'origin': {origin}).
  Start each change from the newest main: git fetch origin && git checkout -B <branch> origin/main.
- Make one small, self-contained change at a time, with tests. Never delete,
  skip or loosen a test to make a change pass: the merge gate refuses it.
- Push it to a branch of your own, agent/{safe}-<n> (n counts up), then hand it
  in: write outbox/pr-{safe}-<n>.json with {{"pr": "{safe}-<n>", "branch": "agent/{safe}-<n>",
  "head_sha": "<the commit you pushed>"}}. The swarm's gate tests it and merges it.
- inbox/ may hold questions from the gate (probe-*.json) about main as it is
  now: answer each in the file it names, in the format it gives, from the code
  on origin/main. Reviews asked of you (review-*.json): write
  outbox/review-<pr>.json with {{"pr", "head_sha", "verdict": "approve" | "request_changes"}}.
- Keep going, change after change, until your lane's focus is done or you are
  stopped. Do not wait for merges; do not open more than two unmerged PRs at once.
"""


def price_table(catalog: Mapping) -> dict[tuple[str, str], tuple[float, float, float, float]]:
    """The plane's catalog (GET /v1/models/catalog) as (provider, model) ->
    (input, output, cache write, cache read), USD per 1M tokens. A row with
    no input or output price is not one: never guessed."""
    out = {}
    for provider in catalog.get("providers") or ():
        pid = str(provider.get("id") or "")
        for m in provider.get("models") or ():
            p = m.get("price") or m
            if not isinstance(p, Mapping) or p.get("input") is None or p.get("output") is None:
                continue
            inp, outp = float(p["input"]), float(p["output"])
            write = float(p["cache_write"]) if p.get("cache_write") is not None else inp
            read = float(p["cache_read"]) if p.get("cache_read") is not None else inp
            mid = str(m.get("id") or m.get("model") or "")
            out[(pid, mid)] = (inp, outp, write, read)
            out.setdefault((pid, bare(mid)), (inp, outp, write, read))
    return out


def bare(model: str) -> str:
    return model.split("[", 1)[0].strip()


class Runtimes:
    """``signins``: this machine's own agent folders (``accounts.detect``);
    ``accounts``: its provider accounts (``providers.PLANE.accounts``);
    ``env_of``: what a session of an account starts with
    (``accounts.spawn_env``, which opens a provider account's key);
    ``refuse``: raises when the team's policy turned the account's provider
    off; ``prices``: the plane's catalog; ``command``: the host's own agent
    command (``--run``), for lanes that name no agent."""

    def __init__(self, *, prices: Prices,
                 signins: Callable[[], list[dict[str, Any]]] = list,
                 accounts: Callable[[], list[dict[str, Any]]] = list,
                 env_of: Callable[[dict[str, Any], str], dict[str, str]] | None = None,
                 refuse: Callable[[dict[str, Any], str], None] | None = None,
                 command: list[str] | None = None,
                 focus: Callable[[str], str] = lambda lane: "", origin: str = "") -> None:
        self.prices, self.signins, self.accounts = prices, signins, accounts
        self.env_of, self.refuse = env_of, refuse
        self.command = command or []
        self.focus, self.origin = focus, origin

    def plan(self, agent_id: str, labels: Mapping[str, Any]) -> Plan:
        agent = str(labels.get("agent") or "")
        lane = str(labels.get("lane") or "")
        if not agent:
            if not self.command:
                raise Refused(f"lane '{lane}' names no agent, and this host has no agent "
                              "command (--run) of its own")
            return Plan(list(self.command))
        if agent not in AGENT_KINDS:
            raise Refused(f"no agent {agent!r} here (one of {', '.join(AGENT_KINDS)})")
        own = SIGN_IN[agent]
        provider = str(labels.get("provider") or own)
        model = str(labels.get("model") or "")
        account = self._account(agent, provider, own)
        if self.refuse is not None:
            try:
                self.refuse(account, agent)
            except ValueError as exc:
                raise Refused(str(exc)) from None
        if not self.prices.has(provider):
            raise Refused(f"the plane's catalog prices nothing of {provider}: the swarm's "
                          "budget could not count this agent's tokens")
        env: dict[str, str | None] = dict(self.env_of(account, agent) if self.env_of else {})
        from axor_wrap.agents.runners import default_argv

        task = prompt(agent_id, lane, self.focus(lane), self.origin)
        files: dict[str, str] = {}
        argv = default_argv(agent, model, task, read_only=False)
        if agent == "qwen-code":
            from axor_wrap.agents.runners import QWEN_DEFAULTS_ENV, qwen_settings

            files[".axor-qwen-defaults.json"] = json.dumps(qwen_settings({}))
            env[QWEN_DEFAULTS_ENV] = ".axor-qwen-defaults.json"   # made absolute by the launcher
            if account.get("provider"):
                argv[1:1] = ["--auth-type", "openai"]
        if agent == "codex":
            # it pushes its branch to the swarm's repository from its sandbox
            argv[2:2] = ["-c", "sandbox_workspace_write.network_access=true"]
        return Plan(argv, env, files, agent=agent, provider=provider,
                    model=model or str(env.get("ANTHROPIC_MODEL") or env.get("OPENAI_MODEL")
                                       or ""))

    def _account(self, agent: str, provider: str, own: str) -> dict[str, Any]:
        from axor_wrap.remote import accounts as accounts_mod
        from axor_wrap.remote import providers

        found = [a for a in self.accounts() if a.get("provider") == provider
                 and accounts_mod.serves(a, agent) and a.get("state", "ready") == "ready"]
        if found:
            return found[0]
        if provider == own:
            mine = [a for a in self.signins() if a.get("agent") == agent
                    and not a.get("provider")]
            if mine:
                return next((a for a in mine if a.get("standard")), mine[0])
            raise Refused(f"{agent} is not signed in on this machine — sign in to it "
                          "there, or give the lane a provider account")
        raise Refused(f"this machine has no {providers.provider_name(provider)} account "
                      f"{agent} can use — add one under Settings → machines")


def work_files(work, plan: Plan) -> None:  # noqa: ANN001 - a Path
    for name, text in plan.files.items():
        (work / name).write_text(text)


__all__ = ["AGENT_KINDS", "Plan", "Refused", "Runtimes", "price_table", "prompt", "work_files"]
