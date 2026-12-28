"""The console adds and removes the person's tools with a click: the machine
jobs ``tool_connect`` and ``tool_disconnect`` (outside-tools §10, §12.1).

They run the same steps as ``axor-wrap tools connect|disconnect <tool>
--yes`` (axor_wrap.tools.steps): the console's confirm was the ask. A job is
the plane's, owner-checked there; it is still read here as data only: a spec
outside the contract below is refused before anything runs, and nothing in
it is ever run as a command.

``tool_connect``: ``{tool: orca|bb|t3code|paseo|vibekanban|symphony|gastown|claudesquad|gnomish|legion, runtimes?:
[claude-code|codex] (orca, bb, t3code, paseo, vibekanban, gastown, claudesquad; symphony: codex), image?: str (gnomish), write?: bool (gnomish), approve?:
str (orca), read_words?: true (legion)}``. ``tool_disconnect``: ``{tool}``.

Done: ``{level, steps: [{what, done}], ask?, why?}``. Orca's approval of its
plugin is the person's alone: the job ends done with ``ask: {kind:
"orca_approve", fingerprint, plugin}``, and a later job with ``approve:
<fingerprint>`` installs with it only when Orca still shows that fingerprint.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from axor_wrap.tools import detect, guard, report
from axor_wrap.tools.steps import StepFailed, Steps, short

KINDS = ("tool_connect", "tool_disconnect")
# what each tool's connect may be given, beside ``tool``
_ONLY = {"symphony": ("codex",)}       # the agents a tool starts, where it is not every one
_KEYS = {"orca": {"runtimes", "approve"}, "bb": {"runtimes"}, "t3code": {"runtimes"}, "paseo": {"runtimes"},
         "vibekanban": {"runtimes"}, "symphony": {"runtimes"}, "gastown": {"runtimes"}, "claudesquad": {"runtimes"},
         "gnomish": {"image", "write"}, "legion": {"read_words"}}
# a container image's name as docker takes it: registry/path:tag, no option, no space
_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._-]*(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?$")
_FINGERPRINT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_+/=.-]{0,199}$")
OnStep = Callable[[dict[str, Any]], None]
ADAPTED = ("orca", "bb", "t3code", "paseo", "vibekanban", "symphony", "gastown", "claudesquad")         # the tools with an adapter (axor_wrap.tools.adapter)


class Refused(Exception):  # noqa: N818 - said to the owner as it is
    """The job cannot run, or its run stopped: why, in words."""


def _tool(spec: Any) -> str:  # noqa: ANN401 - the plane's JSON
    if not isinstance(spec, dict):
        raise Refused("the job names no tool")
    tool = spec.get("tool")
    if tool not in detect.TOOLS:
        raise Refused(f"a tool here is one of {', '.join(detect.TOOLS)}, not {str(tool)[:40]!r}")
    return tool


def connect_spec(spec: Any) -> dict[str, Any]:  # noqa: ANN401
    """The spec of a ``tool_connect`` job as the contract has it; Refused
    otherwise."""
    tool = _tool(spec)
    extra = set(spec) - {"tool"} - _KEYS[tool]
    if extra:
        raise Refused(f"connect {tool} takes no {', '.join(sorted(extra))[:100]}")
    out: dict[str, Any] = {"tool": tool}
    if "runtimes" in spec:
        runtimes = spec["runtimes"]
        if not isinstance(runtimes, list) or not runtimes or not all(r in guard.RUNTIMES for r in runtimes):
            raise Refused(f"runtimes is a list of {' and '.join(guard.RUNTIMES)}")
        only = _ONLY.get(tool)
        if only and any(r not in only for r in runtimes):
            raise Refused(f"{tool} starts {' and '.join(only)} only")
        out["runtimes"] = list(dict.fromkeys(runtimes))
    if "approve" in spec:
        approve = spec["approve"]
        if not isinstance(approve, str) or not _FINGERPRINT.match(approve):
            raise Refused("approve is the fingerprint Orca showed for the plugin")
        out["approve"] = approve
    if "image" in spec:
        image = spec["image"]
        if not isinstance(image, str) or len(image) > 255 or not _IMAGE.match(image):
            raise Refused("image is a container image's name, such as axor-gnomish:1.0")
        out["image"] = image
    if "write" in spec:
        if not isinstance(spec["write"], bool):
            raise Refused("write is true or false")
        out["write"] = spec["write"]
    if tool == "legion":
        if spec.get("read_words") is not True:
            raise Refused("Legion is connected only once you read what it does with your keys and your "
                          "repository (read_words) — connect it from the settings page")
        out["read_words"] = True
    return out


def disconnect_spec(spec: Any) -> dict[str, Any]:  # noqa: ANN401
    tool = _tool(spec)
    extra = set(spec) - {"tool"}
    if extra:
        raise Refused(f"disconnect takes only the tool, not {', '.join(sorted(extra))[:100]}")
    return {"tool": tool}


def _runner(on_step: OnStep | None, say: Callable[[str], None], approve: str = "") -> Steps:
    return Steps(lambda _question: True, say, on_step=on_step, approve=approve, stop_at_ask=True)


def _done(tool: str, run: Steps) -> dict[str, Any]:
    """The job's result: the level the heartbeat will say, the steps, what
    is asked of the person, and why the level is not more."""
    report.forget()
    found = detect.find(tool)
    entry = report.entry(found) if found is not None else {"level": "none", "note": f"{detect.WORDS[tool]} is not here"}
    out: dict[str, Any] = {"level": entry["level"], "steps": run.result()}
    if run.asked is not None:
        out["ask"] = dict(run.asked)
        out["why"] = short(f"{detect.WORDS[tool]} waits for your approval of the plugin {run.asked.get('plugin', '')}"
                           f" (fingerprint {run.asked.get('fingerprint', '')})")
    elif entry.get("note") and entry["level"] != report.ENGINES.get(tool, "per_call"):
        out["why"] = short(entry["note"])
    return out


def _clone(folders: Iterable[Path]) -> Path:
    from axor_wrap.tools import gnomish

    seen = []
    for folder in folders:
        if folder in seen:
            continue
        seen.append(folder)
        if gnomish.project_of(folder) is not None:
            return folder
    raise Refused("no repository this computer serves is a clone Gnomish knows: register one in a Gnomish "
                  "project first")


def run_connect(job: dict[str, Any], *, folders: Iterable[Path] = (), on_step: OnStep | None = None,
                say: Callable[[str], None] = print) -> dict[str, Any]:
    """``tool_connect``: the tool's steps as ``tools connect <tool> --yes``.
    ``folders``: where Gnomish's clone may be (the repositories served)."""
    spec = connect_spec(job.get("spec"))
    tool = spec["tool"]
    run = _runner(on_step, say, spec.get("approve", ""))
    try:
        if tool in ADAPTED:
            _connect_adapter(tool, spec, run, folders)
        elif tool == "gnomish":
            from axor_wrap.tools import gnomish

            if not gnomish.binary():
                raise Refused("gnomish is not on PATH")
            gnomish.connect_run(_clone(folders), run, image=spec.get("image"), write=spec.get("write") is True)
        else:
            from axor_wrap.tools import legion

            legion.connect_run(run, read_words=True)
    except StepFailed as exc:
        raise Refused(str(exc)) from exc
    return _done(tool, run)


def _connect_adapter(tool: str, spec: dict[str, Any], run: Steps, folders: Iterable[Path] = ()) -> None:
    from axor_wrap.tools import adapter

    one = adapter.adapter(tool)
    if one is None:
        raise Refused(f"this axor-wrap cannot connect {detect.WORDS[tool]} yet — update axor-wrap")
    if hasattr(one, "look_in"):             # Symphony: the served repositories' WORKFLOW.md
        one.look_in(folders)
    here = guard.runtimes_here()
    runtimes = spec.get("runtimes") or here
    if not runtimes:
        raise Refused("neither claude nor codex is on this computer: there is nothing to guard")
    away = [r for r in runtimes if r not in here]
    if away:
        raise Refused(f"{', '.join(guard.WORDS[r] for r in away)} is not on this computer")
    one.connect(run=run, runtimes=runtimes)
    if run.why:
        raise Refused(run.why)


def run_disconnect(job: dict[str, Any], *, on_step: OnStep | None = None,
                   say: Callable[[str], None] = print) -> dict[str, Any]:
    """``tool_disconnect``: what ``tools disconnect <tool> --yes`` does;
    Gnomish's project file put back as it was."""
    tool = disconnect_spec(job.get("spec"))["tool"]
    run = _runner(on_step, say)
    try:
        if tool in ADAPTED:
            from axor_wrap.tools import adapter

            one = adapter.adapter(tool)
            if one is None:
                raise Refused(f"this axor-wrap cannot disconnect {detect.WORDS[tool]} — update axor-wrap")
            one.disconnect(run=run)
            if run.why:
                raise Refused(run.why)
        elif tool == "gnomish":
            from axor_wrap.tools import gnomish

            gnomish.disconnect_run(run)
        else:
            from axor_wrap.tools import legion

            legion.disconnect_run(run)
    except StepFailed as exc:
        raise Refused(str(exc)) from exc
    return _done(tool, run)
