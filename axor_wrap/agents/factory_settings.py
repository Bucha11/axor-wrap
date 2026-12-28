"""How a repository's factory works: every choice its owner has, with what it
is when they say nothing. The console composes them, this machine reads them
strictly, says them in its own words and signs (keys._post_factory)."""
from __future__ import annotations

import re
import time
from collections.abc import Iterable, Mapping
from typing import Any

WAYS = ("single", "tree", "swarm")
RUNTIMES = {"claude-code": "anthropic", "codex": "openai"}
DEFAULTS: dict[str, Any] = {
    "label": "axor:ready",     # the label that is the go
    "who": [],                 # GitHub logins whose label counts; none: anyone who may label
    "mode": "auto",            # auto: an agent decides; or always one of WAYS
    "ways": ["single", "tree", "swarm"],                     # what auto may choose
    "agents": 0,               # of a swarm on one issue, at once; 0: as many as fit this machine
    "agent": {"runtime": "claude-code", "model": ""},        # writes
    "others": [],              # more of them, each a lane of its own in a swarm; each runtime once
    "reviewer": {"runtime": "claude-code", "model": ""},     # reviews in a swarm
    "planner": {"model": ""},  # reads the issue and decides; leads a swarm
    "approve": "never",        # wait for `@axor go` on the plan: never | big | always
    "base": "",                # the branch pull requests go to; "": the default one
    "draft": False,            # open them as drafts
    "ci": True,                # a red CI goes back to the agent
    "comments": True,          # so do reviews and @axor comments on the pull request
    "checkpoints": "ask",      # ask: code and agent (of a swarm the code only); look: the code only; off
    "at_once": 2,              # issues worked on at once
    "rounds": 4,               # for one issue by itself
    "tokens_issue": 5_000_000, # a ceiling, in tokens without cache reads; 0: none (a swarm is signed one)
    "tokens_day": 0,
    "hours": None,             # {"from": 9, "to": 19, "days": [0..6]}: new work only then
    "notes": "",               # what every agent of this repository is told
    "outside": {},             # what your own tools may hand over (axor_wrap.work): OUTSIDE, as said
    "engines": {},             # the tools a lead may hand work to (outside-tools §11): ENGINES, as said
}
# work handed over by another tool on this computer (Orca, bb, T3 Code, Gnomish, a CLI):
# an agent may have read a page telling it to, so a swarm waits for a person
OUTSIDE_WAYS = ("single", "tree", "swarm", "engine")
DELIVER = ("branch", "pr", "into")          # into: the working copy of the Gnomish stage that asked
INTO_FROM = "gnomish"                       # the one tool that may ask for into
OUTSIDE: dict[str, Any] = {
    "from": [],                # tools whose submissions are taken: orca, bb, t3code, paseo, vibekanban, symphony, gastown, claudesquad, gnomish, cli, mcp, acp; none: nothing
    "ways": ["single", "tree"],                              # what they may ask for; auto when it chooses among these only
    "go": {"single": "never", "tree": "never", "swarm": "always", "engine": "always"},   # a person's go first
    "at_once": 2,              # items from outside worked on at once, within at_once
    "tokens_item": 0,          # a ceiling an item; 0: tokens_issue
    "deliver": ["branch"],     # a branch here, a pull request, or into a Gnomish stage's working copy
    "level": "contained",      # the least guard their work may run under (outside-tools §7)
}
DELIVERED = {"branch": "a branch here", "pr": "a pull request", "into": "the working copy of the Gnomish stage that asked"}
# the guard a place an agent runs in holds, strongest first; "none" is never enough
LEVELS = ("per_call", "per_call_in_box", "contained", "result")
ENGINE_KEYS = {"gnomish": {"on"}, "legion": {"on", "harness", "model", "inference", "dataset"}}
HARNESSES = ("claude-code", "codex", "pi")
_ENGINE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_LANES = {*RUNTIMES, "qwen-code", "parts", "review", "lead", "root"}     # an engine's lane in a swarm has its name
_DATASET = re.compile(r"[A-Za-z0-9_.-]{1,96}/[A-Za-z0-9_.-]{1,96}")
_TOOL = re.compile(r"[a-z][a-z0-9-]{0,30}")
_CHOICES = {"mode": ("auto", *WAYS), "approve": ("never", "big", "always"), "checkpoints": ("ask", "look", "off")}
_RANGE = {"agents": (0, 64), "at_once": (1, 5), "rounds": (1, 10), "tokens_issue": (0, 10**9), "tokens_day": (0, 10**10)}
LEAST = 100_000                # tokens a swarm is signed: its lanes have theirs out of them
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._/-]{0,48}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]-]{0,80}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")
_ENGINE_RUNTIME = re.compile(r"engine:[a-z0-9][a-z0-9-]{0,30}")    # another tool writes (outside-tools §11.1)


def read(said: Any) -> dict[str, Any]:  # noqa: ANN401 - a console's JSON
    """The settings whole; ValueError names what does not hold. A field this
    version does not know is refused, not dropped: it was meant to do something."""
    if not isinstance(said, Mapping):
        raise ValueError("the settings are a map")
    unknown = set(said) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"this axor-wrap does not know {', '.join(sorted(map(str, unknown)))}: update it")
    out = {**DEFAULTS, **said}
    for k, choices in _CHOICES.items():
        _that(out[k] in choices, f"{k} is one of {', '.join(choices)}")
    for k, (low, high) in _RANGE.items():
        _that(isinstance(out[k], int) and not isinstance(out[k], bool) and low <= out[k] <= high,
              f"{k} is {low} to {high}")
    for k in ("draft", "ci", "comments"):
        _that(isinstance(out[k], bool), f"{k} is yes or no")
    _that(isinstance(out["label"], str) and _LABEL.fullmatch(out["label"]), "label is a GitHub label")
    _that(out["label"].lower() not in {f"axor:{w}" for w in WAYS}, "label is not one that names a way to work")
    _that(isinstance(out["who"], list) and len(out["who"]) <= 50 and all(
        isinstance(x, str) and _LOGIN.fullmatch(x) for x in out["who"]), "who is GitHub logins")
    _that(isinstance(out["ways"], list) and out["ways"] and all(w in WAYS for w in out["ways"]),
          f"ways are some of {', '.join(WAYS)}")
    out["ways"] = [w for w in WAYS if w in out["ways"]]
    if swarms(out):
        _that(out["tokens_issue"] >= LEAST, f"a swarm is signed how many tokens it may take: tokens_issue is {LEAST:,} or more, or swarm is no way here")
    _that(isinstance(out["others"], list), "others is a list")
    others = {f"others {i + 1}": x for i, x in enumerate(out["others"])}
    for k, got in {**{k: out[k] for k in ("agent", "reviewer", "planner")}, **others}.items():
        _that(isinstance(got, Mapping) and set(got) <= {"runtime", "model"}
              and _MODEL.fullmatch(str(got.get("model") or "")), f"{k} is a runtime and a model")
        if k == "planner":
            out[k] = {"model": str(got.get("model") or "")}
            continue
        # the writer of a single issue may be another tool (outside-tools §11.1); in a swarm one is a lane of its own (lanes)
        _that(got.get("runtime") in RUNTIMES or (k == "agent" and isinstance(got.get("runtime"), str) and _ENGINE_RUNTIME.fullmatch(got["runtime"])),
              f"{k} runs {' or '.join(RUNTIMES)}" + (", or engine:<a name of the settings' engines>" if k == "agent" else ""))
        (others if k in others else out)[k] = {"runtime": got["runtime"], "model": str(got.get("model") or "")}
    out["others"] = list(others.values())
    _that(len({x["runtime"] for x in (out["agent"], *out["others"])}) > len(others), "each of its agents has a runtime of its own")
    _that(isinstance(out["base"], str) and (not out["base"] or (
        _BRANCH.fullmatch(out["base"]) and ".." not in out["base"])), "base is a branch")
    _that(isinstance(out["notes"], str) and len(out["notes"]) <= 2000, "notes are at most 2000 characters")
    out["outside"] = _outside(out["outside"])
    out["engines"] = _engines(out["engines"])
    h = out["hours"]
    _that(h is None or (isinstance(h, Mapping) and set(h) == {"from", "to", "days"}
                        and all(isinstance(h[k], int) and 0 <= h[k] <= 24 for k in ("from", "to")) and h["from"] != h["to"]
                        and isinstance(h["days"], list) and h["days"] and set(h["days"]) <= set(range(7))),
          "hours are from and to, 0 to 24, on some days")
    return out


def _outside(said: Any) -> dict[str, Any]:  # noqa: ANN401
    _that(isinstance(said, Mapping), "outside is a map")
    unknown = set(said) - set(OUTSIDE)
    if unknown:
        raise ValueError(f"this axor-wrap does not know outside.{', outside.'.join(sorted(map(str, unknown)))}: update it")
    out = {**OUTSIDE, **said}
    _that(isinstance(out["from"], list) and len(out["from"]) <= 20 and all(
        isinstance(x, str) and _TOOL.fullmatch(x) for x in out["from"]), "outside.from is names of tools")
    _that(isinstance(out["ways"], list) and all(w in OUTSIDE_WAYS for w in out["ways"]),
          f"outside.ways are some of {', '.join(OUTSIDE_WAYS)}")
    _that(isinstance(out["go"], Mapping) and set(out["go"]) <= set(OUTSIDE_WAYS)
          and all(v in ("never", "big", "always") for v in out["go"].values()),
          f"outside.go is, for each of {', '.join(OUTSIDE_WAYS)}: never, big or always")
    _that(isinstance(out["deliver"], list) and out["deliver"] and all(d in DELIVER for d in out["deliver"]),
          "outside.deliver is some of branch, pr and into")
    _that("into" not in out["deliver"] or INTO_FROM in out["from"],
          "outside.deliver into is for Gnomish's stages alone: add gnomish to outside.from, or take into away")
    _that(out["level"] in LEVELS, f"outside.level is one of {', '.join(LEVELS)}")
    for k, (low, high) in {"at_once": (1, 5), "tokens_item": (0, 10**9)}.items():
        _that(isinstance(out[k], int) and not isinstance(out[k], bool) and low <= out[k] <= high,
              f"outside.{k} is {low} to {high}")
    return {**out, "from": sorted(set(out["from"])), "ways": [w for w in OUTSIDE_WAYS if w in out["ways"]],
            "go": {**OUTSIDE["go"], **out["go"]}, "deliver": [d for d in DELIVER if d in out["deliver"]]}


def _engines(said: Any) -> dict[str, Any]:  # noqa: ANN401
    """Which engines a lead may hand a piece to: Gnomish, Legion, or a command
    of the owner's. Read strictly now, though what runs them comes later."""
    _that(isinstance(said, Mapping) and len(said) <= 20, "engines is a map of at most 20")
    out: dict[str, Any] = {}
    for name, e in said.items():
        _that(isinstance(name, str) and _ENGINE.fullmatch(name), f"engines.{name}: a name is a-z, 0-9, - and _")
        _that(name not in _LANES, f"engines.{name}: {name} is the name of a lane of a swarm already")
        _that(isinstance(e, Mapping), f"engines.{name} is a map")
        keys = ENGINE_KEYS.get(name, {"on", "command"})
        unknown = set(e) - keys
        if unknown:
            raise ValueError(f"this axor-wrap does not know engines.{name}.{', '.join(sorted(map(str, unknown)))}: update it")
        on = e.get("on", False)
        _that(isinstance(on, bool), f"engines.{name}.on is true or false")
        one: dict[str, Any] = {"on": on}
        if name == "legion":
            one.update(harness=e.get("harness", "claude-code"), model=e.get("model", ""),
                       inference=e.get("inference", ""), dataset=e.get("dataset", ""))
            _that(one["harness"] in HARNESSES, f"engines.legion.harness is one of {', '.join(HARNESSES)}")
            _that(all(isinstance(one[k], str) and len(one[k]) <= 300 for k in ("model", "inference", "dataset")),
                  "engines.legion: model, inference and dataset are words")
            _that(not on or _DATASET.fullmatch(one["dataset"]), "engines.legion.dataset is yours: you/name")
        elif name != "gnomish":
            command = e.get("command", "")
            _that(isinstance(command, str) and 0 < len(command.strip()) <= 2000,
                  f"engines.{name}.command is the command that runs it")
            one["command"] = command.strip()
        out[name] = one
    return out


def holds(level: str, least: str) -> bool:
    """Whether work under the guard ``level`` may be taken where ``least`` is asked."""
    return level in LEVELS and LEVELS.index(level) <= LEVELS.index(least)


def go_for(outside: Mapping, way: str, big: bool) -> bool:
    """Whether a person's go is needed before an item from outside is worked
    on this way. ``big``: the planner judged it large (a swarm's work, or three
    checkpoints); a way named by the caller is big as a swarm or an engine is."""
    rule = outside["go"]["engine" if way.startswith("engine") else way]
    return rule == "always" or (rule == "big" and big)


def _that(holds: Any, why: str) -> None:  # noqa: ANN401
    if not holds:
        raise ValueError(why)


def swarms(s: Mapping) -> bool:
    """Whether an issue without a label for its way may become a swarm."""
    return s["mode"] == "swarm" or (s["mode"] == "auto" and "swarm" in s["ways"])


def lanes(s: Mapping, *, agents: int, tokens: int, reviewer: Mapping | None = None, near: Iterable[str] = ()) -> dict[str, Any]:
    """Whom the lead of a swarm on one issue may start, where, and out of how
    many tokens (axor_core.kernel.composition): a lane for each kind of agent
    that writes, one for each engine the settings turn on (it does a piece
    whole, on this computer: outside-tools §11.1), one for those that lead a
    part, and one that only reads. What the lanes leave of the tokens is the
    lead's own."""
    from axor_wrap.tools import engine

    writers, hosts = {x["runtime"]: x for x in (s["agent"], *s["others"])}, ["self", *near]
    tools = {k: e for k, e in (s.get("engines") or {}).items() if e.get("on") is True and k not in writers}
    part = 60 // (len(writers) + len(tools))
    return {"agents": agents, "run_tokens": tokens, "lead": "lead@1", "review": "review", "templates": {
        "lead@1": variant({**s["agent"], "model": s["planner"]["model"] or s["agent"]["model"]}), "review@1": variant(reviewer or s["reviewer"]),
        **{f"{k}@1": variant(x) for k, x in writers.items()}, **{engine.template_of(k): drives(k, e, s["agent"]) for k, e in tools.items()}},
        "lanes": {**{k: {"template": f"{k}@1", "share": 100, "tokens": part, "hosts": hosts} for k in writers},
                  **{k: {"template": engine.template_of(k), "share": 25, "min": 1, "tokens": part, "hosts": ["self"]} for k in tools},
                  "parts": {"template": "lead@1", "share": 25, "min": 1, "tokens": 15, "hosts": hosts, "spawn_into": [*writers, *tools], "max_depth": 1},
                  "review": {"template": "review@1", "share": 25, "min": 1, "tokens": 15}}}


def drives(name: str, conf: Mapping, agent: Mapping) -> dict[str, str]:
    """What an engine's lane is signed to run: the runtime the engine itself
    drives, so that an org's ceiling on runtimes holds it too. Gnomish runs
    Claude Code; Legion its harness, on your own keys; a command, as far as
    axor can say, what the factory's writer runs."""
    if name == "gnomish":
        return {"runtime": "claude-code", "provider": RUNTIMES["claude-code"]}
    if name == "legion":
        runtime = conf.get("harness") if conf.get("harness") in RUNTIMES else agent["runtime"]
        return {"runtime": runtime, "provider": RUNTIMES[runtime], "account_class": "api"}
    return {"runtime": agent["runtime"], "provider": RUNTIMES[agent["runtime"]]}


def variant(agent: Mapping) -> dict[str, str]:
    return {"runtime": agent["runtime"], "provider": RUNTIMES[agent["runtime"]],
            **({"model": agent["model"]} if agent["model"] else {})}


def open_now(hours: Mapping | None, now: float | None = None) -> bool:
    """Whether new work may begin, by this machine's clock. A night (22 to 6)
    belongs to the day it began on."""
    if not hours:
        return True
    t = time.localtime(now)
    if hours["from"] < hours["to"]:
        return t.tm_wday in hours["days"] and hours["from"] <= t.tm_hour < hours["to"]
    if t.tm_hour >= hours["from"]:
        return t.tm_wday in hours["days"]
    return t.tm_hour < hours["to"] and (t.tm_wday - 1) % 7 in hours["days"]


def words(s: Mapping) -> list[str]:
    """What is signed, as a person reads it."""
    who = f"by {', '.join(s['who'])} only" if s["who"] else "by whoever may label an issue there"
    agent = " ".join(x for x in (s["agent"]["runtime"], s["agent"]["model"]) if x)
    if s["agent"]["runtime"].startswith("engine:"):
        agent = f"{s['agent']['runtime'][7:]}, a tool outside axor, does each issue whole; an agent of axor's reviews it"
    other = " ".join(x for x in (s["reviewer"]["runtime"], s["reviewer"]["model"]) if x)
    more = "".join(f"; in a swarm also {' '.join(x for x in (o['runtime'], o['model']) if x)}, piece by piece as its lead says" for o in s["others"])
    ways = f"an agent reads the issue and the code and chooses: {', '.join(s['ways'])}" if s["mode"] == "auto" \
        else f"always {s['mode']}"
    limits = [f"{s['at_once']} issues at once", f"up to {s['agents'] or 'as many as fit this machine,'} agents in a swarm", f"{s['rounds']} rounds each"]
    if s["tokens_issue"]:
        limits.append(f"{s['tokens_issue']:,} tokens an issue")
    if s["tokens_day"]:
        limits.append(f"{s['tokens_day']:,} tokens a day")
    out = [f"the label {s['label']}, put on {who}, is the go; axor:single, axor:tree, axor:swarm name the way",
           f"way: {ways}; writes: {agent}{more}; reviews in a swarm: {other}",
           f"limits: {', '.join(limits)}",
           "checkpoints: " + {"ask": "the code is checked and a copy of the agent is asked, in a swarm the code only", "look":
                              "the code is checked", "off": "none"}[s["checkpoints"]],
           f"pull requests {'as drafts ' if s['draft'] else ''}to {s['base'] or 'the default branch'}; goes on by itself "
           + ("when CI is red" if s["ci"] else "") + (" and " if s["ci"] and s["comments"] else "")
           + ("on reviews and @axor comments" if s["comments"] else "") + ("" if s["ci"] or s["comments"] else "on nothing")]
    if s["approve"] != "never":
        out.append("waits for `@axor go` on the plan of " + ("every issue" if s["approve"] == "always" else "a swarm"))
    out.append("a swarm: one agent leads it from start to end: it says what is done and in which lane, and this computer starts who does it, "
               "within the lanes: who runs, where, how many and with how many tokens")
    out.append("  it may give a piece to a colleague's computer that you added here (axor-wrap neighbour list)")
    if s["hours"]:
        h = s["hours"]
        out.append(f"new work from {h['from']}:00 to {h['to']}:00, on "
                   + ", ".join("Mon Tue Wed Thu Fri Sat Sun".split()[d] for d in sorted(h["days"])))
    if s["notes"]:
        out.append(f"its agents are also told: {s['notes']}")
    o = s["outside"]
    if o["from"]:
        go = [w for w in o["ways"] if o["go"]["engine" if w == "engine" else w] != "never"]
        out.append(f"from your tools on this computer ({', '.join(o['from'])}): work as "
                   + (", ".join(o["ways"]) or "no way at all") + f", {o['at_once']} at once"
                   + (f", {o['tokens_item']:,} tokens an item" if o["tokens_item"] else "")
                   + "; delivered as " + " or ".join(DELIVERED[d] for d in o["deliver"])
                   + f"; under a guard of at least {o['level']}")
        out.append("  its text is outside text until a person gives the go"
                   + ("; a person's go first for " + ", ".join(f"{w} ({o['go'][w]})" for w in go) if go else ""))
    else:
        out.append("from your tools on this computer: nothing is taken")
    on = [n for n, e in s["engines"].items() if e["on"]]
    if on:
        out.append("in a swarm, a lane of its own for each of the engines " + ", ".join(on) + ": its lead may give a piece to one")
    return out
