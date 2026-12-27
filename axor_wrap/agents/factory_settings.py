"""How a repository's factory works: every choice its owner has, with what it
is when they say nothing. The console composes them, this machine reads them
strictly, says them in its own words and signs (keys._post_factory)."""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

WAYS = ("single", "tree", "swarm")
RUNTIMES = {"claude-code": "anthropic", "codex": "openai"}
DEFAULTS: dict[str, Any] = {
    "label": "axor:ready",     # the label that is the go
    "who": [],                 # GitHub logins whose label counts; none: anyone who may label
    "mode": "auto",            # auto: an agent decides; or always one of WAYS
    "ways": ["single", "tree", "swarm"],                     # what auto may choose
    "swarm": "led",            # led: one agent leads it from start to end; cut: the work is cut anew at each checkpoint
    "agents": 0,               # of a swarm on one issue, at once; 0: as many as fit this machine
    "agent": {"runtime": "claude-code", "model": ""},        # writes
    "reviewer": {"runtime": "claude-code", "model": ""},     # reviews in a swarm
    "planner": {"model": ""},  # reads the issue and decides; leads a swarm
    "approve": "never",        # wait for `@axor go` on the plan: never | big | always
    "base": "",                # the branch pull requests go to; "": the default one
    "draft": False,            # open them as drafts
    "ci": True,                # a red CI goes back to the agent
    "comments": True,          # so do reviews and @axor comments on the pull request
    "checkpoints": "ask",      # ask: code and agent (of a led swarm the code only); look: the code only; off
    "at_once": 2,              # issues worked on at once
    "rounds": 4,               # for one issue by itself
    "tokens_issue": 0,         # a ceiling, in tokens without cache reads; 0: none
    "tokens_day": 0,
    "hours": None,             # {"from": 9, "to": 19, "days": [0..6]}: new work only then
    "notes": "",               # what every agent of this repository is told
}
_CHOICES = {"mode": ("auto", *WAYS), "swarm": ("led", "cut"), "approve": ("never", "big", "always"), "checkpoints": ("ask", "look", "off")}
_RANGE = {"agents": (0, 20), "at_once": (1, 5), "rounds": (1, 10), "tokens_issue": (0, 10**9), "tokens_day": (0, 10**10)}
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._/-]{0,48}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]-]{0,80}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")


def _way(said: Any) -> Any:  # noqa: ANN401
    """A swarm with a lead was a way of its own, "lead", in 0.5.104 and 0.5.105."""
    return "swarm" if said == "lead" else said


def today(kept: Mapping[str, Any]) -> dict[str, Any]:
    """What an earlier version was told and wrote down, as this one says it."""
    out = {**DEFAULTS, **kept}
    ways = [_way(w) for w in out["ways"]]
    return {**out, "mode": _way(out["mode"]), "ways": [w for w in WAYS if w in ways]}


def kind(way: str, s: Mapping[str, Any]) -> str:
    """How an issue goes on its way: a led swarm is a ``lead`` (agents/lead_run), one that is cut a ``swarm``."""
    return "lead" if way == "swarm" and s["swarm"] == "led" else way


def way(kind_: str) -> str:
    """The way of an issue, as people name it."""
    return str(_way(kind_))


def read(said: Any) -> dict[str, Any]:  # noqa: ANN401 - a console's JSON
    """The settings whole; ValueError names what does not hold. A field this
    version does not know is refused, not dropped: it was meant to do something."""
    if not isinstance(said, Mapping):
        raise ValueError("the settings are a map")
    unknown = set(said) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"this axor-wrap does not know {', '.join(sorted(map(str, unknown)))}: update it")
    out = {**DEFAULTS, **said, "mode": _way(said.get("mode", DEFAULTS["mode"]))}
    for k, choices in _CHOICES.items():
        _that(out[k] in choices, f"{k} is one of {', '.join(choices)}")
    for k, (low, high) in _RANGE.items():
        _that(isinstance(out[k], int) and not isinstance(out[k], bool) and low <= out[k] <= high,
              f"{k} is {low} to {high}")
    for k in ("draft", "ci", "comments"):
        _that(isinstance(out[k], bool), f"{k} is yes or no")
    _that(isinstance(out["label"], str) and _LABEL.fullmatch(out["label"]), "label is a GitHub label")
    _that(out["label"].lower() not in {f"axor:{w}" for w in (*WAYS, "lead")}, "label is not one that names a way to work")
    _that(isinstance(out["who"], list) and len(out["who"]) <= 50 and all(
        isinstance(x, str) and _LOGIN.fullmatch(x) for x in out["who"]), "who is GitHub logins")
    ways = [_way(w) for w in out["ways"]] if isinstance(out["ways"], list) else []
    _that(ways and all(w in WAYS for w in ways), f"ways are some of {', '.join(WAYS)}")
    out["ways"] = [w for w in WAYS if w in ways]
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


def words(s: Mapping) -> list[str]:
    """What is signed, as a person reads it."""
    who = f"by {', '.join(s['who'])} only" if s["who"] else "by whoever may label an issue there"
    agent = " ".join(x for x in (s["agent"]["runtime"], s["agent"]["model"]) if x)
    other = " ".join(x for x in (s["reviewer"]["runtime"], s["reviewer"]["model"]) if x)
    ways = f"an agent reads the issue and the code and chooses: {', '.join(s['ways'])}" if s["mode"] == "auto" \
        else f"always {s['mode']}"
    led = s["swarm"] == "led"
    limits = [f"{s['at_once']} issues at once", f"up to {s['agents'] or 'as many as fit this machine,'} agents in a swarm", f"{s['rounds']} rounds each"]
    if s["tokens_issue"]:
        limits.append(f"{s['tokens_issue']:,} tokens an issue")
    if s["tokens_day"]:
        limits.append(f"{s['tokens_day']:,} tokens a day")
    out = [f"the label {s['label']}, put on {who}, is the go; axor:single, axor:tree, axor:swarm name the way",
           f"way: {ways}; writes: {agent}; reviews in a swarm: {other}",
           f"limits: {', '.join(limits)}",
           "checkpoints: " + {"ask": "the code is checked and a copy of the agent is asked" + ", in a swarm the code only" * led, "look":
                              "the code is checked", "off": "none"}[s["checkpoints"]],
           f"pull requests {'as drafts ' if s['draft'] else ''}to {s['base'] or 'the default branch'}; goes on by itself "
           + ("when CI is red" if s["ci"] else "") + (" and " if s["ci"] and s["comments"] else "")
           + ("on reviews and @axor comments" if s["comments"] else "") + ("" if s["ci"] or s["comments"] else "on nothing")]
    if s["approve"] != "never":
        out.append("waits for `@axor go` on the plan of " + ("every issue" if s["approve"] == "always" else "a swarm"))
    if led:
        out.append("a swarm: one agent leads it from start to end: it starts others, tells and stops them, each within a share of its own that this computer signs")
        out.append("  it may give a piece to a colleague's computer that you added here (axor-wrap neighbour list)")
    else:
        out.append("a swarm: nobody leads it: an agent cuts the work into pieces anew at each checkpoint, all of them for this computer")
    if s["hours"]:
        h = s["hours"]
        out.append(f"new work from {h['from']}:00 to {h['to']}:00, on "
                   + ", ".join("Mon Tue Wed Thu Fri Sat Sun".split()[d] for d in sorted(h["days"])))
    if s["notes"]:
        out.append(f"its agents are also told: {s['notes']}")
    return out
