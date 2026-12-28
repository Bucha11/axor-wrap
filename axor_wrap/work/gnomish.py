"""``axor-wrap work gnomish``: a Gnomish ``program`` executor that hands a
stage's work to the factory of the repository on this computer
(outside-tools §6.3; Gnomish's ADR 0020 and its ``executor-contract``
schemas, protocol version 1)::

    # .gnomish/config.yaml
    executors:
      axor:
        type: program
        program: ["axor-wrap", "work", "gnomish"]
        settings: {way: tree}            # auto, single, tree or swarm
    # .gnomish/stages/implement/stage.yaml
    executor: {type: program, name: axor}

Gnomish appends the operation: ``describe``, ``start`` or ``poll``. The
request is on standard input (none for ``describe``); the answer goes to the
file ``GNOMISH_RESULT_FILE`` names, and standard output is a log. A poll gets
its key in ``GNOMISH_PENDING_KEY``. A transform here answers only a status,
so ``GNOMISH_ANSWER_FILE`` is left alone.

``start`` submits the stage's instructions and inputs with ``from: gnomish``
and ``deliver: into`` and answers ``pending``, the item's id as the key.
``poll`` says where the item is: ``done`` is ``completed`` (its work is in
the stage's working copy then, work.into); ``stuck`` is ``failed`` with
class ``quality``, or ``limit`` when it stopped at its ceiling of tokens; a
daemon that is not there, or a repository that takes nothing from Gnomish,
is ``infrastructure``. What the item asks goes to the person through axor
(the console, the phone, the Inbox), and the stage stays ``pending`` meanwhile.

The first final answer of an item is kept (``~/.axor/work/gnomish/<id>.json``)
and given again to every later poll of its key, as the contract asks. A stuck
item is cancelled once Gnomish has heard it failed: the stage tries again
with a new one, and the old one holds no place.

Run in Gnomish's container, it finds no daemon there: the stage needs the host
binding. Usage is the factory's count of tokens (``tokens``); Gnomish's own
per-model figures are not known here, so it is ``ABSENT`` to Gnomish.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from axor_wrap.windows import write_private
from axor_wrap.work import client, items

PROTOCOL = 1
WAYS = ("auto", "single", "tree", "swarm")
POLL_AFTER_MS = 30_000
OFF_GRACE_S = 600                  # a daemon away while an item is worked on: a restart, not an end
MAX_REQUEST = 4 << 20
MAX_TEXT = 14_000                  # as the work API takes
RESULT, ANSWER, KEY = "GNOMISH_RESULT_FILE", "GNOMISH_ANSWER_FILE", "GNOMISH_PENDING_KEY"
SETTINGS_SCHEMA = {
    "type": "object",
    "properties": {"way": {"enum": list(WAYS)}, "deliver": {"enum": ["into"]}},
    "additionalProperties": False,
}
BINDING = ("axor needs the host binding for this stage: in Gnomish's container there is no axor daemon to hand "
           "the work to. Set factory.bindings.default: host in ~/.gnomish/projects/<name>/project.yaml "
           "(every stage of one pipeline is bound alike)")
LEAVE = ("This is a stage of a Gnomish pipeline, and its working copy is this checkout. Leave .gnomish-task/ as it "
         "is: it is Gnomish's record of the task, and a change there fails the stage.")
# failed/infrastructure reasons, as Gnomish names them (executor-result.schema.json)
REFUSED, NO_RESULT = "refused", "no-result"


def describe() -> dict:
    from axor_wrap import __version__

    return {"protocolVersion": PROTOCOL, "version": __version__, "roles": ["transform"], "capabilities": ["poll"],
            "settingsSchema": SETTINGS_SCHEMA, "credentials": [], "egress": [], "policyDisablingFlags": [],
            # every tool call of the factory's agents passes axor's rules, and its gate holds the paths
            "enforcementLevel": "TOOL_GATE", "reportsUsage": False}


def _usage(tokens: Any = None) -> dict:  # noqa: ANN401
    return {"provenance": "ABSENT", **({"tokens": tokens} if isinstance(tokens, int) and tokens > 0 else {})}


def _failed(kind: str, reason: str, *, why: str = "", details: str = "", tokens: Any = None) -> dict:  # noqa: ANN401
    return {"status": "failed", "failureClass": kind, "reason": reason[:4000],
            **({"infrastructureReason": why} if why else {}), **({"details": details[:8000]} if details else {}),
            "usage": _usage(tokens)}


def _pending(item_id: str, reason: str) -> dict:
    return {"status": "pending", "pendingKey": item_id, "reason": reason[:4000], "pollAfterMillis": POLL_AFTER_MS,
            "usage": _usage()}


def _in_box() -> bool:
    """Whether this runs in a container: Docker's and Podman's marks."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def _no_daemon() -> bool:
    return sys.platform != "win32" and not os.path.exists(client.socket_path())


def _refusal(err: dict) -> dict:
    """A refusal of the work API as Gnomish reads it."""
    code, message = str(err.get("code") or ""), str(err.get("message") or "")
    if code == "off":
        if _no_daemon() and _in_box():
            return _failed("infrastructure", BINDING, why=REFUSED)
        return _failed("infrastructure", message)
    if code == "over_limit":
        return _failed("limit", message)
    if code in ("no_repo", "not_allowed", "bad_request"):
        return _failed("infrastructure", message, why=REFUSED)
    if code in ("not_found", "gone"):
        return _failed("infrastructure", message, why=NO_RESULT)
    return _failed("infrastructure", message or "the work API did not answer")


# ── start ─────────────────────────────────────────────────────────────────

def _text(request: dict) -> str:
    said = str(request["roleInputs"].get("instructions") or "").strip()
    found = []
    for f in request.get("feedback") or []:
        if isinstance(f, dict) and f.get("message"):
            line = f"- {' '.join(str(f['message']).split())[:500]}" + (f" ({str(f['location'])[:200]})"
                                                                       if f.get("location") else "")
            found.append(line + (f"\n  {' '.join(str(f['details']).split())[:800]}" if f.get("details") else ""))
    tail = ("\n\nWhat Gnomish's checks found in the earlier attempts of this stage:\n" + "\n".join(found)
            if found else "") + "\n\n" + LEAVE
    room = MAX_TEXT - len(tail)
    if room < 1000:                                   # the findings make way for the instructions
        tail = "\n\n" + LEAVE
        room = MAX_TEXT - len(tail)
    if len(said) > room:
        said = said[:room - 40].rstrip() + "\n\n[the rest of the instructions was cut]"
    return said + tail


def _title(request: dict) -> str:
    first = next((x.strip(" #*-") for x in str(request["roleInputs"].get("instructions") or "").splitlines()
                  if x.strip(" #*-")), "")
    return ("Gnomish stage: " + first)[:150] if first else "Gnomish stage"


def start(request: Any) -> dict:  # noqa: ANN401 - Gnomish's JSON
    if not isinstance(request, dict) or not isinstance(request.get("workspace"), dict) \
            or not isinstance(request.get("roleInputs"), dict):
        return _failed("infrastructure", "the request is not one of Gnomish's executor contract", why=REFUSED)
    if request.get("role") != "transform":
        return _failed("infrastructure", f"axor takes only transform, not {str(request.get('role'))[:40]}",
                       why=REFUSED)
    settings = request.get("settings") if isinstance(request.get("settings"), dict) else {}
    way = str(settings.get("way") or "auto")
    if way not in WAYS or str(settings.get("deliver") or "into") != "into" or set(settings) - {"way", "deliver"}:
        return _failed("infrastructure", "settings are way (auto, single, tree or swarm) and deliver (into)",
                       why=REFUSED)
    policy = request.get("policy") if isinstance(request.get("policy"), dict) else {}
    kind = policy.get("kind")
    if kind == "readOnly":
        return _failed("infrastructure", "axor's factory changes the working copy: a readOnly stage is not for it",
                       why=REFUSED)
    if kind not in ("workspaceWrite", "writeExactly") or (kind == "writeExactly" and not policy.get("path")):
        return _failed("infrastructure", f"the policy {str(kind)[:40]} is not known here", why=REFUSED)
    paths = [str(policy["path"]).lstrip("/")] if kind == "writeExactly" else []
    workspace = str(request["workspace"].get("path") or "")
    if not str(request["roleInputs"].get("instructions") or "").strip():
        return _failed("infrastructure", "a transform request carries its instructions", why=REFUSED)
    got = client.call("submit", "gnomish", checkout=os.path.realpath(workspace) if workspace else "",
                      text=_text(request), way=way, deliver="into", paths=paths, title=_title(request),
                      **{"from": "gnomish"})
    if not got.get("ok"):
        return _refusal(got.get("error") or {})
    return _pending(got["id"], f"axor's factory took the work as {got['id']} ({got.get('state')}); "
                               f"follow it with `axor-wrap work status {got['id']}`")


# ── poll ──────────────────────────────────────────────────────────────────

def _kept_path(item_id: str) -> Path:
    return items.folder() / "gnomish" / f"{item_id}.json"


def _kept(item_id: str) -> dict:
    try:
        got = json.loads(_kept_path(item_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _keep(item_id: str, **what: Any) -> None:  # noqa: ANN401
    write_private(_kept_path(item_id), {**_kept(item_id), **what})


def _asking(item: dict) -> str:
    asks = item.get("asks") or []
    if not asks:
        return ""
    ask, item_id = asks[0], item["id"]
    said = " ".join(str(ask.get("text") or "").split())[:600]
    if ask.get("kind") == "go":
        return (f"it waits for a person's go in axor: the console (Factory → {item_id}), the paired phone, or "
                f"`axor-wrap work go {item_id}` typed in a terminal. {said}")
    if ask.get("kind") == "allow":
        return f"it waits for a person to allow it in axor (Factory → {item_id}): {said}"
    return (f"its agents ask: {said} The person answers in axor (Factory → {item_id}, the phone), or "
            f"`axor-wrap work answer {item_id} {ask.get('id')} --text '...'`")


def _final(item: dict) -> dict | None:
    """The item's end as Gnomish reads it; None: it is not over."""
    state, why, tokens = item.get("state"), str(item.get("why") or ""), item.get("tokens")
    if state == "done":
        got = client.call("result", "gnomish", id=item["id"])
        summary = str(got.get("summary") or "") if got.get("ok") else ""
        where = (f"axor's work is in the working copy as {item.get('into_head') or '?'}, checked at "
                 f"{item.get('head') or '?'} ({item.get('branch') or ''})")
        return {"status": "completed", "reason": (where + ("\n\nWhat its agents wrote:\n" + summary
                                                           if summary else ""))[:8000],
                "usage": _usage(tokens)}
    if state == "stuck":
        return _failed("limit" if item.get("over") else "quality", why or "it got stuck in axor's factory",
                       details=_log(item), tokens=tokens)
    if state == "cancelled":
        return _failed("infrastructure", f"it was cancelled in axor: {why.removeprefix('cancelled: ')}",
                       why=REFUSED, tokens=tokens)
    return None


def _log(item: dict) -> str:
    return "\n".join(f"{x.get('at', '')} {x.get('what', '')}: {' '.join(str(x.get('why') or '').split())[:300]}"
                     for x in (item.get("log") or [])[-10:])


def poll(key: str) -> dict:
    if not items.valid(key):
        return _failed("infrastructure", "the pending key is not one axor gave", why=NO_RESULT)
    if (kept := _kept(key).get("final")) is not None:
        return kept                                   # its end, as it was first said
    got = client.call("status", "gnomish", id=key)
    if not got.get("ok"):
        err = got.get("error") or {}
        if err.get("code") == "off" and not (_no_daemon() and _in_box()):
            since = _kept(key).get("off_since") or time.time()
            if time.time() - since < OFF_GRACE_S:     # a restart of the daemon: its items go on after it
                _keep(key, off_since=since)
                return _pending(key, f"the axor daemon does not answer now; {key} is asked again at the next poll")
        final = _refusal(err)
        _keep(key, final=final)
        return final
    if _kept(key).get("off_since"):
        _keep(key, off_since=None)
    final = _final(got)
    if final is None:
        state = got.get("state")
        return _pending(key, f"{key} is {state} in axor's factory" + (f": {asking}" if (asking := _asking(got)) else ""))
    _keep(key, final=final)
    if got.get("state") == "stuck":                   # Gnomish tries again with a new one: this holds no place
        client.call("cancel", "gnomish", id=key, why="the Gnomish stage took it as failed")
    return final


# ── the program ───────────────────────────────────────────────────────────

def _answer(result: dict) -> int:
    where = os.environ.get(RESULT)
    text = json.dumps(result, ensure_ascii=False)
    if not where:                                     # run by hand: the answer is shown
        print(text)
        return 0
    Path(where).write_text(text + "\n", encoding="utf-8")
    print(f"axor: {result.get('status', 'described')}" + (f" {result.get('pendingKey')}" if result.get("pendingKey")
                                                          else ""))
    return 0


def main(operation: str) -> int:
    if operation == "describe":
        return _answer(describe())
    if operation == "poll":
        return _answer(poll(os.environ.get(KEY, "")))
    raw = sys.stdin.read(MAX_REQUEST + 1)
    try:
        request = json.loads(raw) if len(raw) <= MAX_REQUEST else None
    except ValueError:
        request = None
    return _answer(start(request))
