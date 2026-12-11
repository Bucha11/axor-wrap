"""What a swarm host starts for one spawn: the coding agent, on the provider
account and model its lane runs (the signed spawn's labels), behind its meter.

A lane names ``agent`` (claude-code | qwen-code), ``provider`` (anthropic, or
a provider preset: qwen, deepseek, kimi, glm, openrouter, …) and ``model``.
The host finds the account for that provider among its machine's — the
provider accounts the plane holds for it, their keys sealed to this machine
(axor_wrap.remote.providers) — and starts the agent as a tree node starts
(axor_wrap.agents.runners.default_argv): non-interactive, the axor hooks on.

The agent never holds the provider's key. Its calls go to the host's meter,
which adds the key, lets through only the lane's model and prices each answer
from the plane's catalog. A model the catalog has no price for is not
started: the swarm's budget could not count it.

What the agent is told to do — the lane's focus, how to hand in a PR and
answer the gate's probes — is :func:`prompt`.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.swarm.meter import Meter, Route

ANTHROPIC_API = "https://api.anthropic.com"
ANTHROPIC = "anthropic"
OPENAI_API = "https://api.openai.com/v1"
OPENAI = "openai"
METERED = ("claude-code", "qwen-code", "codex")
# Codex on the meter: a model provider of its own, by its -c flags (TOML values)
CODEX_PROVIDER = "axor"
PriceOf = Callable[[str, str], "tuple[float, float, float, float] | None"]


class Refused(Exception):  # noqa: N818 - said to the operator as it is
    """This host cannot start the spawn as its lane says: why, in words."""


@dataclass
class Plan:
    argv: list[str]
    env: dict[str, str | None] = field(default_factory=dict)
    route: Route | None = None
    files: dict[str, str] = field(default_factory=dict)   # name in the work dir -> text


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


def price_lookup(table: Mapping[tuple[str, str], tuple[float, float, float, float]]) -> PriceOf:
    return lambda provider, model: table.get((provider, model)) or table.get(
        (provider, bare(model)))


def bare(model: str) -> str:
    return model.split("[", 1)[0].strip()


class Runtimes:
    """``accounts``: this machine's provider accounts (axor_wrap.remote.providers
    .PLANE.accounts); ``open_key``: an account's key, opened in memory;
    ``refuse``: raises when the team's policy turned the account's provider
    off; ``price_of``: (provider, model) -> its catalog row or None;
    ``anthropic_key``: the machine's own Anthropic API key, for lanes on
    Anthropic; ``command``: the host's own agent command (``--run``), for
    lanes that name no agent."""

    def __init__(self, *, meter: Meter | None, price_of: PriceOf,
                 accounts: Callable[[], list[dict[str, Any]]] = list,
                 open_key: Callable[[dict[str, Any]], str] | None = None,
                 refuse: Callable[[dict[str, Any], str], None] | None = None,
                 anthropic_key: str = "", openai_key: str = "",
                 command: list[str] | None = None,
                 focus: Callable[[str], str] = lambda lane: "", origin: str = "") -> None:
        self.meter, self.price_of, self.accounts = meter, price_of, accounts
        self.open_key, self.refuse = open_key, refuse
        self.anthropic_key, self.command = anthropic_key, command or []
        self.openai_key = openai_key
        self.focus, self.origin = focus, origin

    def plan(self, agent_id: str, labels: Mapping[str, Any]) -> Plan:
        agent = str(labels.get("agent") or "")
        if not agent:
            if not self.command:
                raise Refused(f"lane '{labels.get('lane')}' names no agent, and this host has "
                              "no agent command (--run) of its own")
            return Plan(list(self.command), self.meter.env(agent_id) if self.meter else {})
        if agent not in METERED:
            raise Refused(f"{agent} cannot run in a swarm: its calls cannot be metered here "
                          f"(use one of {', '.join(METERED)})")
        provider = str(labels.get("provider") or {"claude-code": ANTHROPIC,
                                                  "codex": OPENAI}.get(agent, ""))
        model = str(labels.get("model") or "")
        route, extra = self._route(agent, provider, model)
        env: dict[str, str | None] = dict(extra)
        if self.meter is not None:
            env.update(self.meter.env(agent_id, route))
        else:
            env.update(_direct(route))
        from axor_wrap.agents.runners import default_argv

        task = prompt(agent_id, str(labels.get("lane") or ""),
                      self.focus(str(labels.get("lane") or "")), self.origin)
        files: dict[str, str] = {}
        argv = default_argv(agent, route.model, task, read_only=False)
        if agent == "qwen-code":
            from axor_wrap.agents.runners import QWEN_DEFAULTS_ENV, qwen_settings

            files[".axor-qwen-defaults.json"] = json.dumps(qwen_settings({}))
            env[QWEN_DEFAULTS_ENV] = ".axor-qwen-defaults.json"   # made absolute by the launcher
            argv[1:1] = ["--auth-type", "openai"]
        if agent == "codex":
            argv[2:2] = codex_flags(str(env.pop("AXOR_METER_URL", "") or route.upstream))
        return Plan(argv, env, route, files)

    def _route(self, agent: str, provider: str, model: str) -> tuple[Route, dict[str, str]]:
        if agent == "codex" and provider != OPENAI:
            raise Refused(f"codex runs on OpenAI's API only (provider {OPENAI}), not {provider}")
        if provider == OPENAI:
            if agent == "claude-code":
                raise Refused("claude-code does not run on OpenAI's API — for GPT, a lane "
                              "runs claude-code on an openrouter account")
            if not self.openai_key:
                raise Refused("a lane on OpenAI needs OPENAI_API_KEY on this host "
                              "(a ChatGPT sign-in cannot be metered)")
            if not model:
                raise Refused(f"a {agent} lane on OpenAI names its model")
            row = self.price_of(OPENAI, model)
            if row is None:
                raise Refused(f"no price for {OPENAI} {model} in the plane's catalog — the "
                              "swarm's budget could not count its calls")
            style = "responses" if agent == "codex" else "openai"
            return Route(OPENAI_API, self.openai_key, auth="bearer", style=style, model=model,
                         price=row), {}
        if provider == ANTHROPIC:
            if agent != "claude-code":
                raise Refused(f"{agent} does not run on Anthropic's API")
            if not self.anthropic_key:
                raise Refused("a lane on Anthropic needs ANTHROPIC_API_KEY on this host "
                              "(a sign-in to Claude cannot be metered)")
            row = self.price_of(ANTHROPIC, model) if model else None
            return Route(ANTHROPIC_API, self.anthropic_key, model=model, price=row), {}
        from axor_wrap.remote import accounts as accounts_mod
        from axor_wrap.remote import providers

        found = [a for a in self.accounts() if a.get("provider") == provider
                 and accounts_mod.serves(a, agent) and a.get("state", "ready") == "ready"]
        if not found:
            raise Refused(f"this machine has no {providers.provider_name(provider)} account "
                          f"{agent} can use — add one under Settings → machines")
        account = found[0]
        if self.refuse is not None:
            try:
                self.refuse(account, agent)
            except ValueError as exc:
                raise Refused(str(exc)) from None
        preset = providers.preset(provider) or {}
        defaults = providers.env_for(account, None, agent)
        model = model or str(defaults.get("OPENAI_MODEL" if agent == "qwen-code"
                                          else "ANTHROPIC_MODEL") or "")
        if not model:
            raise Refused(f"lane names no model, and the {providers.provider_name(provider)} "
                          "account has none set")
        row = self.price_of(provider, model)
        if row is None:
            raise Refused(f"no price for {provider} {model} in the plane's catalog — the "
                          "swarm's budget could not count its calls")
        key = self.open_key(account) if self.open_key is not None else ""
        if agent == "qwen-code":
            url = providers.openai_url(account)
            if not url:
                raise Refused(f"the {providers.provider_name(provider)} account has no "
                              "OpenAI-compatible endpoint: Qwen Code cannot use it")
            return Route(url, key, auth="bearer", style="openai", model=model, price=row), {}
        auth = "bearer" if preset.get("auth") == providers.AUTH_TOKEN else "x-api-key"
        # the preset's own variables (a timeout, quiet traffic), never its key
        extra = {k: v for k, v in (preset.get("env") or {}).items()
                 if k not in providers.KEY_VARS}
        return Route(providers.base_url(account), key, auth=auth, model=model, price=row), extra


def codex_flags(base_url: str) -> list[str]:
    """Codex's -c flags for a model provider at ``base_url`` (the meter's, with
    this agent's token) whose key is in AXOR_METER_KEY, over the Responses
    API — whatever its own login or config says. Its sandbox lets it reach
    the network: it pushes its branch to the swarm's repository."""
    def toml(v: str) -> str:
        return json.dumps(v)        # a JSON string is a TOML basic string
    p = f"model_providers.{CODEX_PROVIDER}"
    flags = [f"model_provider={toml(CODEX_PROVIDER)}", f"{p}.name={toml(CODEX_PROVIDER)}",
             f"{p}.base_url={toml(base_url)}", f"{p}.env_key={toml('AXOR_METER_KEY')}",
             f"{p}.wire_api={toml('responses')}", "sandbox_workspace_write.network_access=true"]
    return [x for f in flags for x in ("-c", f)]


def _direct(route: Route) -> dict[str, str | None]:
    """Without a meter (--no-meter): the agent talks to the provider itself."""
    if route.style == "responses":
        return {"AXOR_METER_URL": route.upstream, "AXOR_METER_KEY": route.key}
    if route.style == "openai":
        return {"OPENAI_BASE_URL": route.upstream, "OPENAI_API_KEY": route.key,
                **({"OPENAI_MODEL": route.model} if route.model else {})}
    key_var = "ANTHROPIC_AUTH_TOKEN" if route.auth == "bearer" else "ANTHROPIC_API_KEY"
    other = "ANTHROPIC_API_KEY" if key_var == "ANTHROPIC_AUTH_TOKEN" else "ANTHROPIC_AUTH_TOKEN"
    out: dict[str, str | None] = {"ANTHROPIC_BASE_URL": route.upstream, key_var: route.key,
                                  other: None}
    if route.model:
        out["ANTHROPIC_MODEL"] = route.model
    return out


def work_files(work: Path, plan: Plan) -> None:
    for name, text in plan.files.items():
        (work / name).write_text(text)


__all__ = ["Plan", "Refused", "Runtimes", "codex_flags", "price_lookup", "price_table", "prompt", "work_files"]
