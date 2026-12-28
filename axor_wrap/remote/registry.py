"""Where each hook leaves word of its session, for ``axor-wrap host`` to read.

One small JSON file per agent session under ``~/.axor/host/sessions`` (or
``$AXOR_HOST_DIR/sessions``), rewritten atomically on every hook event. A file,
not a socket: the hook must not wait on — or depend on — a daemon that may not
be running, and the host picks up sessions that started before it did.

What a record holds is what the host needs and nothing else: the session's
status, its transcript path, the terminal anchors (which pane it runs in) and
the profile inputs (what tells one account from another). Secrets never: a key
is reduced to a short fingerprint here, in the hook's own process, so the raw
value is not written anywhere.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from axor_wrap.agents.events import HookEvent
from axor_wrap.remote import profiles
from axor_wrap.remote.terminal import AGENT_ANCHOR
from axor_wrap.windows import IS_WINDOWS, agent_process, in_wsl, process_running

ENV_DIR = "AXOR_HOST_DIR"
ENV_OFF = "AXOR_REMOTE"          # AXOR_REMOTE=0: record nothing
# set by `axor-wrap worker` for every agent a job starts (an eval's trial, a
# health check's run, a tree's node, a skill's dry run): the job's own work,
# shown on its page — never one of the sessions, so none is recorded
ENV_JOB = "AXOR_JOB"
# ...and a swarm's host for its agents (swarm_run): a swarm has a list of its own
ENV_SLOT = "AXOR_SLOT"

# terminal anchors a hook reports: which pane / window this agent runs in
TERMINAL_ENV = ("WEZTERM_PANE", "WEZTERM_UNIX_SOCKET", "TMUX", "TMUX_PANE",
                "KITTY_WINDOW_ID", "KITTY_LISTEN_ON", "ITERM_SESSION_ID",
                "ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "TERM_PROGRAM",
                "ALACRITTY_WINDOW_ID", "WT_SESSION", "TERMINAL_EMULATOR",
                "AXOR_SESSION")

# event kind -> what the phone shows: `done` is a turn that ended (or a
# session that started) with nothing asked; `asks` / `permission` are the
# agent asking its person something, explicitly — a dialog on screen
_STATUS = {
    "session_start": "done",
    "prompt": "working",
    "pre_tool": "working",
    "post_tool": "working",
    "subagent_start": "working",
    "subagent_stop": "working",
    "stop": "done",
    "session_end": "ended",
}
_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def base_dir() -> Path:
    return Path(os.environ.get(ENV_DIR) or Path.home() / ".axor" / "host")


def sessions_dir() -> Path:
    return base_dir() / "sessions"


def record_id(agent: str, session_id: str) -> str:
    return f"{agent}:{session_id}"


def _path(agent: str, session_id: str) -> Path:
    return sessions_dir() / f"{_SAFE.sub('_', agent)}-{_SAFE.sub('_', session_id)}.json"


# Claude Code's tools that put a question to the person: a question with
# choices, a plan to approve — and Qwen Code's, by their names there
_ASKING_TOOLS = ("AskUserQuestion", "ExitPlanMode", "ask_user_question", "exit_plan_mode")
# Claude Code's (and Qwen Code's) Notification hook, by `notification_type`: a dialog that waits
# for an answer, or the idle reminder after a turn ended. Any other type
# (auth_success, elicitation_complete, …) leaves the status as it is.
_NOTICE_STATUS = {
    "permission_prompt": "permission",
    "worker_permission_prompt": "permission",
    "elicitation_dialog": "asks",
    "elicitation_url_dialog": "asks",
    "agent_needs_input": "asks",
    "idle_prompt": "done",
}


def _status(event: HookEvent, raw_message: str) -> str:
    """``raw_message``: a notification's ``"<notification_type> <message>"``."""
    if event.kind == "notification":
        kind, _, text = raw_message.partition(" ")
        status = _NOTICE_STATUS.get(kind, "")
        if status == "permission" and any(t in text for t in _ASKING_TOOLS):
            return "asks"       # "Claude needs your permission to use AskUserQuestion"
        return status
    if event.kind == "pre_tool" and event.tool in _ASKING_TOOLS:
        return "asks"
    return _STATUS.get(event.kind, "")


def record(event: HookEvent, env: dict[str, str], *, message: str = "",
           now: float | None = None) -> Path | None:
    """Write (or update) this event's session record. Best effort: returns
    None and writes nothing when turned off, the session is unnamed or a
    job's or a swarm's own run."""
    if env.get(ENV_OFF, "") in ("0", "false", "off") or env.get(ENV_JOB) or env.get(ENV_SLOT):
        return None
    if not event.session_id or event.session_id == "unknown" or event.subagent_id:
        # a subagent's events belong to its parent session's terminal
        return None
    path = _path(event.agent, event.session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    ts = time.time() if now is None else now
    status = _status(event, message) or old.get("status") or "unknown"
    rec: dict[str, Any] = {
        "id": record_id(event.agent, event.session_id),
        "agent": event.agent,
        "session_id": event.session_id,
        "cwd": event.cwd or old.get("cwd", ""),
        # where it started: its name's folder, whatever folder it went to since
        **({"home": home} if (home := old.get("home") or ("" if old else event.cwd)) else {}),
        "transcript_path": event.transcript_path or old.get("transcript_path", ""),
        "status": status,
        "last_tool": event.tool if event.kind == "pre_tool" else
        ("" if status in ("done", "ended") else old.get("last_tool", "")),
        # the session's last calls, newest first: what a dialog on its screen
        # is about (axor_wrap.remote.prompts), said in full on the phone
        "calls": ([{"tool": event.tool, "input": _bounded(event.tool_input)}]
                  + list(old.get("calls") or [])[:CALLS - 1])
        if event.kind == "pre_tool" and event.tool else list(old.get("calls") or []),
        "asked_tool": _asked_tool(message) if status == "permission"
        else ("" if status != old.get("status") else old.get("asked_tool", "")),
        "terminal": _anchors(env) or old.get("terminal", {}),
        # the tool that started it (Orca, bb, …): the phone's list says "via Orca"
        **({"launcher": launcher} if (launcher := event.launcher or old.get("launcher", "")) else {}),
        "profile_inputs": profiles.inputs(env) if event.kind in (
            "session_start", "prompt", "pre_tool") or not old.get("profile_inputs")
        else old["profile_inputs"],
        "started": old.get("started", ts),
        "updated": ts,
        # when it last finished a task: a turn that ended after work, not a
        # start, an answered ask or the idle reminder (the phone's "Finished")
        "finished": ts if status == "done" and old.get("status") == "working"
        else old.get("finished", 0),
    }
    return path if _write(path, rec) else None


CALLS = 3
CALL_BYTES = 16_000
_ASKED = re.compile(r"permission to use (\S+)")


def _bounded(args: dict[str, Any]) -> dict[str, Any]:
    """A call's arguments, small enough to keep: a file's whole content is
    not what a person decides on."""
    if len(json.dumps(args, default=str)) <= CALL_BYTES:
        return args

    def cut(v: Any) -> Any:  # noqa: ANN401 - a JSON value
        if isinstance(v, str):
            return v[:2000] + "…" if len(v) > 2000 else v
        return v if isinstance(v, (int, float, bool)) or v is None else \
            json.dumps(v, default=str)[:2000]
    return {k: cut(v) for k, v in list(args.items())[:20]}


def _asked_tool(message: str) -> str:
    """"permission_prompt Claude needs your permission to use Bash" → Bash."""
    m = _ASKED.search(message)
    return m.group(1).rstrip(".") if m else ""


def _anchors(env: dict[str, str]) -> dict[str, str]:
    out = {k: env[k] for k in TERMINAL_ENV if env.get(k)}
    if (IS_WINDOWS or in_wsl()) and out.get("WEZTERM_PANE"):
        # no tty there for the host to ask what runs in the pane: the agent's
        # process is named instead, to ask whether it still runs
        proc = agent_process()
        if proc:
            out[AGENT_ANCHOR] = proc
    if out and in_wsl() and env.get("WSL_DISTRO_NAME"):
        # the distro a new tab opens in (windows.wsl_distro): the service has no name for it
        out["WSL_DISTRO_NAME"] = env["WSL_DISTRO_NAME"]
    return out


def end(agent: str, session_id: str, *, now: float | None = None) -> None:
    """Mark a session ended that ended without a word: its agent died (no
    SessionEnd hook ran), and its pane runs something else now."""
    path = _path(agent, session_id)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    rec.update(status="ended", last_tool="", updated=time.time() if now is None else now)
    _write(path, rec)


def _expired(rec: dict[str, Any], ts: float, max_age: float) -> bool:
    """Silent for ``max_age`` and not running: an open session nobody wrote to
    for days is still a session, as long as its agent's process runs."""
    if ts - float(rec.get("updated") or 0) <= max_age:
        return False
    return rec.get("status") == "ended" \
        or not process_running(str((rec.get("terminal") or {}).get(AGENT_ANCHOR) or ""))


def load(rid: str, *, max_age: float = 24 * 3600, now: float | None = None
         ) -> dict[str, Any] | None:
    """One session's record by its id (``agent:session_id``), ended or not:
    an ended session is resumed from it for a day."""
    agent, _, session_id = rid.partition(":")
    if not agent or not session_id:
        return None
    try:
        rec = json.loads(_path(agent, session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ts = time.time() if now is None else now
    if not isinstance(rec, dict) or rec.get("id") != rid \
            or _expired(rec, ts, max_age):
        return None
    return rec


def reopen(agent: str, session_id: str, anchors: dict[str, str] | None = None, *,
           now: float | None = None) -> None:
    """A session resumed in a new pane: no longer ended, and found in that
    pane (``anchors``) before its agent's first hook says so itself."""
    path = _path(agent, session_id)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if rec.get("status") == "ended":
        rec["status"] = "done"
    rec.update(last_tool="", asked_tool="", updated=time.time() if now is None else now)
    if anchors:
        rec["terminal"] = anchors
    _write(path, rec)


def moved(agent: str, session_id: str, transcript_path: str, resume_id: str) -> None:
    """A run that went on in another conversation's file (``past.claude_holder``):
    its chat is read there, and it resumes by that conversation's id
    (``resume_id``). Kept in its record, so the file is looked for once."""
    path = _path(agent, session_id)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    rec.update(transcript_path=transcript_path, resume_id=resume_id)
    _write(path, rec)


def adopt(agent: str, session_id: str, *, cwd: str, transcript_path: str,
          anchors: dict[str, str] | None, inputs: dict[str, str],
          now: float | None = None) -> None:
    """A session Axor has no record of (found in the agent's own history),
    resumed in a new pane from the phone: its record made now, so its row
    shows at once and its first hook finds it."""
    path = _path(agent, session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    ts = time.time() if now is None else now
    _write(path, {
        "id": record_id(agent, session_id), "agent": agent, "session_id": session_id,
        "cwd": cwd, "transcript_path": transcript_path, "status": "done", "last_tool": "",
        "calls": [], "asked_tool": "", "terminal": anchors or {}, "profile_inputs": inputs,
        "started": ts, "updated": ts,
    })


def rename(agent: str, session_id: str, name: str) -> bool:
    """A session's name, as its owner gave it on the phone ("" takes it off:
    its folder's name again). False when there is no such record."""
    path = _path(agent, session_id)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if name:
        rec["name"] = name
    else:
        rec.pop("name", None)
    return _write(path, rec)


def forget(agent: str, session_id: str) -> None:
    """A session taken off the list: its record goes; the agent's own
    transcript stays where it is."""
    with contextlib.suppress(FileNotFoundError):
        _path(agent, session_id).unlink()


def _write(path: Path, rec: dict[str, Any]) -> bool:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rec-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False
    return True


def load_all(*, max_age: float = 24 * 3600,
             now: float | None = None) -> list[dict[str, Any]]:
    """The sessions that run, and those of the last day, ended ones too (the
    phone lists those apart, to resume). Records silent for a day whose agent
    no longer runs are removed, so the directory does not grow forever."""
    ts = time.time() if now is None else now
    out = []
    folder = sessions_dir()
    if not folder.is_dir():
        return out
    for path in folder.glob("*.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _expired(rec, ts, max_age):
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        out.append(rec)
    return sorted(out, key=lambda r: -float(r.get("updated") or 0))
