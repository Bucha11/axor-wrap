"""``axor-wrap hook <agent>`` — the command the agent CLI runs on each event.

Reads the event from stdin, asks the workspace sidecar (starting it if none
answers), and answers the agent. If no sidecar can be reached the call is still
judged — by a one-shot sidecar in this process, which knows only this call — so
a missing daemon never means an ungoverned call. ``AXOR_FAIL_CLOSED=1`` denies
instead when even that fails.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from axor_wrap import issued
from axor_wrap.agents.events import HookEvent, parse_event, render_decision
from axor_wrap.agents.sidecar import ENV_SOCKET, Sidecar, dial, socket_path
from axor_wrap.windows import spawn_detached

ENV_FAIL_CLOSED = "AXOR_FAIL_CLOSED"


def workspace_root(cwd: str) -> str:
    """The git root of ``cwd`` (one sidecar per repository), else ``cwd``.

    A worktree INSIDE its repository — where Claude Code's background sessions
    work (``.claude/worktrees/…``) — is the repository's: its sessions share
    the repository's sidecar, so what one of them fetched is tainted in the
    others. A worktree elsewhere on disk keeps a sidecar of its own: the
    repository's rules call writes outside it "outside", and that stays so."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel", "--git-common-dir"],
                             cwd=cwd or None, capture_output=True, text=True, timeout=2)
        lines = out.stdout.strip().splitlines() if out.returncode == 0 else []
        if lines:
            top = os.path.realpath(lines[0])
            common = lines[1] if len(lines) > 1 else ""
            if common:
                common = os.path.realpath(os.path.join(top, common))
                main = os.path.dirname(common) if os.path.basename(common) == ".git" else ""
                if main and main != top and top.startswith(main + os.sep):
                    return main
            return top
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.realpath(cwd or os.getcwd())


def _ask(path: str, event: HookEvent, timeout: float) -> dict:
    return _request(path, event.to_wire(), timeout)


def _start_sidecar(root: str, path: str) -> None:
    log = Path(path).with_suffix(".log")
    # the sidecar imports THIS axor_wrap, wherever it was loaded from — it runs
    # with the workspace as cwd, where the package is usually not importable
    package_parent = str(Path(__file__).resolve().parents[2])
    # it outlives the job that started it: never with a secret issued to one
    # (the job's own key to the plane among them), nor the job's mark — it is
    # not the job's, and stopping the job's processes must not stop it
    env = issued.without(dict(os.environ))
    env.pop("AXOR_JOB", None)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (package_parent, env.get("PYTHONPATH", "")) if p)
    with open(log, "ab") as out:
        spawn_detached(
            [sys.executable, "-m", "axor_wrap.agents.sidecar", "--root", root,
             "--socket", path],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=root, env=env,
        )


def ensure_sidecar(root: str, wait: float = 5.0) -> bool:
    """Start the workspace sidecar if none answers; True once one does."""
    path = socket_path(root)
    if _ping(path):
        return True
    _start_sidecar(root, path)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.1)
        if _ping(path):
            return True
    return False


def _ping(path: str) -> bool:
    try:
        _request(path, {"op": "node_report", "node_id": ""}, 2.0)
        return True
    except (OSError, ValueError):
        return False


def _request(path: str, message: dict, timeout: float) -> dict:
    with dial(path, timeout) as conn:
        conn.sendall((json.dumps(message) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf)


def node_report(root: str, node_id: str) -> dict:
    """What the sidecar saw a tree node do (see Sidecar.node_report). An
    unreachable sidecar reports an unknown node."""
    try:
        return _request(socket_path(root), {"op": "node_report", "node_id": node_id}, 10.0)
    except (OSError, ValueError):
        return {"known": False, "calls": [], "sources": []}


def hold(root: str, node_ids: list[str], state: str, tree_run: str = "",
         key: bytes | None = None) -> dict:
    """A tree's orchestrator passes its root's pause / stop to the nodes it runs
    (see Sidecar.hold). Signed with the run's key, a lift reaches registered
    nodes too (plan G6). An unreachable sidecar holds nothing."""
    from axor_wrap.agents.channel import sign_hold

    message: dict = {"op": "hold", "node_ids": node_ids, "state": state}
    if key is not None and tree_run:
        message.update(tree_run=tree_run, mac=sign_hold(key, tree_run, node_ids, state))
    try:
        return _request(socket_path(root), message, 10.0)
    except (OSError, ValueError):
        return {"held": {}}


def node_root(root: str, node_id: str) -> list[str] | None:
    """The sources in a node's context root, as the sidecar holds it (for the
    ``Axor-Root`` commit trailer, plan W3). None when the sidecar is not there."""
    try:
        answer = _request(socket_path(root), {"op": "node_root", "node_id": node_id}, 5.0)
    except (OSError, ValueError):
        return None
    sources = answer.get("sources")
    return list(sources) if isinstance(sources, list) else None


def register_tree(root: str, tree_run: str, key: bytes) -> bool:
    """Give the sidecar the key a tree run signs its acceptances with. Only
    the first registration of a run, before any of its nodes is seen, counts."""
    try:
        return bool(_request(socket_path(root), {"op": "tree_key", "tree_run": tree_run,
                                                 "key": key.hex()}, 10.0).get("ok"))
    except (OSError, ValueError):
        return False


def register_node(root: str, tree_run: str, node_id: str, pid: int, swarm: str,
                  key: bytes) -> bool:
    """Name the pid a tree node's CLI runs as (plan G6), before it is let go."""
    from axor_wrap.agents.channel import sign_node

    try:
        return bool(_request(socket_path(root), {
            "op": "node_pid", "tree_run": tree_run, "node_id": node_id, "pid": pid,
            "swarm": swarm, "mac": sign_node(key, tree_run, node_id, pid, swarm)},
            10.0).get("ok"))
    except (OSError, ValueError):
        return False


def accepted(root: str, tree_run: str, record: dict, key: bytes) -> bool:
    """Tell the sidecar a node's artifact was accepted (plan W3's merge gate)."""
    from axor_wrap.agents.githooks import sign_accepted

    try:
        return bool(_request(socket_path(root), {
            "op": "accepted", "tree_run": tree_run, "record": record,
            "mac": sign_accepted(key, record)}, 10.0).get("ok"))
    except (OSError, ValueError):
        return False
def device(cwd: str, message: dict) -> dict:
    """What a device paired with this laptop asked of a session in ``cwd``,
    for its workspace's sidecar (see Sidecar.device). Raises OSError when no
    sidecar answers there: the session's agent made no call through Axor yet.

    The laptop's daemon may not see the runtime folder the agent's terminal
    does (a service without XDG_RUNTIME_DIR, or the other way round): the
    other usual place is tried too."""
    root = workspace_root(cwd)
    paths = [socket_path(root)]
    if not os.environ.get(ENV_SOCKET) and os.name != "nt":
        import tempfile

        name = Path(paths[0]).name
        folder = Path(paths[0]).parent.name
        paths += [str(Path(base) / folder / name)
                  for base in (f"/run/user/{os.getuid()}", tempfile.gettempdir())]
    for path in dict.fromkeys(paths):
        if os.path.exists(path):
            return _request(path, {"op": "device", **message}, 10.0)
    raise FileNotFoundError(paths[0])


def decide(event: HookEvent, *, autostart: bool = True, timeout: float = 30.0) -> dict:
    root = workspace_root(event.cwd)
    path = socket_path(root)
    try:
        return _ask(path, event, timeout)
    except (OSError, ValueError):
        pass
    if autostart:
        _start_sidecar(root, path)
        deadline = time.time() + 5.0
        while time.time() < deadline:
            time.sleep(0.1)
            try:
                return _ask(path, event, timeout)
            except (OSError, ValueError):
                continue
    try:
        # judged alone: no shared ledger, no plane — but judged
        return Sidecar(root, plane_url="").handle(event)
    except Exception as exc:  # noqa: BLE001
        if os.environ.get(ENV_FAIL_CLOSED, "") not in ("", "0", "false"):
            return {"allow": False, "reason": f"axor: governance unavailable ({exc})"}
        return {"allow": True}


def _remember(event: HookEvent, raw: str) -> None:
    """Leave word of this session for `axor-wrap host` (axor_wrap.remote).
    Never in the way: whatever goes wrong here, the hook answers as before."""
    try:
        from axor_wrap.remote import registry

        message = ""
        if event.kind == "notification":
            data = json.loads(raw)
            message = f"{data.get('notification_type', '')} {data.get('message', '')}"
        registry.record(event, dict(os.environ), message=message)
    except Exception:  # noqa: BLE001, S110 - best effort by design
        pass


# how long a hook event is remembered as run: a tool call's id is never
# reused, so a while; an event without one only for a duplicate fired with it
SEEN_TOOL_S = 120.0
SEEN_OTHER_S = 5.0


def _first_run(event: HookEvent, raw: str, *, now: float | None = None) -> bool:
    """Whether this hook is the first to run for this event. The same axor
    hook configured twice (user-wide and in the project) is called twice for
    one event: the second answers nothing, so the call is judged — and sent
    to the plane — once. Whichever of the two runs first takes the marker;
    where the marker cannot be written, both run, as before."""
    from axor_wrap.remote import registry

    if event.tool_use_id:
        ident, ttl = "|".join((event.agent, event.session_id, event.kind, event.tool_use_id,
                               event.cwd)), SEEN_TOOL_S
    else:
        ident, ttl = f"{event.agent}|{raw}", SEEN_OTHER_S
    folder = registry.base_dir() / "seen"
    ts = time.time() if now is None else now
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for old in folder.iterdir():
            with contextlib.suppress(OSError, ValueError):
                if ts - old.stat().st_mtime > float(old.name.split("-", 1)[0]):
                    old.unlink()
        name = f"{int(ttl)}-{hashlib.sha256(ident.encode()).hexdigest()[:32]}"
        fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    os.close(fd)
    return True


def hook_main(agent: str) -> int:
    # a secret issued to this job (axor_wrap.issued) never reaches the sidecar
    # in what the agent called or got back: the sidecar outlives the job
    raw = issued.redact_text(sys.stdin.read())
    try:
        event = parse_event(agent, raw, dict(os.environ))
    except (ValueError, TypeError) as exc:
        print(f"axor: unreadable hook event: {exc}", file=sys.stderr)
        return 0
    if not _first_run(event, raw):
        return 0        # the same event, already in another axor hook's hands
    _remember(event, raw)
    if event.kind == "notification":
        return 0        # nothing to govern: it only tells the phone
    decision = decide(event)
    if event.transcript_path:
        # a swarm agent: its transcript says what it spent (axor_wrap.swarm.spend)
        from axor_wrap.swarm.spend import note_transcript

        note_transcript(event.transcript_path)
    if event.kind in ("pre_tool", "post_tool"):
        # a swarm agent: each call, for sentinel's exfiltration predicates on its host
        from axor_wrap.swarm.sessions import record_call

        response = event.tool_response if event.kind == "post_tool" else None
        failed = isinstance(response, dict) and bool(response.get("is_error")
                                                      or response.get("error"))
        if event.kind == "post_tool" or not decision.get("allow", True):
            record_call(event.session_id, event.tool, event.tool_input,
                        executed=event.kind == "post_tool" and not failed,
                        denied=event.kind == "pre_tool")
    if event.kind == "post_tool":
        # a swarm agent: what it read, for tracing a wrong answer agents share,
        # and a word beside it when the gate traced it as a source of one
        from axor_wrap.swarm.reads import record, warning

        record(event.tool, event.tool_input, event.tool_response)
        warn = warning(event.tool, event.tool_input)
        if warn:
            note = decision.get("note")
            decision = {**decision, "note": f"{note}\n\n{warn}" if note else warn}
    out, code = render_decision(event, decision)
    if out:
        print(out)
    return code
