"""How a repository's factory works: every choice its owner has, with what it
is when they say nothing. The console composes them, this machine reads them
strictly, says them in its own words and signs (keys._post_factory)."""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

WAYS = ("single", "tree", "swarm", "lead")
RUNTIMES = {"claude-code": "anthropic", "codex": "openai"}
DEFAULTS: dict[str, Any] = {
    "label": "axor:ready",     # the label that is the go
    "who": [],                 # GitHub logins whose label counts; none: anyone who may label
    "mode": "auto",            # auto: an agent decides; or always one of WAYS
    "ways": ["single", "tree", "swarm"],                     # what auto may choose; "lead" only where its owner says so
    "agents": 0,               # of a swarm or a lead on one issue, at once; 0: as many as fit this machine
    "neighbours": {},          # swarms on other computers a lead may give a piece to (agents/lead_run), by a short name
    "agent": {"runtime": "claude-code", "model": ""},        # writes
    "reviewer": {"runtime": "claude-code", "model": ""},     # reviews in a swarm
    "planner": {"model": ""},  # reads the issue and decides
    "approve": "never",        # wait for `@axor go` on the plan: never | big | always
    "base": "",                # the branch pull requests go to; "": the default one
    "draft": False,            # open them as drafts
    "ci": True,                # a red CI goes back to the agent
    "comments": True,          # so do reviews and @axor comments on the pull request
    "checkpoints": "ask",      # ask: code and agent; look: the code only; off
    "at_once": 2,              # issues worked on at once
    "rounds": 4,               # for one issue by itself
    "tokens_issue": 0,         # a ceiling, in tokens without cache reads; 0: none
    "tokens_day": 0,
    "hours": None,             # {"from": 9, "to": 19, "days": [0..6]}: new work only then
    "notes": "",               # what every agent of this repository is told
}
_CHOICES = {"mode": ("auto", *WAYS), "approve": ("never", "big", "always"), "checkpoints": ("ask", "look", "off")}
_RANGE = {"agents": (0, 20), "at_once": (1, 5), "rounds": (1, 10), "tokens_issue": (0, 10**9), "tokens_day": (0, 10**10)}
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._/-]{0,48}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]-]{0,80}")
_NEIGHBOUR = {"swarm": r"[a-z0-9][a-z0-9-]{0,62}", "peer": r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", "url": r"https?://[A-Za-z0-9._:/\[\]-]{1,200}",
              "from": r"[a-z0-9][a-z0-9_-]{0,62}", "lane": r"[a-z0-9][a-z0-9_-]{0,62}",
              # a git remote's name or address, never one that runs a command
              "remote": r"(?!.*::)[A-Za-z0-9/][A-Za-z0-9._:/@~+-]{0,200}"}
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")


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
    _that(isinstance(out["ways"], list) and out["ways"] and set(out["ways"]) <= set(WAYS),
          f"ways are some of {', '.join(WAYS)}")
    out["ways"] = [w for w in WAYS if w in out["ways"]]
    for k in ("agent", "reviewer", "planner"):
        got = out[k]
        _that(isinstance(got, Mapping) and set(got) <= {"runtime", "model"}
              and _MODEL.fullmatch(str(got.get("model") or "")), f"{k} is a runtime and a model")
        if k == "planner":
            out[k] = {"model": str(got.get("model") or "")}
            continue
        _that(got.get("runtime") in RUNTIMES, f"{k} runs {' or '.join(RUNTIMES)}")
        out[k] = {"runtime": got["runtime"], "model": str(got.get("model") or "")}
    _that(isinstance(out["base"], str) and (not out["base"] or (
        _BRANCH.fullmatch(out["base"]) and ".." not in out["base"])), "base is a branch")
    near = out["neighbours"]
    _that(isinstance(near, Mapping) and len(near) <= 10 and all(
        isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,29}", k) and isinstance(v, Mapping) and set(v) == set(_NEIGHBOUR)
        and all(isinstance(v[f], str) and re.fullmatch(shape, v[f]) for f, shape in _NEIGHBOUR.items()) for k, v in near.items()),
        f"a neighbour is a short name with {', '.join(_NEIGHBOUR)}")
    _that(isinstance(out["notes"], str) and len(out["notes"]) <= 2000, "notes are at most 2000 characters")
    h = out["hours"]
    _that(h is None or (isinstance(h, Mapping) and set(h) == {"from", "to", "days"}
                        and all(isinstance(h[k], int) and 0 <= h[k] <= 24 for k in ("from", "to")) and h["from"] != h["to"]
                        and isinstance(h["days"], list) and h["days"] and set(h["days"]) <= set(range(7))),
          "hours are from and to, 0 to 24, on some days")
    return out


def _that(holds: Any, why: str) -> None:  # noqa: ANN401
    if not holds:
        raise ValueError(why)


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


def leads(s: Mapping) -> bool:
    """Whether a lead with agents of its own may be the way (agents/lead_run)."""
    return s["mode"] == "lead" or "lead" in s["ways"]


def words(s: Mapping) -> list[str]:
    """What is signed, as a person reads it."""
    who = f"by {', '.join(s['who'])} only" if s["who"] else "by whoever may label an issue there"
    agent = " ".join(x for x in (s["agent"]["runtime"], s["agent"]["model"]) if x)
    other = " ".join(x for x in (s["reviewer"]["runtime"], s["reviewer"]["model"]) if x)
    ways = f"an agent reads the issue and the code and chooses: {', '.join(s['ways'])}" if s["mode"] == "auto" \
        else f"always {s['mode']}"
    limits = [f"{s['at_once']} issues at once", f"up to {s['agents'] or 'as many as fit this machine,'} agents in a swarm{' or under a lead' if leads(s) else ''}", f"{s['rounds']} rounds each"]
    if s["tokens_issue"]:
        limits.append(f"{s['tokens_issue']:,} tokens an issue")
    if s["tokens_day"]:
        limits.append(f"{s['tokens_day']:,} tokens a day")
    out = [f"the label {s['label']}, put on {who}, is the go; axor:single, axor:tree, axor:swarm{', axor:lead' if leads(s) else ''} name the way",
           f"way: {ways}; writes: {agent}; reviews in a swarm{' or under a lead' if leads(s) else ''}: {other}",
           f"limits: {', '.join(limits)}",
           "checkpoints: " + {"ask": "the code is checked and a copy of the agent is asked", "look":
                              "the code is checked", "off": "none"}[s["checkpoints"]],
           f"pull requests {'as drafts ' if s['draft'] else ''}to {s['base'] or 'the default branch'}; goes on by itself "
           + ("when CI is red" if s["ci"] else "") + (" and " if s["ci"] and s["comments"] else "")
           + ("on reviews and @axor comments" if s["comments"] else "") + ("" if s["ci"] or s["comments"] else "on nothing")]
    if s["approve"] != "never":
        out.append("waits for `@axor go` on the plan of " + ("every issue" if s["approve"] == "always" else "a swarm" + " or a lead" * leads(s)))
    if leads(s):
        out.append("a lead: an agent that starts others, tells and stops them, each within a share of its own that this computer signs")
        out += [f"  it may give a piece to {k}: {v['peer']} at {v['url']}, asked by swarm {v['swarm']} ({v['from']} to its lane {v['lane']}); its "
                f"work is fetched from {v['remote']}" for k, v in s["neighbours"].items()]
    if s["hours"]:
        h = s["hours"]
        out.append(f"new work from {h['from']}:00 to {h['to']}:00, on "
                   + ", ".join("Mon Tue Wed Thu Fri Sat Sun".split()[d] for d in sorted(h["days"])))
    if s["notes"]:
        out.append(f"its agents are also told: {s['notes']}")
    return out
