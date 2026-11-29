"""``axor-wrap host`` — this laptop's terminal agents, on the owner's phone.

Reads the session registry the hooks keep, names each session's account,
reads its transcript into chat events, and posts all of it to the plane
(``POST /v1/remote/hosts/{machine}/up``). A second thread long-polls the
plane for what the owner typed (``GET …/inbox``) and types it into the
session's terminal pane. Contract: the control plane's
docs/remote-sessions-protocol-v0.1.md.

Phase 1.0 — what it is and is not yet:

* the plane can read what passes (end-to-end encryption is phase 1.2);
* WezTerm is the only terminal it can type into; a session elsewhere is
  shown read-only;
* a session whose account no profile names, once profiles are configured,
  is shown by its metadata alone: its chat and screen are not sent.
"""
from __future__ import annotations

import hashlib
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from axor_wrap.remote import profiles, registry, terminal
from axor_wrap.remote.transcript import Reader

HEARTBEAT_S = 15.0
TICK_S = 1.0
INBOX_WAIT_S = 20
MAX_FRAMES = 200
AGENT_BINARIES = {"claude-code": "claude", "codex": "codex"}

Http = Callable[[str, str, dict | None], dict]


def machine_id() -> str:
    """This laptop — one id per host name, whatever folder it starts in."""
    return "h-" + hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16]


def _say(text: str) -> None:
    print(f"[axor host] {text}", file=sys.stderr, flush=True)


class Host:
    def __init__(self, http: Http, *, machine: str | None = None,
                 backends: Sequence[Any] | None = None,
                 load_profiles: Callable[[], list[dict[str, Any]] | None] = profiles.load,
                 load_sessions: Callable[[], list[dict[str, Any]]] = registry.load_all,
                 isdir: Callable[[str], bool] = os.path.isdir,
                 clock: Callable[[], float] = time.time) -> None:
        self.http = http
        self.machine = machine or machine_id()
        self.backends = list(backends) if backends is not None else [
            b for b in terminal.backends() if b.available()]
        self._load_profiles = load_profiles
        self._load_sessions = load_sessions
        self._isdir = isdir
        self._clock = clock
        self._lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}     # id -> wire session
        self.panes: dict[str, terminal.Pane] = {}
        self.spawn_env: dict[str, dict[str, str]] = {}
        self.readers: dict[str, Reader] = {}
        self.watching: set[str] = set()
        self.screens: dict[str, str] = {}
        self._last_snapshot: list[dict[str, Any]] | None = None
        self.inbox_after = 0

    # ── the plane ────────────────────────────────────────────────────────────
    def heartbeat(self) -> None:
        self.http("POST", "/v1/machines/heartbeat", {
            "machine_id": self.machine, "host": socket.gethostname()[:120], "repo": "",
            "agents": [a for a, b in AGENT_BINARIES.items() if _which(b)]})

    def post(self, frames: list[dict[str, Any]]) -> None:
        for i in range(0, len(frames), MAX_FRAMES):
            self.http("POST", f"/v1/remote/hosts/{self.machine}/up",
                      {"frames": frames[i:i + MAX_FRAMES]})

    # ── what is running here ─────────────────────────────────────────────────
    def snapshot(self) -> list[dict[str, Any]]:
        configured = self._load_profiles()
        out = []
        panes: dict[str, terminal.Pane] = {}
        envs: dict[str, dict[str, str]] = {}
        for rec in self._load_sessions():
            agent = rec.get("agent") or "claude-code"
            prof = profiles.resolve(agent, rec.get("profile_inputs") or {}, configured)
            anchors = rec.get("terminal") or {}
            pane = terminal.find_pane(anchors, self.backends) \
                if rec.get("status") != "ended" else None
            sid = rec["id"]
            if pane is not None:
                panes[sid] = pane
            if prof is not None:
                envs[sid] = prof["env"]
            out.append({
                "id": sid, "agent": agent, "session_id": rec.get("session_id", ""),
                "cwd": rec.get("cwd", ""),
                "title": os.path.basename((rec.get("cwd") or "").rstrip("/")) or sid,
                "profile": prof["name"] if prof else None,
                "profile_color": prof["color"] if prof else None,
                "status": rec.get("status") or "unknown",
                "last_tool": rec.get("last_tool", ""),
                "terminal": pane.backend if pane else "",
                "controllable": pane is not None and prof is not None,
                "updated": _iso(float(rec.get("updated") or 0)),
                "_transcript": rec.get("transcript_path", ""),
            })
        with self._lock:
            self.panes, self.spawn_env = panes, envs
            self.sessions = {s["id"]: s for s in out}
        return out

    def tick(self) -> list[dict[str, Any]]:
        """One round: what changed since the last, as frames (posted)."""
        sessions = self.snapshot()
        frames: list[dict[str, Any]] = []
        wire = [{k: v for k, v in s.items() if not k.startswith("_")} for s in sessions]
        if wire != self._last_snapshot:
            frames.append({"type": "sessions", "sessions": wire})
            self._last_snapshot = wire
        live = set()
        for s in sessions:
            live.add(s["id"])
            if s["profile"] is None or not s["_transcript"]:
                continue        # an unnamed account's content goes nowhere
            reader = self.readers.get(s["id"])
            first = reader is None or reader.path != s["_transcript"]
            if first:
                reader = self.readers[s["id"]] = Reader(s["_transcript"], s["agent"])
            events = reader.read()
            if events or first:
                frames.append({"type": "chat", "session": s["id"], "events": events[-1000:],
                               "reset": first})
        for gone in [k for k in self.readers if k not in live]:
            del self.readers[gone]
        with self._lock:
            watching = [w for w in self.watching if w in self.panes
                        and self.sessions.get(w, {}).get("profile") is not None]
        for sid in watching:
            try:
                text = self._backend(self.panes[sid]).screen(self.panes[sid])
            except terminal.TerminalError:
                continue
            if text != self.screens.get(sid):
                self.screens[sid] = text
                frames.append({"type": "screen", "session": sid, "text": text})
        if frames:
            self.post(frames)
        return frames

    # ── what the owner typed ─────────────────────────────────────────────────
    def _backend(self, pane: terminal.Pane) -> Any:  # noqa: ANN401
        return next(b for b in self.backends if b.name == pane.backend)

    def handle(self, command: dict[str, Any]) -> dict[str, Any]:
        """Carry out one command; the result frame for the plane."""
        seq = command.get("seq", 0)
        try:
            self._do(command)
        except (terminal.TerminalError, ValueError, KeyError, StopIteration) as exc:
            return {"type": "result", "ref": seq, "ok": False, "error": str(exc)[:500]}
        return {"type": "result", "ref": seq, "ok": True, "error": None}

    def _do(self, command: dict[str, Any]) -> None:
        kind = command.get("type")
        if kind == "spawn":
            self._spawn(command)
            return
        sid = str(command.get("session") or "")
        with self._lock:
            pane = self.panes.get(sid)
            session = self.sessions.get(sid)
        if kind == "screen":
            with self._lock:
                (self.watching.add if command.get("watch") else self.watching.discard)(sid)
            self.screens.pop(sid, None)
            return
        if pane is None or session is None or session["profile"] is None:
            raise ValueError("this session cannot be typed into from here")
        backend = self._backend(pane)
        if kind == "text":
            backend.send_text(pane, str(command.get("text") or ""))
            if command.get("submit", True):
                backend.send_keys(pane, ["enter"])
        elif kind == "keys":
            keys = [k for k in command.get("keys") or [] if k in terminal.KEY_BYTES]
            if not keys:
                raise ValueError("no keys this host knows")
            backend.send_keys(pane, keys)
        else:
            raise ValueError(f"unknown command {kind!r}")

    def _spawn(self, command: dict[str, Any]) -> None:
        agent = command.get("agent")
        binary = AGENT_BINARIES.get(str(agent))
        if binary is None:
            raise ValueError(f"unknown agent {agent!r}")
        cwd = os.path.expanduser(str(command.get("cwd") or ""))
        if not self._isdir(cwd):
            raise ValueError(f"no such folder on this machine: {cwd}")
        prof = profiles.by_name(command.get("profile"), self._load_profiles())
        if prof is None:
            raise ValueError(f"no profile named {command.get('profile')!r} on this machine")
        if not self.backends:
            raise ValueError("no terminal this host can open (phase 1.0: WezTerm)")
        argv = [binary] + ([command["prompt"]] if command.get("prompt") else [])
        backend = self.backends[0]
        with self._lock:
            via = next((p for p in self.panes.values() if p.backend == backend.name and p.env),
                       None)
        backend.spawn(cwd, argv, prof["env"], via=via)

    def poll_inbox(self) -> list[dict[str, Any]]:
        got = self.http("GET", f"/v1/remote/hosts/{self.machine}/inbox"
                               f"?after={self.inbox_after}&wait={INBOX_WAIT_S}", None)
        results = [self.handle(c) for c in got.get("commands") or []]
        self.inbox_after = int(got.get("next") or 0)
        if results:
            self.post(results)
        return results

    # ── the loop ─────────────────────────────────────────────────────────────
    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        self.heartbeat()
        _say(f"machine {self.machine}: watching {registry.sessions_dir()}; terminals: "
             f"{', '.join(b.name for b in self.backends) or 'none (read-only)'}")
        if self._load_profiles() is None:
            _say(f"no {profiles.config_path()} — every session is profile 'default'")
        threading.Thread(target=self._inbox_loop, args=(stop,), daemon=True).start()
        beat = self._clock()
        backoff = 1.0
        while not stop.is_set():
            try:
                if self._clock() - beat >= HEARTBEAT_S:
                    self.heartbeat()
                    beat = self._clock()
                self.tick()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - keep running, say why
                _say(f"plane: {exc}")
                backoff = min(backoff * 2, 30.0)
                stop.wait(backoff)
                continue
            stop.wait(TICK_S)

    def _inbox_loop(self, stop: threading.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                self.poll_inbox()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001
                _say(f"inbox: {exc}")
                stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)


def _which(binary: str) -> bool:
    import shutil

    return shutil.which(binary) is not None


def _iso(ts: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else ""


def main(argv: Sequence[str] = ()) -> int:
    from axor_wrap import connection
    from axor_wrap.worker import http_client

    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        _say("not connected — run `axor-wrap connect <plane-url> --key <key>` first")
        return 2
    host = Host(http_client(url, key))
    try:
        host.run()
    except KeyboardInterrupt:
        return 0
    return 0


def status() -> int:
    """What the host would show, without the plane: `axor-wrap host status`."""
    configured = profiles.load()
    backends = [b for b in terminal.backends() if b.available()]
    print(f"machine: {machine_id()}   terminals: "
          f"{', '.join(b.name for b in backends) or 'none'}   profiles: "
          f"{'none configured (all default)' if configured is None else len(configured)}")
    for rec in registry.load_all():
        agent = rec.get("agent") or "claude-code"
        ins = rec.get("profile_inputs") or {}
        prof = profiles.resolve(agent, ins, configured)
        pane = terminal.find_pane(rec.get("terminal") or {}, backends)
        print(f"  {rec['id']:<52} {rec.get('status', '?'):<10} "
              f"{(prof or {}).get('name') or 'UNKNOWN':<12} "
              f"{pane.backend + ':' + pane.ref if pane else 'read-only':<14} "
              f"{rec.get('cwd', '')}")
        if prof is None:
            print(f"      account fingerprint: {profiles.fingerprint(agent, ins)}"
                  "  — add a profile matching it to name this account")
    return 0
