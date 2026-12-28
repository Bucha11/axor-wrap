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
}
_CHOICES = {"mode": ("auto", *WAYS), "approve": ("never", "big", "always"), "checkpoints": ("ask", "look", "off")}
_RANGE = {"agents": (0, 64), "at_once": (1, 5), "rounds": (1, 10), "tokens_issue": (0, 10**9), "tokens_day": (0, 10**10)}
LEAST = 100_000                # tokens a swarm is signed: its lanes have theirs out of them
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 :._/-]{0,48}")
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]-]{0,80}")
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
        _that(got.get("runtime") in RUNTIMES, f"{k} runs {' or '.join(RUNTIMES)}")
        (others if k in others else out)[k] = {"runtime": got["runtime"], "model": str(got.get("model") or "")}
    out["others"] = list(others.values())
    _that(len({x["runtime"] for x in (out["agent"], *out["others"])}) > len(others), "each of its agents has a runtime of its own")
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


def swarms(s: Mapping) -> bool:
    """Whether an issue without a label for its way may become a swarm."""
    return s["mode"] == "swarm" or (s["mode"] == "auto" and "swarm" in s["ways"])


def lanes(s: Mapping, *, agents: int, tokens: int, reviewer: Mapping | None = None, near: Iterable[str] = ()) -> dict[str, Any]:
    """Whom the lead of a swarm on one issue may start, where, and out of how
    many tokens (axor_core.kernel.composition): a lane for each kind of agent
    that writes, one for those that lead a part, and one that only reads. What
    the lanes leave of the tokens is the lead's own."""
    writers, hosts = {x["runtime"]: x for x in (s["agent"], *s["others"])}, ["self", *near]
    return {"agents": agents, "run_tokens": tokens, "lead": "lead@1", "review": "review", "templates": {
        "lead@1": variant({**s["agent"], "model": s["planner"]["model"] or s["agent"]["model"]}), "review@1": variant(reviewer or s["reviewer"]),
        **{f"{k}@1": variant(x) for k, x in writers.items()}},
        "lanes": {**{k: {"template": f"{k}@1", "share": 100, "tokens": 60 // len(writers), "hosts": hosts} for k in writers},
                  "parts": {"template": "lead@1", "share": 25, "min": 1, "tokens": 15, "hosts": hosts, "spawn_into": list(writers), "max_depth": 1},
                  "review": {"template": "review@1", "share": 25, "min": 1, "tokens": 15}}}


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
    return out
