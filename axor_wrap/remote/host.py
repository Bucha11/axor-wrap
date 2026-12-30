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

import contextlib
import hashlib
import json
from urllib.parse import quote
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from axor_wrap import mcp_pins
from axor_wrap.machine import machine_id  # noqa: F401 - this machine's one id, kept
from axor_wrap.remote import accounts as accounts_mod
from axor_wrap.remote import devices as devices_mod
from axor_wrap.remote import changes as changes_mod
from axor_wrap.remote import e2e, folders, past, profiles, prompts, providers, registry, spawn, team, terminal
from axor_wrap.remote import transcript as transcript_mod
from axor_wrap.remote import uploads as uploads_mod
from axor_wrap.remote.transcript import Reader
from axor_wrap.windows import cli_argv, host_name, host_slug, machine_traits

HEARTBEAT_S = 15.0
# a pair's note to a session whose turn is over: asked about this often, and
# the words that start its turn (the prompt hook gives it the notes themselves)
NOTES_WAKE_S = 10.0
NOTE_WAKE_TEXT = "Axor: a note from the pair session is waiting for you."
NOTE_WAKE_AGENTS = ("claude-code", "codex", "qwen-code")
# a new session stopped at Claude Code's sign-in: looked for this often, for
# this long after the host first sees it, and said in these words
LOGIN_LOOK_S = 10.0
LOGIN_WINDOW_S = 30 * 60.0
LOGIN_WORDS = "Claude Code on this machine needs a login"
HEARTBEAT_RETRY_S = 5.0     # after a heartbeat the plane did not take
ALIVE_TTL_S = 10.0     # how long "this pane still answers" is trusted
ACCOUNTS_S = 30.0      # how long the accounts found on disk are trusted
NAME_MAX = 80          # a session's name, as its owner gives it
# how long after a slash command its session's screen is read for a dialog: no
# hook says "/model" asks "Switch model?", and a slow round takes half a minute
COMMAND_LOOK_S = 120.0
TOPIC_TTL_S = 10.0     # how long a session's topic (its pane's title, its transcript) is trusted
TICK_S = 1.0
CHAT_S = 0.2           # how often the open transcripts are looked at for new lines
RETRY_MAX_S = 5.0      # the longest pause before the plane is asked again
INBOX_WAIT_S = 20
MAX_FRAMES = 200
# one request to the plane, as sent (JSON): under the 1 MB nginx takes in front
# of it, which cuts a bigger body off mid-upload (the laptop sees only an EOF)
BATCH_BYTES = 512_000
# a chat frame's events, before sealing (base64 adds a third): the newest that fit
CHAT_BYTES = 300_000
# what a round sends of a session it starts reading (the daemon started, the
# plane restarted, a device paired): the tail the phone joins to what it has.
# A chat opened on the phone asks for its history by its cursor, up to CHAT_BYTES
TAIL_BYTES = 32_000
IMAGE_PIECE = 512 * 1024    # a picture's piece: its base64, sealed, fits one frame
IMAGE_MAX = 20 * 1024 * 1024
IMAGES_KEPT = 4             # pictures read whole, kept while the phone takes their pieces
# the plane keeps who is paired in memory: say it again now and then, so a
# plane that restarted learns it without waiting for the set to change
DEVICES_EVERY_S = 300.0
AGENT_BINARIES = {"claude-code": "claude", "codex": "codex", "qwen-code": "qwen"}
# a session's git from the phone (remote/changes.py): each act as its chat line
# names it; `changes` only reads
# an agent's session id, as it goes on a resume's command line
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# how long an ended session's chat still goes out with each tick (the phone
# keeps it in the main list as long; after that, under "Ended — last 24 h")
ENDED_LIVE_S = 600.0
# how long a resumed session waits for its pane before it may be resumed again
RESUME_WAIT_S = 60.0
# how often an ended Claude Code session whose transcript was never written is
# looked for in its folder's other files (past.claude_holder)
HOLDER_S = 60.0
# what a paired device with control asks of a session's agent itself, carried
# to the workspace's sidecar (axor_wrap.agents.sidecar.Sidecar.device): the
# laptop trusts the device it paired, so no operator key is needed — the plane
# only learns the outcome (a `control` frame), for its Inbox, Agents and audit
GOVERN_KINDS = ("allow_once", "hold", "cap")
# the MCP gates' snapshots (axor_wrap.mcp_pins) go to the plane this often, and
# the team's mode for a changed tool is read back this often
MCP_OUTBOX_S = 10.0
MCP_SETTINGS_S = 60.0
# a round of the loop past this is said, with what took the time: a new
# session reaches the phone only through the round (tick), so a slow one
# is a session late on the phone
SLOW_ROUND_S = 5.0
FILES_SETTLE_S = 1.0     # a message with files: its paste settles before Enter
SCREEN_SETTLE_S = 0.15   # keys pressed: the agent redraws before its screen is read
TYPED_IDS_KEPT = 500     # the phone's message ids remembered, so a retry types nothing
GIT_KINDS = {"changes": "", "commit": "Commit", "pr": "Pull request",
             "git_identity": "Git identity", "branch": "New branch", "pull": "Pull"}

Http = Callable[[str, str, dict | None], dict]


def _say(text: str) -> None:
    print(f"[axor host] {text}", file=sys.stderr, flush=True)


class Host:
    def __init__(self, http: Http, *, machine: str | None = None,
                 backends: Sequence[Any] | None = None,
                 load_profiles: Callable[[], list[dict[str, Any]] | None] = profiles.load,
                 load_sessions: Callable[[], list[dict[str, Any]]] = registry.load_all,
                 load_accounts: Callable[[], list[dict[str, Any]]] = accounts_mod.detect,
                 isdir: Callable[[str], bool] = os.path.isdir,
                 clock: Callable[[], float] = time.time,
                 spawner: spawn.Spawner | None = None,
                 devices: devices_mod.Devices | None = None,
                 host_key: devices_mod.HostKey | None = None,
                 plaintext: bool | None = None,
                 beat: Callable[[], None] | None = None) -> None:
        self.http = http
        self._beat = beat
        self.machine = machine or machine_id()
        self.backends = list(backends) if backends is not None else [
            b for b in terminal.backends() if b.available()]
        self._load_profiles = load_profiles
        self._load_sessions = load_sessions
        self._load_accounts = load_accounts
        self._accounts: tuple[float, list[dict[str, Any]]] | None = None
        self._isdir = isdir
        self._clock = clock
        self._lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}     # id -> wire session
        self.panes: dict[str, terminal.Pane] = {}
        self.spawn_env: dict[str, dict[str, str]] = {}
        self.readers: dict[str, Reader] = {}
        self.watching: set[str] = set()
        self.screens: dict[str, str] = {}
        self._last_snapshot: tuple[list[dict[str, Any]], list[str], list[str]] | None = None
        self.start_folders: list[str] = []        # where New session may start (folders.known)
        self.inbox_after = 0
        self._alive: dict[terminal.Pane, tuple[float, bool]] = {}
        self._topics: dict[str, tuple[float, str]] = {}     # session id -> (when, topic)
        self._models: dict[str, tuple[float, str]] = {}     # session id -> (when, model)
        self._efforts: dict[str, tuple[float, str]] = {}    # session id -> (when, effort)
        self.spawner = spawner or spawn.Spawner(self.backends)
        # (pane, anchors) of the sessions here, most recently used first
        self.recent: list[tuple[terminal.Pane | None, dict[str, str]]] = []
        self._terminals: tuple[float, list[str]] = (0.0, [])
        # phase 1.2: everything a paired device sees is sealed for it alone
        # (docs/remote-sessions-e2e-v0.1.md); the clear protocol is a dev mode
        self.devices = devices or devices_mod.Devices()
        self.host_key = host_key or devices_mod.HostKey()
        self.plaintext = bool(spawn.settings_root().get("plaintext")) if plaintext is None \
            else plaintext
        self._keys: dict[tuple[str, str], bytes] = {}     # (device id, pub) -> pair key
        self._counter = e2e.Counter()
        # the tick and the inbox thread both send: a frame sealed later must
        # not reach the plane first, or the phone drops the earlier one as a
        # replay (its counter `n` only goes up) — a history answer, typically
        self._send_lock = threading.Lock()
        # how many posts wait for the send lock: a long history steps aside for them
        self._wanting = 0
        self._wanting_lock = threading.Lock()
        self._last_devices: tuple[bool, list[dict[str, Any]]] | None = None
        self._devices_at = 0.0
        self._seen_devices: set[str] = set()
        # a team runner's: who wrote what, and who takes part in a session
        self.authors = team.Authors()
        self._taking_part: dict[str, set[str]] = {}
        # the plane keeps what it was told in memory: when it restarted (a new
        # `boot` in its answer) or a post did not go through, everything goes
        # out again at the next tick
        self._boot: str | None = None
        self._stale = False
        # the transcripts' readers, and their chat going out in the order read:
        # the round and the chat thread (_chat_loop) both do it
        self._chat_lock = threading.Lock()
        self._notes_asked = 0.0
        self._woken: dict[str, int] = {}
        # the status each session had at the last tick: a push goes out when
        # one turns to asks / permission, or from working to done; not while it stays
        self._statuses: dict[str, str] | None = None
        # new sessions as first seen (id -> when), and those whose person
        # heard that it waits for a sign-in
        self._login_seen: dict[str, float] = {}
        self._login_told: set[str] = set()
        self._login_looked = 0.0
        # sessions with a commit or a pull request under way (one at a time each)
        self._git_busy: set[str] = set()
        # the folders each session's agent worked in, read from its transcript
        self._folders: dict[str, transcript_mod.Folders] = {}
        # sessions resumed a moment ago (id -> when): one tap opens one pane
        self._resuming: dict[str, float] = {}
        # pictures being sent to a phone, a piece at a time (_image)
        self._images: dict[str, tuple[str, bytes]] = {}
        # files being sent to a phone to keep, a piece at a time (_file)
        self._files: dict[str, tuple[str, bytes]] = {}
        # a Claude Code transcript's first folder, read once (_home)
        self._homes: dict[str, str] = {}
        # sessions whose run was looked for in another file (id -> when)
        self._holders: dict[str, float] = {}
        # what each session's pane asks its person now (prompts.build), as sent
        self.prompts: dict[str, dict[str, Any]] = {}
        # files a paired device attaches to a message, as their pieces arrive
        self.uploads = uploads_mod.Uploads(clock)
        # the phone's own id of each message typed: a retry of one that went
        # through (its answer lost while the plane restarted) is not typed twice
        self._typed_ids: dict[str, None] = {}
        # session id -> when a slash command was last typed into it, or the
        # dialog it opened last seen (_look_for_prompts)
        self._commanded: dict[str, float] = {}
        self._sleep: Callable[[float], None] = time.sleep
        self._local_minutes: Callable[[], int] = lambda: (
            time.localtime().tm_hour * 60 + time.localtime().tm_min)
        self._mcp_outbox_at: float | None = None
        self._mcp_settings_at: float | None = None
        # provider accounts (DeepSeek, Kimi, …): the plane holds them sealed to this machine
        providers.PLANE.configure(http, self.machine, self.host_key.private)

    # ── the plane ────────────────────────────────────────────────────────────
    def running(self) -> int:
        """Sessions working at the last tick: what stops if this laptop goes quiet."""
        return sum(1 for s in (self._statuses or {}).values() if s == "working")

    def heartbeat(self) -> None:
        if self._beat is not None:
            self._beat(sessions=self.running())   # the daemon: the worker's, naming its jobs
            return
        try:
            seal_key = self.host_key.public_b64()
        except (ImportError, RuntimeError, OSError, ValueError):
            seal_key = ""
        answer = self.http("POST", "/v1/machines/heartbeat", {
            "machine_id": self.machine, "host": host_name()[:120], "repo": "",
            "sessions": self.running(),
            "agents": [a for a, b in AGENT_BINARIES.items() if _which(b)],
            "accounts": accounts_mod.report(), "seal_key": seal_key,
            "providers": providers.public(), **machine_traits()})
        providers.PLANE.on_heartbeat(answer)
        team.take(answer, self.devices)

    def post(self, frames: list[dict[str, Any]]) -> None:
        """In requests of at most MAX_FRAMES frames and BATCH_BYTES bytes."""
        batch: list[dict[str, Any]] = []
        size = 0
        for frame in frames:
            n = len(json.dumps(frame)) + 2
            if batch and (len(batch) == MAX_FRAMES or size + n > BATCH_BYTES):
                self._up(batch)
                batch, size = [], 0
            batch.append(frame)
            size += n
        if batch:
            self._up(batch)

    def _up(self, frames: list[dict[str, Any]]) -> None:
        got = self.http("POST", f"/v1/remote/hosts/{self.machine}/up", {"frames": frames})
        self._note_boot(got)

    def _note_boot(self, got: Any) -> None:  # noqa: ANN401 - the plane's JSON
        boot = got.get("boot") if isinstance(got, dict) else None
        if not isinstance(boot, str) or not boot or boot == self._boot:
            return
        if self._boot is not None:
            _say("the plane restarted: sending everything again")
            self._mark_stale()
        self._boot = boot

    def _mark_stale(self) -> None:
        with self._lock:
            self._stale = True

    # ── what is running here ─────────────────────────────────────────────────
    def snapshot(self) -> list[dict[str, Any]]:
        for b in self.backends:
            if hasattr(b, "new_round"):
                b.new_round()
        configured = self._load_profiles()
        accounts = self.accounts()
        out = []
        panes: dict[str, terminal.Pane] = {}
        envs: dict[str, dict[str, str]] = {}
        recent: list[tuple[terminal.Pane | None, dict[str, str]]] = []
        recs = [self._holder(rec) for rec in self._load_sessions()]
        known = {rec.get("id") for rec in recs}
        after = _successors(recs)
        for rec in recs:
            agent = rec.get("agent") or "claude-code"
            if rec.get("resume_id") and registry.record_id(agent, rec["resume_id"]) in known:
                continue        # its conversation has its own row: one row for one conversation
            ins = rec.get("profile_inputs") or {}
            prof = profiles.resolve(agent, ins, configured)
            anchors = rec.get("terminal") or {}
            pane = self._live_pane(anchors) if rec.get("status") != "ended" else None
            if pane is None and rec.get("status") in ("working", "asks", "permission") \
                    and _agent_gone(anchors):
                # its agent died with no SessionEnd hook (`wsl --shutdown`, a
                # killed terminal): ended, so it can be resumed
                registry.end(agent, str(rec.get("session_id") or ""), now=self._clock())
                rec = {**rec, "status": "ended", "updated": self._clock()}
            # read only for want of a channel (WSL interop broken): said why
            why = self._unreachable(anchors) if pane is None and rec.get("status") != "ended" \
                else ""
            # its pane did not answer, yet its agent still runs there: never
            # offered as one to resume (a second agent would write one history)
            runs_there = pane is None and rec.get("status") != "ended" and _agent_runs(anchors)
            sid = rec["id"]
            recent.append((pane, anchors))
            if pane is not None:
                panes[sid] = pane
            if prof is not None:
                envs[sid] = prof["env"]
            out.append({
                "id": sid, "agent": agent,
                # the id its agent resumes it by: the conversation it went on in
                "session_id": rec.get("resume_id") or rec.get("session_id", ""),
                "cwd": rec.get("cwd", ""),
                # the tool that started it (Orca, bb, …): "via Orca" on the phone
                **({"launcher": rec["launcher"]} if rec.get("launcher") else {}),
                # its folder: where it started, not where its agent went with cd —
                # a name that stays the same from one look to the next
                "title": rec.get("name") or os.path.basename(self._home(rec).rstrip("/\\")) or sid,
                # no folder for New session: a spawn there is refused (_spawn)
                "home_folder": bool(rec.get("cwd")) and accounts_mod.is_home_or_root(rec["cwd"]),
                "profile": prof["name"] if prof else None,
                "profile_color": prof["color"] if prof else None,
                "account": accounts_mod.of_session(agent, ins, accounts),
                # the backend it really talks to: a provider's name (its base
                # URL is a preset's), and the model its transcript says
                "provider": providers.name_of(ins.get("base_url", "")) if agent == "claude-code"
                else providers.name_of(ins.get("openai_base_url", "")) if agent == "qwen-code"
                else "",
                # its provider's id and region: the data-residency label
                **(dict(zip(("provider_id", "region"), providers.of_base(
                    ins.get("openai_base_url" if agent == "qwen-code" else "base_url", ""),
                    str(agent)), strict=True)) if agent in ("claude-code", "qwen-code") else {}),
                "model": self._model(sid, rec.get("transcript_path", ""), ins, agent)
                if prof is not None else "",
                # Claude Code's effort, as the session took it or its settings say
                "effort": self._effort(sid, rec.get("transcript_path", ""), ins)
                if prof is not None and agent == "claude-code" else "",
                "_notify": prof.get("notify") if prof else None,
                "status": rec.get("status") or "unknown",
                "last_tool": rec.get("last_tool", ""),
                "terminal": pane.backend if pane else "",
                "controllable": pane is not None and prof is not None,
                **({"unreachable": why} if why else {}),
                **({"runs_there": True} if runs_there else {}),
                # content: an unrecognised profile's session passes none
                "topic": self._topic(sid, agent, pane, rec.get("transcript_path", ""))
                if prof is not None else "",
                "started": _iso(float(rec.get("started") or 0)),
                "updated": _iso(float(rec.get("updated") or 0)),
                "finished": _iso(float(rec.get("finished") or 0)),
                "_transcript": rec.get("transcript_path", ""),
                # ended a while ago: its chat no longer changes, so none goes out
                # with each tick (a phone that opens it asks for its history)
                "_quiet": rec.get("status") == "ended"
                and self._clock() - float(rec.get("updated") or 0) > ENDED_LIVE_S,
                "_calls": rec.get("calls") or [],
                "_asked": rec.get("asked_tool", ""),
                # it ended and its pane went on in another (/clear, /resume):
                # the phone's chat follows it there, the list shows that one
                **({"next": after[sid]} if sid in after else {}),
            })
        offered = folders.known((self._home(rec), float(rec.get("updated") or 0)) for rec in recs)
        with self._lock:
            self.start_folders = offered
            self.panes, self.spawn_env, self.recent = panes, envs, recent
            self.sessions = {s["id"]: s for s in out}
        return out

    def _holder(self, rec: dict[str, Any]) -> dict[str, Any]:
        """An ended Claude Code session whose transcript was never written
        (``/resume`` inside it went on in another conversation): the file that
        holds its run, looked for every HOLDER_S until found, then kept in its
        record (``transcript_path``, and ``resume_id``, that file's own id)."""
        path = str(rec.get("transcript_path") or "")
        if rec.get("agent") != "claude-code" or rec.get("status") != "ended" or not path \
                or rec.get("resume_id"):
            return rec
        now, rid = self._clock(), str(rec.get("id") or "")
        if now - self._holders.get(rid, -HOLDER_S) < HOLDER_S:
            return rec
        self._holders[rid] = now
        sid = str(rec.get("session_id") or "")
        # its lines are written after it started (a clock's second of slack)
        found = past.claude_holder(path, sid, float(rec.get("started") or 0) - 1)
        if found is None:
            return rec
        registry.moved("claude-code", sid, str(found), found.stem)
        return {**rec, "transcript_path": str(found), "resume_id": found.stem}

    def accounts(self) -> list[dict[str, Any]]:
        """This machine's accounts, looked for again every ACCOUNTS_S."""
        now = self._clock()
        if self._accounts is None or now - self._accounts[0] > ACCOUNTS_S:
            self._accounts = (now, self._load_accounts())
        return self._accounts[1] + providers.PLANE.accounts()

    def _just_commanded(self, sid: str) -> bool:
        return self._clock() - self._commanded.get(sid, float("-inf")) <= COMMAND_LOOK_S

    def _model(self, sid: str, transcript: str, ins: dict[str, str],
               agent: str = "claude-code") -> str:
        """The model a session talks to: the last its transcript names
        (``message.model``), else the one its environment asked for, else, for
        Claude Code, the one its settings start it on: a new session, with no
        answer yet, showed no model at all beside its effort."""
        now = self._clock()
        seen = self._models.get(sid)
        if seen is not None and now - seen[0] <= TOPIC_TTL_S and not self._just_commanded(sid):
            return seen[1]
        found = (transcript_mod.model(transcript) if transcript else "") or ins.get(
            "openai_model" if agent == "qwen-code" else "model", "")
        if not found and agent == "claude-code":
            found = transcript_mod.set_model(self._claude_settings(ins))
        self._models[sid] = (now, found)
        return found

    @staticmethod
    def _claude_settings(ins: dict[str, str]) -> str:
        home = ins.get("claude_config_dir") or os.environ.get("CLAUDE_CONFIG_DIR") \
            or str(Path.home() / ".claude")
        return str(Path(home) / "settings.json")

    def _effort(self, sid: str, transcript: str, ins: dict[str, str]) -> str:
        """A Claude Code session's effort (transcript.effort): the phone's
        picker showed none, so what was set could not be seen there."""
        now = self._clock()
        seen = self._efforts.get(sid)
        if seen is not None and now - seen[0] <= TOPIC_TTL_S and not self._just_commanded(sid):
            return seen[1]
        found = transcript_mod.effort(transcript, self._model(sid, transcript, ins),
                                      self._claude_settings(ins))
        self._efforts[sid] = (now, found)
        return found

    def _topic(self, sid: str, agent: str, pane: terminal.Pane | None, transcript: str) -> str:
        """What tells a session from another in the same folder: its pane's
        title (Claude Code's topic), else its transcript's summary or first
        prompt. Looked for again every TOPIC_TTL_S."""
        now = self._clock()
        seen = self._topics.get(sid)
        if seen is not None and now - seen[0] <= TOPIC_TTL_S:
            return seen[1]
        named = ""
        backend = self._backend(pane) if pane is not None else None
        if backend is not None and hasattr(backend, "title"):
            named = transcript_mod.pane_topic(backend.title(pane))
        found = named or (transcript_mod.topic(transcript, agent) if transcript else "")
        self._topics[sid] = (now, found)
        return found

    def _home(self, rec: dict[str, Any]) -> str:
        """The folder a session started in: its hooks' first folder (the
        record keeps it), else, for a Claude Code session recorded before
        that, its transcript's first; else the folder its hooks saw last."""
        if rec.get("home"):
            return str(rec["home"])
        transcript = str(rec.get("transcript_path") or "")
        if rec.get("agent", "claude-code") == "claude-code" and transcript:
            if transcript not in self._homes:
                self._homes[transcript] = past.claude_started_in(transcript)
            if self._homes[transcript]:
                return self._homes[transcript]
        return str(rec.get("cwd") or "")

    def _live_pane(self, anchors: dict[str, str]) -> terminal.Pane | None:
        """The best channel that still answers (docs/mobile-app-v0.2.md
        §3.7.5): backends are tried in priority order, and one whose pane is
        gone — the tab closed, the multiplexer restarted — gives way to the
        next, down to read-only. Checked at most every ALIVE_TTL_S."""
        now = self._clock()
        for backend in self.backends:
            pane = backend.detect(anchors)
            if pane is None:
                continue
            check = getattr(backend, "alive", None)
            if check is None:
                return pane
            seen = self._alive.get(pane)
            if seen is None or now - seen[0] > ALIVE_TTL_S:
                seen = self._alive[pane] = (now, bool(check(pane)))
            if seen[1]:
                return pane
        return None

    def _unreachable(self, anchors: dict[str, str]) -> str:
        """Why the pane ``anchors`` name cannot be reached, when its backend
        knows (terminal.INTEROP); "" otherwise."""
        return next((b.unreachable for b in self.backends
                     if getattr(b, "unreachable", "") and b.detect(anchors) is not None), "")

    def terminals(self) -> list[str]:
        """What a new session can open in, for the phone to offer (every 30 s)."""
        now = self._clock()
        if now - self._terminals[0] > 30 or not self._terminals[0]:
            with self._lock:
                panes = list(self.panes.values())
            self._terminals = (now, spawn.available(self.backends, self.spawner.conf, panes)
                               if hasattr(self.spawner, "conf") else [])
        return self._terminals[1]

    def tick(self) -> list[dict[str, Any]]:
        """One round: what changed since the last, as frames (posted)."""
        sessions = self.snapshot()
        frames: list[dict[str, Any]] = []
        paired = set(self._paired())
        with self._lock:
            stale, self._stale = self._stale, False
        if stale or paired - self._seen_devices:
            # a device just paired, the plane restarted or did not take the
            # last post: everything goes out again, so the phone has the whole
            # picture (devices, sessions, each chat from the top)
            self._last_snapshot = None
            self._last_devices = None
            with self._chat_lock:
                self.readers.clear()
            self.screens.clear()
            self.prompts.clear()
        self._seen_devices = paired
        asked, seen = self._look_for_prompts(sessions)
        wire = [{k: v for k, v in s.items() if not k.startswith("_")} for s in sessions]
        terminals = self.terminals()
        if (wire, terminals, self.start_folders) != self._last_snapshot:
            frames.append({"type": "sessions", "sessions": wire, "terminals": terminals,
                           "folders": self.start_folders})
            self._last_snapshot = (wire, terminals, self.start_folders)
        after = list(asked)
        with self._lock:
            watching = [w for w in self.watching if w in self.panes
                        and self.sessions.get(w, {}).get("profile") is not None]
        for sid in watching:
            try:
                text = seen[sid] if sid in seen else \
                    self._backend(self.panes[sid]).screen(self.panes[sid])
            except terminal.TerminalError:
                continue
            if text != self.screens.get(sid):
                self.screens[sid] = text
                after.append({"type": "screen", "session": sid, "text": text})
        with self._chat_lock:
            sent = self.emit(frames + self._new_chat(sessions) + after)
        # what asks the plane something of its own goes last: a push used to
        # go out first, and the chat waited for it
        self._notify_turns(sessions)
        self._tell_login(sessions)
        self._wake_for_notes(sessions)
        return sent

    def _new_chat(self, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What the sessions' transcripts gained, as chat frames; one not read
        before starts here (under the chat lock)."""
        frames: list[dict[str, Any]] = []
        live = set()
        for s in sessions:
            if s["profile"] is None:
                continue        # an unnamed account's content goes nowhere: no reader kept
            live.add(s["id"])
            if not s["_transcript"] or s["_quiet"]:
                continue
            reader = self.readers.get(s["id"])
            first = reader is None or reader.path != s["_transcript"]
            if first:
                reader = self.readers[s["id"]] = Reader(s["_transcript"], s["agent"])
            frames += self._chat_of(s["id"], reader, first)
        for gone in [k for k in self.readers if k not in live]:
            del self.readers[gone]
        return frames

    def _chat_of(self, sid: str, reader: Reader, first: bool = False) -> list[dict[str, Any]]:
        events = reader.read()
        if not events and not first:
            return []
        fit = self._signed(sid, _fit(events, TAIL_BYTES if first else CHAT_BYTES))
        # cut short: the phone starts over from these, with no gap
        return [{"type": "chat", "session": sid, "events": fit,
                 "reset": first or len(fit) < len(events), "cursor": reader.cursor()}]

    def send_chat(self) -> list[dict[str, Any]]:
        """The new lines of the transcripts a round already reads, now: a
        round looks at every terminal and took seconds, and all an agent said
        meanwhile came at once. Nothing while a round has everything to send
        again (the plane is away, or restarted): that starts each chat over."""
        with self._chat_lock:
            with self._lock:
                if self._stale:
                    return []
            frames = [f for sid, r in self.readers.items() if r.grew() for f in self._chat_of(sid, r)]
            return self.emit(frames) if frames else []

    # ── a dialog on a session's screen, as buttons ──────────────────────────
    def _look_for_prompts(self, sessions: list[dict[str, Any]]
                          ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Read the screen of each session that may be asking (a question,
        a permission; Codex has no hook that says so, so while it works too)
        and of each that was: a ``prompt`` frame when what it asks changed,
        ``prompt_gone`` when it no longer asks. Each wire session names its
        prompt's id (``prompt``), so a phone that missed a frame still drops
        a card that is gone. Sealed only: the clear protocol has no prompt.
        Returns the frames and the screens read, for the watched ones."""
        frames: list[dict[str, Any]] = []
        seen: dict[str, str] = {}
        if self.plaintext:
            return frames, seen
        with self._lock:
            panes = dict(self.panes)
        for s in sessions:
            sid, pane = s["id"], panes.get(s["id"])
            may_ask = s["status"] in ("asks", "permission") or (
                s["agent"] == "codex" and s["status"] == "working")
            # a slash command typed from the phone may open a dialog of its own
            # ("/model" in a cached conversation), its session still "done"
            commanded = self._just_commanded(sid)
            found = None
            if pane is not None and s["profile"] is not None \
                    and (may_ask or commanded or sid in self.prompts):
                try:
                    seen[sid] = self._backend(pane).screen(pane)
                except terminal.TerminalError:
                    s["prompt"] = self.prompts.get(sid, {}).get("id", "")
                    continue                    # not read: what was asked stays
                if may_ask or not commanded:
                    found = prompts.build(sid, s["agent"], seen[sid], s["_calls"], s["_asked"])
                elif not prompts.takes_message(seen[sid], s["agent"]):
                    # the command's own dialog: about none of the session's calls
                    found = prompts.build(sid, s["agent"], seen[sid])
                    if found is not None:
                        self._commanded[sid] = self._clock()     # read until it is answered
            old = self.prompts.get(sid)
            if found != old:
                if found is None:
                    del self.prompts[sid]
                    frames.append({"type": "prompt_gone", "session": sid, "id": old["id"]})
                else:
                    self.prompts[sid] = found
                    frames.append({"type": "prompt", "session": sid, **found})
            s["prompt"] = found["id"] if found else ""
        live = {s["id"] for s in sessions}
        for sid in [k for k in list(self._commanded) if k not in live]:
            self._commanded.pop(sid, None)
        for sid in [k for k in self.prompts if k not in live]:
            frames.append({"type": "prompt_gone", "session": sid, "id": self.prompts.pop(sid)["id"]})
        return frames, seen

    def _answer(self, backend: Any, pane: terminal.Pane,  # noqa: ANN401
                session: dict[str, Any], command: dict[str, Any]) -> None:
        """Pick an option of the dialog on the pane: only while the pane
        still shows the very dialog the phone answers (its id), read now."""
        screen = backend.screen(pane)
        found = prompts.build(session["id"], session["agent"], screen,
                              session.get("_calls") or [], session.get("_asked", ""))
        if found is None or found["id"] != command.get("prompt_id"):
            raise ValueError("the question changed — look again")
        choice = str(command.get("choice") or "")
        if choice == "submit":
            # the ticks as they are, sent: down from the cursor to the Submit
            # row under the options, then Enter
            menu = prompts.parse_screen(screen, session["agent"])
            if not found.get("submit") or menu is None:
                raise ValueError("this question has no Submit to press")
            # a key a write: a terminal app may read keys sent at once as one
            for key in ["down"] * (len(found["options"]) - menu["cursor"] + 1) + ["enter"]:
                backend.send_keys(pane, [key])
                self._sleep(0.05)
            return
        option = next((o for o in found["options"] if o["key"] == choice), None)
        if option is None or choice not in terminal.KEY_BYTES:
            raise ValueError("that is not one of the question's options")
        text = str(command.get("text") or "")
        if text and not option.get("text"):
            raise ValueError("that option takes no text")
        backend.send_keys(pane, [choice])
        if text:
            self._sleep(0.3)        # the option opens its text field first
            backend.send_text(pane, text)
            backend.send_keys(pane, ["enter"])

    # ── push: a session turned to ask its person something ───────────────────
    # (a turn that ended — `done` — pushes nothing: no category for it yet)
    _NOTICE = {"asks": ("session_waiting", "Waits for you"),
               "permission": ("session_permission", "Asks for permission"),
               "done": ("session_done", "Done"),
               "login": ("session_waiting", "Needs a login")}

    def _notify_turns(self, sessions: list[dict[str, Any]]) -> None:
        now = {s["id"]: s["status"] for s in sessions}
        before, self._statuses = self._statuses, now
        if before is None or self.plaintext:
            return       # the first look is not a change; the clear mode has no keys
        for s in sessions:
            status = s["status"]
            if status not in self._NOTICE or before.get(s["id"]) == status \
                    or s["profile"] is None:
                continue
            if status == "done" and before.get(s["id"]) != "working":
                continue                    # a task finished, not a start or an answered ask
            if not profiles.notify_now(s.get("_notify"), self._local_minutes()):
                continue                    # the profile's quiet hours
            self.notify(s, status)

    def _tell_login(self, sessions: list[dict[str, Any]]) -> None:
        """A session started a moment ago that stopped at Claude Code's
        sign-in before its first message (no transcript yet): its person
        hears it once. It used to sit there, shown done, its messages lost."""
        now = self._clock()
        if self.plaintext or now - self._login_looked < LOGIN_LOOK_S:
            return
        self._login_looked = now
        with self._lock:
            panes = dict(self.panes)
        live = {s["id"] for s in sessions}
        for sid in [k for k in self._login_seen if k not in live]:
            del self._login_seen[sid]
            self._login_told.discard(sid)
        for s in sessions:
            sid, pane = s["id"], panes.get(s["id"])
            if pane is None or s["agent"] != "claude-code" or s["profile"] is None \
                    or sid in self._login_told \
                    or now - self._login_seen.setdefault(sid, now) > LOGIN_WINDOW_S \
                    or (s["_transcript"] and os.path.exists(s["_transcript"])):
                continue
            try:
                screen = self._backend(pane).screen(pane)
            except terminal.TerminalError:
                continue
            if prompts.wants_login(screen, s["agent"]):
                self._login_told.add(sid)
                _say(f"{LOGIN_WORDS}: {s['title']}")
                self.notify(s, "login")

    def _wake_for_notes(self, sessions: list[dict[str, Any]]) -> None:
        """A session whose turn is over takes a pair's notes only at its next
        step, and none comes: the note waited ("waiting for the agent's next
        step") until the developer typed something. Asked of the plane every
        NOTES_WAKE_S for the sessions idle here, a new note starts a turn with
        these fixed words — never the note's text: the agent's own prompt hook
        gives it the notes, a guest's as outside text, as at any step."""
        now = self._clock()
        if now - self._notes_asked < NOTES_WAKE_S:
            return
        idle = {f"{s['agent']}-{host_slug()}-{s['session_id'][:8]}": s for s in sessions
                if s["status"] == "done" and s.get("controllable") and s.get("session_id")
                and s["agent"] in NOTE_WAKE_AGENTS}
        if not idle:
            return
        self._notes_asked = now
        try:
            got = self.http("POST", f"/v1/remote/hosts/{self.machine}/notes-waiting",
                            {"nodes": sorted(idle)})
        except Exception:  # noqa: BLE001 - a plane that cannot say waits for the next look
            return
        waiting = got.get("waiting") if isinstance(got, dict) else None
        for node, newest in (waiting or {}).items():
            s = idle.get(node)
            if s is None or not isinstance(newest, int) or self._woken.get(node, 0) >= newest:
                continue
            with self._lock:
                pane = self.panes.get(s["id"])
            if pane is None:
                continue
            backend = self._backend(pane)
            if not self._agent_runs(backend, pane):
                continue
            self._woken[node] = newest
            backend.send_text(pane, NOTE_WAKE_TEXT)
            backend.send_keys(pane, ["enter"])

    def notify(self, session: dict[str, Any], status: str) -> int:
        """Ask the plane to push to each paired device; what session it is
        goes sealed for that device alone (docs/push-v0.1.md)."""
        kind, words = self._NOTICE[status]
        tag = "s:" + hashlib.sha256(f"{self.machine}|{session['id']}".encode()).hexdigest()[:16]
        # the session as the phone's list names it (its topic: "Billing plan"),
        # not only its folder — three sessions in one repository read alike
        topic = str(session.get("topic") or "").strip()
        inner = {"title": f"{words} · {topic or session['title']}"[:80],
                 "body": " · ".join(x for x in ((session["title"] if topic else ""),
                                                session.get("profile"), session["agent"],
                                                session.get("last_tool")) if x)[:120],
                 "url": f"/#/sessions/{self.machine}/{quote(session['id'], safe='')}",
                 "tag": tag}
        sent = 0
        for device in self._paired().values():
            if device.person and device.person not in self._taking_part.get(session["id"], ()):
                continue        # a runner's session of someone else's: not their business
            # sealed as h2p, not h2d: the plane cannot pass a notice off as a feed frame
            sealed = e2e.seal(self._pair_key(device), e2e.H2P, self.machine, device.id,
                              self._counter.next(), inner)
            try:
                self.http("POST", f"/v1/remote/hosts/{self.machine}/notify", {
                    "device": device.id, "kind": kind, "tag": tag,
                    "sealed": {k: sealed[k] for k in ("n", "nonce", "ct")}})
                sent += 1
            except Exception as exc:  # noqa: BLE001 - a push is never worth stopping for
                _say(f"push to {devices_mod.printable(device.label) or device.id}: {exc}")
        return sent

    def _signed(self, sid: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A chat's events with who wrote them, where it is known: on a team
        runner. Whoever wrote in a session hears when it waits."""
        out = self.authors.sign(sid, events)
        people = {e["by"] for e in out if e.get("by")}
        if people:
            self._taking_part.setdefault(sid, set()).update(people)
        return out

    # ── who may see it ───────────────────────────────────────────────────────
    def _paired(self) -> dict[str, devices_mod.Device]:
        return {} if self.plaintext else self.devices.load()

    def _pair_key(self, device: devices_mod.Device) -> bytes:
        cache = (device.id, device.pub)
        key = self._keys.get(cache)
        if key is None:
            secret = e2e.shared_secret(self.host_key.private(), device.pub)
            key = self._keys[cache] = e2e.pair_key(secret, self.machine, device.id)
        return key

    def seal_for(self, device: devices_mod.Device, frame: dict[str, Any]) -> dict[str, Any]:
        return {"type": "sealed", "to": device.id,
                **e2e.seal(self._pair_key(device), e2e.H2D, self.machine, device.id,
                           self._counter.next(), frame)}

    def emit(self, frames: list[dict[str, Any]],
             only: devices_mod.Device | None = None) -> list[dict[str, Any]]:
        """Post frames: in the clear in dev mode, else sealed for each paired
        device (or ``only`` one); with none paired, no content at all.

        Sealed and posted a request at a time, each under the send lock: a
        command's answer (a session started, a message typed) goes out between
        two requests of a long history, not after all of it — and still in
        the order it was sealed, so the phone drops nothing as a replay."""
        # devices and sessions go in a request of their own, ahead of any chat
        parts: list[list[dict[str, Any]]] = [[], []]
        for f in frames:
            parts[f["type"] != "sessions"].append(f)
        if self.plaintext:
            try:
                with self._sending():
                    for part in parts:
                        if part:
                            self.post(part)
            except Exception:
                self._mark_stale()
                raise
            return parts[0] + parts[1]
        paired = self._paired()
        targets = [only] if only is not None else list(paired.values())
        state = (True, sorted((d.public() for d in paired.values()), key=lambda d: d["id"]))
        devices: dict[str, Any] | None = None
        with self._sending():
            if state != self._last_devices or time.monotonic() - self._devices_at > DEVICES_EVERY_S:
                devices = {"type": "devices", "sealed": True, "devices": state[1]}
                self._last_devices, self._devices_at = state, time.monotonic()
        sent: list[dict[str, Any]] = []
        try:
            for i, part in enumerate(parts):
                pairs = [(d, f) for d in targets for f in part]
                for k, chunk in enumerate(_chunks(pairs)):
                    if k:
                        self._step_aside()
                    with self._sending():
                        batch = [self.seal_for(d, f) for d, f in chunk]
                        if i == 0 and devices is not None:
                            batch.insert(0, devices)
                            devices = None
                        self.post(batch)
                    sent += batch
                if i == 0 and devices is not None:
                    with self._sending():
                        self.post([devices])
                    sent.append(devices)
                    devices = None
        except Exception:
            self._mark_stale()      # the next tick sends the whole picture again
            raise
        return sent

    @contextlib.contextmanager
    def _sending(self) -> Iterator[None]:
        """The send lock, counted while it is waited for (_step_aside)."""
        with self._wanting_lock:
            self._wanting += 1
        try:
            self._send_lock.acquire()
        finally:
            with self._wanting_lock:
                self._wanting -= 1
        try:
            yield
        finally:
            self._send_lock.release()

    def _step_aside(self, most_s: float = 2.0) -> None:
        """Between two requests of a long post: a post another thread waits
        to make (a command's answer) goes first — a lock is not a queue."""
        until = time.monotonic() + most_s
        while self._wanting > 0 and time.monotonic() < until:
            time.sleep(0.01)

    # ── what the owner typed ─────────────────────────────────────────────────
    def _backend(self, pane: terminal.Pane) -> Any:  # noqa: ANN401
        return next(b for b in self.backends if b.name == pane.backend)

    def handle(self, command: dict[str, Any]) -> dict[str, Any]:
        """Carry out one command; the result frame for the plane."""
        seq = command.get("seq", 0)
        try:
            more = self._do(command)
        except (terminal.TerminalError, ValueError, KeyError, StopIteration) as exc:
            # the phone says it in words: what the machine itself said is kept here
            _say(f"{str(command.get('type') or 'a command')[:32]} failed: {str(exc)[:500]}")
            return {"type": "result", "ref": seq, "ok": False, "error": str(exc)[:500]}
        return {"type": "result", "ref": seq, "ok": True, "error": None, **(more or {})}

    def _do(self, command: dict[str, Any]) -> dict[str, Any] | None:
        """Carry out one command; for a message with files, what was typed."""
        kind = command.get("type")
        if kind == "spawn":
            self._spawn(command)
            return
        if kind == "mcp_approve":
            self._mcp_approve(command)
            return
        if kind in ("sign_show", "sign"):
            raise ValueError("a request is signed only from a paired device, sealed")
        if kind == "policy_approve":
            from axor_wrap.agents.operator_keys import approve_policy
            from axor_wrap.agents.signed import org_root

            if not org_root():
                _say(f"the team's policy v{approve_policy(command.get('payload'))}: approved "
                     f"from a paired device")
                return
            # a paired device holds no operator key under the org root yet:
            # what widens the team's policy is taken only signed there (plan
            # O1); what narrows reaches the machine without anyone's approval
            raise ValueError("a paired device cannot approve the team's policy here: "
                             "widening it needs an operator's signature under the org root")
        if kind == "resume":
            self._resume(command)
            return
        if kind in ("rename", "delete"):
            self._rename_or_delete(kind, command)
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
        if kind == "upload":
            self.uploads.piece(sid, command)
            return None
        backend = self._backend(pane)
        if kind in ("text", "keys", "answer") and not self._agent_runs(backend, pane):
            # the agent died without a SessionEnd hook, or the pane id went to
            # another program: typing now would land in whatever runs there
            registry.end(session["agent"], session["session_id"])
            with self._lock:
                self.panes.pop(sid, None)
            raise ValueError("the agent no longer runs in that terminal — nothing was typed")
        if kind == "text":
            mid = f"{sid}/{command.get('mid')}" if command.get("mid") else ""
            if mid and mid in self._typed_ids:
                return {"again": True}
            self._ready_for_text(backend, pane, session)
            text = str(command.get("text") or "")
            files = command.get("files")
            if files:
                # the files' paths after the text: the agent reads them from there
                text = uploads_mod.typed(text, self.uploads.take(sid, files))
            backend.send_text(pane, text)
            if command.get("submit", True):
                if files:
                    # Claude Code reads a pasted picture's path into "[Image #N]"
                    # first: an Enter at once was lost, the message left unsent in
                    # its box until the next one went with it
                    self._sleep(FILES_SETTLE_S)
                backend.send_keys(pane, ["enter"])
                if text.startswith("/"):
                    self._commanded[sid] = self._clock()
            if mid:
                self._typed_ids[mid] = None
                while len(self._typed_ids) > TYPED_IDS_KEPT:
                    del self._typed_ids[next(iter(self._typed_ids))]
            # what the transcript will show, so the phone knows its message there
            return {"typed": text} if files else None
        elif kind == "keys":
            keys = [k for k in command.get("keys") or [] if k in terminal.KEY_BYTES]
            if not keys:
                raise ValueError("no keys this host knows")
            backend.send_keys(pane, keys)
            self._screen_now(sid, backend, pane)
        elif kind == "answer":
            self._answer(backend, pane, session, command)
        else:
            raise ValueError(f"unknown command {kind!r}")

    @staticmethod
    def _ready_for_text(backend: Any, pane: terminal.Pane,  # noqa: ANN401
                        session: dict[str, Any]) -> None:
        """Type only into the agent's message box: a message typed into its
        login, or into a dialog, was lost there while the phone showed it sent."""
        try:
            screen = backend.screen(pane)
        except terminal.TerminalError:
            return                      # not read: typed as before
        if prompts.wants_login(screen, session["agent"]):
            raise ValueError(f"{LOGIN_WORDS} — run /login in its terminal on that machine; "
                             "nothing was typed")
        if prompts.parse_screen(screen, session["agent"]) is not None \
                and not prompts.takes_message(screen, session["agent"]):
            raise ValueError("the agent shows a menu, not its message box — answer it on "
                             "its screen (Terminal); nothing was typed")

    def _rename_or_delete(self, kind: str, command: dict[str, Any]) -> None:
        """A name for a session (its record's, shown instead of its folder's),
        or an ended session taken off the list (its record goes; its agent's
        transcript stays, and "Continue in this folder" still finds it)."""
        sid = str(command.get("session") or "")
        rec = registry.load(sid, now=self._clock())
        if rec is None:
            raise ValueError("no such session on this machine")
        agent, session_id = str(rec["agent"]), str(rec.get("session_id") or "")
        if kind == "rename":
            name = " ".join(str(command.get("name") or "").split())
            if len(name) > NAME_MAX:
                raise ValueError(f"a session's name is at most {NAME_MAX} characters")
            if not registry.rename(agent, session_id, name):
                raise ValueError("the session's record could not be written")
            return
        if rec.get("status") != "ended":
            raise ValueError("the session still runs — end it in its terminal first")
        registry.forget(agent, session_id)
        with self._lock:
            self.sessions.pop(sid, None)
            self.panes.pop(sid, None)

    def _screen_now(self, sid: str, backend: Any, pane: terminal.Pane) -> None:  # noqa: ANN401
        """A watched screen, read and sent right after keys pressed on it: a
        round of every session took seconds, and paging the agent's view from
        the phone moved once in two."""
        with self._lock:
            if sid not in self.watching:
                return
        self._sleep(SCREEN_SETTLE_S)
        try:
            text = backend.screen(pane)
        except terminal.TerminalError:
            return
        if text != self.screens.get(sid):
            self.screens[sid] = text
            self.emit([{"type": "screen", "session": sid, "text": text}])

    @staticmethod
    def _agent_runs(backend: Any, pane: terminal.Pane) -> bool:  # noqa: ANN401
        """Whether the pane's foreground program is still the agent, as far
        as the terminal can tell; a shell there, or no answer, is a no."""
        check = getattr(backend, "foreground", None)
        if check is None:
            return False
        try:
            command = check(pane)
        except terminal.TerminalError:
            return False
        return bool(command) and not terminal.is_shell(command)

    def _spawn(self, command: dict[str, Any]) -> None:
        agent = command.get("agent")
        binary = AGENT_BINARIES.get(str(agent))
        if binary is None:
            raise ValueError(f"unknown agent {agent!r}")
        if command.get("account") not in (None, ""):
            # the account chosen in New session: its own folder, by id
            env = self._account_env(str(command["account"]), str(agent))
        else:
            prof = profiles.by_name(command.get("profile"), self._load_profiles())
            if prof is None:
                raise ValueError(f"no profile named {command.get('profile')!r} on this machine")
            env = self._profile_env(prof, str(agent))
        prompt = str(command.get("prompt") or "")
        if prompt.lstrip().startswith("-"):
            # it goes to the agent as an argument: no flags from the phone
            raise ValueError("a prompt may not start with '-' (it would be read as a flag)")
        argv = [binary] + ([prompt] if prompt else [])
        if agent == "qwen-code" and prompt:
            # Qwen Code runs a bare prompt once and exits; -i keeps it open
            argv = [binary, "-i", prompt]
        with self._lock:
            recent = list(self.recent)
        asked = command.get("terminal") if isinstance(command.get("terminal"), str) else None
        name = self.spawner.choose(asked, recent)
        if command.get("new_folder") not in (None, ""):
            # a folder by its name, made here as a tree run's new folder is:
            # no path comes from the phone
            from axor_wrap.agents.rules import team_repos
            from axor_wrap.folders import FolderError, new_folder

            if team_repos(providers.PLANE.policy()) is not None:
                # a new folder is no repository the team's list names: not made
                raise ValueError("a new folder is not among the repositories your team lets its "
                                 "coding agents work in — pick a folder the team allows")
            try:
                cwd = str(new_folder(command["new_folder"]))
            except FolderError as exc:
                raise ValueError(str(exc)) from None
        else:
            cwd = os.path.expanduser(str(command.get("cwd") or ""))
            if not self._isdir(cwd):
                raise ValueError(f"no such folder on this machine: {cwd}")
        self._open(name, str(agent), cwd, argv, env)

    def _account_env(self, account_id: str, agent: str) -> dict[str, str]:
        """A new agent's environment as the machine's account ``account_id``
        has it, when the team's policy allows its provider."""
        self._accounts = None           # one made a moment ago counts
        account = accounts_mod.by_id(account_id, agent, self.accounts())
        # a provider's key rides to the terminal still sealed: opened by
        # the process that becomes the agent, never in a command line
        env = providers.launch_env(account, self.machine, agent) \
            if account.get("provider") else accounts_mod.spawn_env(account, agent)
        if agent in ("claude-code", "qwen-code"):
            found = providers.of_account(account, agent) if account.get("provider") \
                else providers.of_env(env, agent)
            self._allowed(found)
        return env

    def _profile_env(self, prof: dict[str, Any], agent: str) -> dict[str, str]:
        """A new agent's environment as a profile has it, when the team's
        policy allows the provider it talks to."""
        env = dict(prof.get("env") or {})
        if agent in ("claude-code", "qwen-code"):
            self._allowed(providers.of_env(env, agent))
        return env

    @staticmethod
    def _allowed(found: tuple[str, str] | None) -> None:
        """The provider it would talk to, as the team's policy allows it."""
        why = providers.refusal(providers.PLANE.policy(), *found) if found else None
        if why:
            raise ValueError(f"{why} — pick another account")

    def _open(self, name: str, agent: str, cwd: str, argv: list[str],
              env: dict[str, str]) -> terminal.Pane | None:
        """Start ``argv`` in a new pane of terminal ``name``, in ``cwd``."""
        if accounts_mod.is_home_or_root(cwd):
            raise ValueError(f"{cwd} is not a project folder: pick a project folder — "
                             "Claude Code asks again for the home folder every time")
        from axor_wrap.agents.repo import repo_identity
        from axor_wrap.agents.rules import repo_refusal

        why = repo_refusal(providers.PLANE.policy(), *repo_identity(cwd))
        if why:
            raise ValueError(f"{why} — pick another folder")
        if agent == "qwen-code" and providers.OPENAI_URL in env:
            # a provider account: its OpenAI-compatible endpoint, whatever
            # sign-in the person's own Qwen Code settings chose
            argv = [argv[0], "--auth-type", "openai", *argv[1:]]
        from axor_wrap.agents.sidecar import ENV_EVAL_TRIAL

        env = dict(env)
        from axor_wrap.agents.hooks_on import kept
        from axor_wrap.remote.session import real_binary

        # no file in the folder switches the axor hooks off
        args, extra = kept(agent, argv[1:], {**os.environ, **env},
                           program=cli_argv([real_binary(argv[0]) or argv[0]]), session=True)
        argv = [argv[0], *args]
        env.update(extra)
        # the folder picked on the phone is its owner's "Yes, I trust this folder"
        accounts_mod.trust_folder(agent, cwd, env)
        if os.environ.get(ENV_EVAL_TRIAL):
            # a skill eval runs in this process (axor-wrap daemon): a session
            # opened meanwhile is real work, and reports to the plane
            env[ENV_EVAL_TRIAL] = "0"
        with self._lock:
            panes = list(self.panes.values())
        return self.spawner.spawn(name, agent, cwd, argv, env, panes)

    def _resume(self, command: dict[str, Any]) -> None:
        """Continue a session that ended, or that runs nowhere Axor can type,
        in a new pane: its agent's own resume (same session id, same
        transcript), in its folder, with its account. Never while its agent
        still runs in its pane: two agents would write one history. One
        Axor has no record of is named by agent, id, folder and account."""
        if command.get("session") in (None, ""):
            self._resume_found(command)
            return
        sid = str(command.get("session") or "")
        rec = registry.load(sid, now=self._clock())
        if rec is None:
            raise ValueError("this machine no longer has that session — start a new one "
                             "with New session")
        agent, session_id = str(rec.get("agent") or ""), str(rec.get("session_id") or "")
        moved = str(rec.get("resume_id") or "")
        if moved:
            # it went on in another conversation (_holder): that one resumes,
            # from its own record when Axor has one
            if registry.load(registry.record_id(agent, moved), now=self._clock()) is not None:
                self._resume({"session": registry.record_id(agent, moved)})
                return
            session_id = moved
        binary = AGENT_BINARIES.get(agent)
        if binary is None or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("this session cannot be resumed from here")
        with self._lock:
            pane = self.panes.get(sid)
            busy = self._clock() - self._resuming.get(sid, -RESUME_WAIT_S) < RESUME_WAIT_S
        if pane is not None and self._agent_runs(self._backend(pane), pane):
            raise ValueError(f"it still runs in its {pane.backend} pane on this machine — "
                             "type into it from its screen")
        if rec.get("status") in ("working", "asks", "permission") and pane is None:
            raise ValueError("it still runs in a terminal on this machine that Axor cannot "
                             "type into — close it there first, then resume")
        if busy:
            raise ValueError("it is being resumed already — its pane opens in a moment")
        # its agent still runs, in a pane that did not answer (a WezTerm a
        # moment too slow) whatever its status says: its own process, or
        # <config>/projects/<folder>/<id>.jsonl's running-session files
        transcript = str(rec.get("transcript_path") or "")
        if (rec.get("status") != "ended" and _agent_runs(rec.get("terminal") or {})) \
                or (agent == "claude-code" and transcript
                    and session_id in past.claude_running(Path(transcript).parents[2])):
            raise ValueError("it still runs in a terminal on this machine — type into it "
                             "there, or close it there first, then resume")
        ins = rec.get("profile_inputs") or {}
        prof = profiles.resolve(agent, ins, self._load_profiles())
        if prof is None:
            raise ValueError("its profile is not recognized on this machine, so it is not "
                             "resumed from here")
        self._accounts = None
        account_id = accounts_mod.of_session(agent, ins, self.accounts())
        # its account (a provider's key opened as New session does), else its
        # profile's environment, in the folder its hooks saw
        env = self._account_env(account_id, agent) if account_id \
            else {**accounts_mod.folder_env(agent, ins), **self._profile_env(prof, agent)}
        # where it started: the folder its agent keeps the conversation under
        # (the record's is the last one its hooks saw, wherever it went since)
        cwd = (past.claude_started_in(transcript) if agent == "claude-code" else "") \
            or str(rec.get("cwd") or "")
        if not cwd or not self._isdir(cwd):
            raise ValueError(f"its folder is gone from this machine: {cwd or 'none'}")
        argv = [binary, "resume", session_id] if agent == "codex" \
            else [binary, "--resume", session_id]
        anchors = rec.get("terminal") or {}
        # the terminal it ran in, when that can open a pane again; else as New session picks
        old = next((p for b in self.backends if b.name != "kitty"
                    for p in [b.detect(anchors)] if p is not None), None)
        with self._lock:
            recent = [(old, anchors), *self.recent]
        name = self.spawner.choose(None, recent)
        opened = self._open(name, agent, cwd, argv, env)
        with self._lock:
            self._resuming[sid] = self._clock()
        anchors = terminal.anchors_of(opened) if opened else None
        if moved:
            # the conversation's own record from now on: this one's row gives way to it
            registry.adopt(agent, session_id, cwd=cwd, transcript_path=str(
                rec.get("transcript_path") or ""), anchors=anchors, inputs=ins,
                now=self._clock())
        else:
            registry.reopen(agent, session_id, anchors)

    def _found_where(self, command: dict[str, Any]) -> tuple[str, str, Path, dict[str, str],
                                                             dict[str, str]]:
        """A folder's history as New session names it (agent, folder,
        account): the agent, the folder, where the agent keeps its history,
        the environment its sessions start with and what the hooks will see
        of it. Refused as New session is: an account the team's policy
        turned off, a profile not recognized here."""
        agent = str(command.get("agent") or "")
        if agent not in AGENT_BINARIES:
            raise ValueError(f"unknown agent {agent!r}")
        folder = os.path.expanduser(str(command.get("folder") or ""))
        if not folder or not self._isdir(folder):
            raise ValueError(f"no such folder on this machine: {folder or 'none'}")
        if command.get("account") not in (None, ""):
            self._accounts = None
            account = accounts_mod.by_id(str(command["account"]), agent, self.accounts())
            env = self._account_env(account["id"], agent)
        else:
            account, env = None, self._profile_env({}, agent)
        ins = profiles.inputs({**accounts_mod.own_environ(), **env})
        if profiles.resolve(agent, ins, self._load_profiles()) is None:
            raise ValueError("this account's profile is not recognized on this machine, so its "
                             "sessions are not listed or resumed from here")
        return agent, folder, past.base_of(agent, account), env, ins

    def _folder_sessions(self, command: dict[str, Any]) -> dict[str, Any]:
        """The folder's earlier sessions of the agent, from its own history
        (any age, ones Axor never saw too), newest first: titles, never what
        was said. One running now is said so (``running``), and ``session``
        names its row when Axor lists it, to open it instead."""
        agent, folder, base, _, _ = self._found_where(command)
        running = past.claude_running(base) if agent == "claude-code" else set()
        with self._lock:
            known = dict(self.sessions)
        # a row by the id its agent resumes it by: a session that went on in
        # another conversation (_holder) is that conversation's row
        rows = {(r["agent"], r["session_id"]): r for r in known.values()}
        out = []
        for s in past.sessions(agent, folder, base):
            row = rows.get((agent, s["session_id"]))
            live = row is not None and row.get("status") != "ended" and (
                row.get("controllable") or row.get("status") in ("working", "asks", "permission"))
            out.append({**{k: v for k, v in s.items() if not k.startswith("_")},
                        "running": bool(live) or s["session_id"] in running,
                        "session": row["id"] if row is not None else None})
        return {"sessions": out}

    def _resume_found(self, command: dict[str, Any]) -> None:
        """Resume one of a folder's earlier sessions (``folder_sessions``):
        Axor's own record when it has one; else the record is made as its
        pane opens, so its row shows and turns live like any other."""
        agent = str(command.get("agent") or "")
        session_id = str(command.get("session_id") or "")
        if agent not in AGENT_BINARIES or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("this session cannot be resumed from here")
        rid = registry.record_id(agent, session_id)
        if registry.load(rid, now=self._clock()) is not None:
            self._resume({"session": rid})
            return
        agent, folder, base, env, ins = self._found_where(command)
        found = past.find(agent, folder, base, session_id)
        if found is None:
            raise ValueError("this folder has no such session of that account on this machine")
        if agent == "claude-code" and session_id in past.claude_running(base):
            raise ValueError("it still runs in a terminal on this machine — close it there "
                             "first, then resume")
        with self._lock:
            busy = self._clock() - self._resuming.get(rid, -RESUME_WAIT_S) < RESUME_WAIT_S
        if busy:
            raise ValueError("it is being resumed already — its pane opens in a moment")
        binary = AGENT_BINARIES[agent]
        argv = [binary, "resume", session_id] if agent == "codex" \
            else [binary, "--resume", session_id]
        asked = command.get("terminal") if isinstance(command.get("terminal"), str) else None
        with self._lock:
            recent = list(self.recent)
        opened = self._open(self.spawner.choose(asked, recent), agent, folder, argv, env)
        with self._lock:
            self._resuming[rid] = self._clock()
        registry.adopt(agent, session_id, cwd=folder, transcript_path=found["_path"],
                       anchors=terminal.anchors_of(opened) if opened else None, inputs=ins,
                       now=self._clock())

    def poll_inbox(self) -> list[dict[str, Any]]:
        got = self.http("GET", f"/v1/remote/hosts/{self.machine}/inbox"
                               f"?after={self.inbox_after}&wait={INBOX_WAIT_S}", None)
        results: list[dict[str, Any]] = []
        for command in got.get("commands") or []:
            if command.get("type") == "sealed":
                results += self._sealed_command(command)
            elif command.get("type") == "people":
                # someone's device was added (a team runner): its answer names it
                self.heartbeat()
            elif self.plaintext:
                results.append(self.handle(command))
            # else: a clear command while encrypting — the plane should not
            # have relayed it; it is not carried out
        self._note_boot(got)
        self.inbox_after = int(got.get("next") or 0)
        if results and self.plaintext:
            self.post(results)
        return results

    def _sealed_command(self, envelope: dict[str, Any]) -> list[dict[str, Any]]:
        """Open a paired device's command, check its counter and its rights,
        carry it out; what goes back is sealed for that device alone."""
        paired = self._paired()
        device = paired.get(str(envelope.get("from") or ""))
        if device is None:
            return []                       # revoked or never paired: no answer
        try:
            command = e2e.open_sealed(self._pair_key(device), e2e.D2H, self.machine,
                                      device.id, envelope)
        except e2e.E2EError as exc:
            _say(f"dropped a frame from {devices_mod.printable(device.label) or device.id}: {exc}")
            return []
        if not self.devices.accept_counter(device.id, int(envelope["n"])):
            _say(f"dropped a replayed frame from {devices_mod.printable(device.label) or device.id}")
            return []
        seq = envelope.get("seq", 0)
        # `seq` is the plane's and outside the seal; the device's own id for
        # the command comes back inside it, so a result cannot be re-pointed
        cid = command.get("id")
        echo = {"id": cid} if isinstance(cid, str) and len(cid) <= 64 else {}
        kind = str(command.get("type") or "")
        if kind == "rights":
            # any paired device may ask, of itself or another: it only lowers
            return self.emit([{**self._rights(command, seq), **echo}], only=device)
        if not device.may(kind):
            frames = [{"type": "result", "ref": seq, **echo, "ok": False,
                       "error": f"this device may not {kind} here — for full rights, pair it "
                                "again: on the laptop, open Sessions and press Pair a phone"}]
            return self.emit(frames, only=device)
        if kind == "sync":
            self._last_devices = None
            frames = [{"type": "sessions", "terminals": self.terminals(),
                       "sessions": [{k: v for k, v in s.items() if not k.startswith("_")}
                                    for s in self.snapshot()], "folders": self.start_folders},
                      *[{"type": "prompt", "session": sid, **p} for sid, p in list(self.prompts.items())],
                      {"type": "result", "ref": seq, **echo, "ok": True, "error": None}]
        elif kind == "history":
            # the chat answering it names the command too: the phone tells it
            # from the tick's chat frames, which it holds until the answer is in
            frames = [{**f, **echo} if f["type"] == "chat" else f
                      for f in self._history(str(command.get("session") or ""),
                                             command.get("after"))]
            frames.append({"type": "result", "ref": seq, **echo, "ok": True, "error": None})
        elif kind == "image":
            try:
                got = {"ok": True, "error": None, **self._image(command)}
            except ValueError as exc:
                got = {"ok": False, "error": str(exc)[:500]}
            frames = [{"type": "result", "ref": seq, **echo, **got}]
        elif kind == "file":
            try:
                got = {"ok": True, "error": None, **self._file(command)}
            except ValueError as exc:
                got = {"ok": False, "error": str(exc)[:500]}
            frames = [{"type": "result", "ref": seq, **echo, **got}]
        elif kind == "folder_sessions":
            try:
                found = {"ok": True, "error": None, **self._folder_sessions(command)}
            except ValueError as exc:
                found = {"ok": False, "error": str(exc)[:500], "sessions": []}
            frames = [{"type": "folder_sessions", **echo, "agent": command.get("agent"),
                       "folder": command.get("folder"), **found}]
        elif kind in GOVERN_KINDS:
            return self._govern(command, envelope, device, seq, echo)
        elif kind in ("sign_show", "sign"):
            # a few round trips to the plane: never on this thread, which types
            # into the sessions; the answer goes out when it is done
            def job() -> None:
                try:
                    got = {"ok": True, "error": None, **self._sign(command)}
                except ValueError as exc:
                    got = {"ok": False, "error": str(exc)[:500]}
                self.emit([{"type": "result", "ref": seq, **echo, **got}], only=device)

            threading.Thread(target=job, name="axor-sign", daemon=True).start()
            return []
        elif kind in GIT_KINDS:
            # git and gh can take a while (a push): never on this thread, which
            # types into the sessions; the answer goes out when they are done
            sid = str(command.get("session") or "")
            if kind != "changes":
                with self._lock:
                    busy = sid in self._git_busy
                    self._git_busy.add(sid)
                if busy:
                    return self.emit([{"type": "act", "act": kind, "session": sid, **echo,
                                       "ok": False, "text": "still working on the last one — "
                                                            "wait for its answer"}], only=device)
            threading.Thread(target=self._git_job, args=(kind, command, device, echo),
                             name=f"axor-git-{kind}", daemon=True).start()
            return []
        else:
            if device.person and kind in ("text", "spawn"):
                # before it is typed: the next look at the transcript may have it
                self.authors.wrote(str(command.get("session") or "") if kind == "text" else "",
                                   str(command.get("text" if kind == "text" else "prompt") or ""),
                                   device.person)
            frames = [{**self.handle({**command, "seq": seq}), **echo}]
            if device.person and frames[0].get("typed"):     # with its files' paths
                self.authors.wrote(str(command.get("session") or ""), frames[0]["typed"],
                                   device.person)
        return self.emit(frames, only=device)

    def _govern(self, command: dict[str, Any], envelope: dict[str, Any],
                device: devices_mod.Device, seq: int,
                echo: dict[str, Any]) -> list[dict[str, Any]]:
        """Allow once, pause / resume / stop, a calls limit — from a device
        paired here with control: the sealed frame itself goes to the session's
        sidecar, which opens it with this laptop's key and checks it again (so
        nothing else on this machine can speak for the device there), and
        carries it out as an operator's command. The outcome goes to the plane
        (never what the call was: that stays sealed), then the answer to the
        device."""
        from axor_wrap.agents import client

        label = devices_mod.printable(device.label)[:60] or device.id
        rec = registry.load(str(command.get("session") or ""), now=self._clock())
        if rec is None:
            got: dict[str, Any] = {"ok": False, "error": "no such session on this machine"}
        else:
            try:
                got = client.device(str(rec.get("cwd") or ""), {
                    "machine": self.machine,
                    "sealed": {k: envelope.get(k) for k in ("from", "n", "nonce", "ct")}})
            except (OSError, ValueError):
                got = {"ok": False, "error": "Axor does not run for this session on the laptop "
                                             "— its agent made no call through Axor yet"}
        ok = got.get("ok") is True
        node, act = got.get("node_id"), got.get("act")
        if ok and isinstance(node, str) and isinstance(act, str):
            frame = {"type": "control", "act": act, "node": node, "device": device.id,
                     "label": label, **({"ask": got["ask"]} if "ask" in got else {}),
                     **({"cap": got.get("cap")} if act in ("cap", "uncap") else {})}
            try:
                with self._sending():
                    self.post([frame])
            except Exception as exc:  # noqa: BLE001 - done on the laptop; its record is said
                _say(f"the plane's record of {act}: {exc}")
        _say(f"{act or command.get('type')} from {label}: "
             + ("done" if ok else str(got.get("error"))))
        # after the plane's record: the phone that reads the plane on its
        # answer finds it there
        return self.emit([{"type": "result", "ref": seq, **echo, "ok": ok,
                           "error": None if ok else str(got.get("error") or "refused")[:500]}],
                         only=device)

    def _git_job(self, kind: str, command: dict[str, Any], device: devices_mod.Device,
                 echo: dict[str, Any]) -> None:
        try:
            self._git(kind, command, device, echo)
        except Exception as exc:  # noqa: BLE001 - a worker thread: said, never raised
            # the phone waits for an answer: it gets the failure, not silence
            _say(f"{kind}: {type(exc).__name__}: {exc}")
            sid = str(command.get("session") or "")
            text = f"{kind} failed on the laptop: {type(exc).__name__}: {exc}"[:500]
            frame = ({"type": "changes", "session": sid, **echo, "ok": False, "error": text}
                     if kind == "changes" else
                     {"type": "act", "act": kind, "session": sid, **echo, "ok": False,
                      "text": text})
            try:
                self.emit([frame], only=device)
            except Exception as again:  # noqa: BLE001 - the plane is out of reach: said
                _say(f"{kind}: the answer could not be sent either: {again}")
        finally:
            if kind != "changes":
                with self._lock:
                    self._git_busy.discard(str(command.get("session") or ""))

    def _git(self, kind: str, command: dict[str, Any], device: devices_mod.Device,
             echo: dict[str, Any]) -> list[dict[str, Any]]:
        """The session's changes (its folder's git), for the device that asked;
        a commit or a pull request also goes into the session's chat on every
        paired device, and its name and outcome — never its content — to the
        plane's audit log."""
        sid = str(command.get("session") or "")
        with self._lock:
            session = self.sessions.get(sid)
        if session is None or session["profile"] is None:
            # an unrecognised profile's session passes no content, its diff neither
            error = "this session's changes are not shown here"
            if kind == "changes":
                return self.emit([{"type": "changes", "session": sid, **echo, "ok": False,
                                   "error": error}], only=device)
            return self.emit([{"type": "act", "act": kind, "session": sid, **echo, "ok": False,
                               "text": error}], only=device)
        cwd = session.get("cwd") or ""
        # where its agent worked, wherever that is: another repository's
        # changes show too, and an act may name one of them (``repo``)
        with self._lock:
            reader = self._folders.setdefault(sid, transcript_mod.Folders())
        folders = reader.read(str(session.get("_transcript") or "")) \
            if session.get("_transcript") else []
        if kind == "changes":
            try:
                found = {"ok": True, "error": None, **changes_mod.collect(cwd, folders)}
            except changes_mod.GitError as exc:
                found = {"ok": False, "error": str(exc)}
            return self.emit([{"type": "changes", "session": sid, **echo, **found}], only=device)
        try:
            wanted = command.get("repo")
            cwd = changes_mod.repo_for(cwd, folders, wanted if isinstance(wanted, str) else None)
            if kind == "commit":
                paths = command.get("paths")
                done = changes_mod.commit(cwd, command.get("message") or "",
                                          paths if paths not in (None, []) else None)
            elif kind == "git_identity":
                done = changes_mod.git_identity(cwd, command.get("name") or "",
                                                command.get("email") or "")
            elif kind == "branch":
                done = changes_mod.branch(cwd, command.get("name") or "")
            elif kind == "pull":
                done = changes_mod.pull(cwd)
            else:
                done = changes_mod.pr(cwd, command.get("title") or "", command.get("body") or "")
            ok = True
        except changes_mod.GitError as exc:
            ok, done = False, exc.frame()
        sent = self.emit([{"type": "act", "act": kind, "session": sid, **echo, "ok": ok, **done}],
                         only=device)
        who = devices_mod.printable(device.label) or device.id
        what = GIT_KINDS[kind]
        sent += self.emit([{"type": "chat", "session": sid, "events": [{
            "id": f"axor-{kind}-{time.time_ns()}", "role": "tool", "tool": "git",
            "text": f"{what} from {who}: {done['text']}" if ok
            else f"{what} from {who} refused: {done['text']}",
            "is_error": not ok, "ts": _iso(time.time())}]}])
        try:
            with self._sending():
                self.post([{"type": "audit", "act": kind, "ok": ok, "device": device.id}])
        except Exception as exc:  # noqa: BLE001 - the act is done; its record is said, not fatal
            _say(f"audit of {kind}: {exc}")
        return sent

    def _rights(self, command: dict[str, Any], seq: int) -> dict[str, Any]:
        target = str(command.get("device") or "")
        allow_spawn = command.get("allow_spawn", False)
        try:
            if not isinstance(allow_spawn, bool):
                raise ValueError("allow_spawn is true or false")
            self.devices.lower(target, str(command.get("rights") or ""), allow_spawn)
        except KeyError:
            error = f"no device {devices_mod.printable(target)[:64]!r} is paired here"
        except (ValueError, PermissionError) as exc:
            error = str(exc)
        else:
            _say(f"rights of {devices_mod.printable(target)} lowered from a paired device: "
                 f"{command.get('rights')}")
            return {"type": "result", "ref": seq, "ok": True, "error": None}
        return {"type": "result", "ref": seq, "ok": False, "error": error}

    def _image(self, command: dict[str, Any]) -> dict[str, Any]:
        """A picture of a session's chat, a piece at a time: one the person
        pasted into its agent (``event``, the transcript's), or a file sent
        with a message (``path``, under its uploads folder). Its bytes from
        ``offset``, at most IMAGE_PIECE, with its type and whole size."""
        import base64

        sid = str(command.get("session") or "")
        with self._lock:
            session = self.sessions.get(sid)
        if session is None or session["profile"] is None:
            raise ValueError("no such session on this machine")
        event, path = str(command.get("event") or ""), str(command.get("path") or "")
        key = f"{sid}|{event or path}"
        got = self._images.get(key)
        if got is None:
            if event:
                got = transcript_mod.claude_image(str(session.get("_transcript") or ""), event) \
                    if session["agent"] == "claude-code" else None
            elif path:
                got = uploads_mod.image(path)
            if got is None:
                raise ValueError("that picture is not on this machine any more")
            if len(got[1]) > IMAGE_MAX:
                raise ValueError("that picture is too large to show here")
            self._images[key] = got
            while len(self._images) > IMAGES_KEPT:
                self._images.pop(next(iter(self._images)))
        kind, data = got
        offset = command.get("offset") or 0
        if not isinstance(offset, int) or not 0 <= offset <= len(data):
            raise ValueError("no such piece of that picture")
        return {"image": {"type": kind, "size": len(data),
                          "data": base64.b64encode(data[offset:offset + IMAGE_PIECE]).decode()}}

    def _file(self, command: dict[str, Any]) -> dict[str, Any]:
        """A file of a session's folder for the phone to keep, a piece at a
        time like a picture: ``path`` as the chat names it, relative to the
        folder or in it. Not one outside the folder, nor a secret's; at most
        IMAGE_MAX. Its name, type and whole size, and its bytes from ``offset``."""
        import base64
        import mimetypes

        sid = str(command.get("session") or "")
        with self._lock:
            session = self.sessions.get(sid)
        if session is None or session["profile"] is None:
            raise ValueError("no such session on this machine")
        cwd, path = str(session.get("cwd") or ""), str(command.get("path") or "").strip()
        if not cwd or not path:
            raise ValueError("no such file in this session's folder")
        try:
            folder = Path(cwd).resolve()
            p = (folder / Path(path).expanduser()).resolve()
        except (OSError, ValueError, RuntimeError):
            raise ValueError("only a file in this session's folder can be downloaded") from None
        if not p.is_relative_to(folder) and not self._sent(session, p):
            # outside it: only one the agent sent its person (SendUserFile)
            raise ValueError("only a file in this session's folder, or one its agent sent "
                             "you, can be downloaded")
        from axor_wrap.agents import rules
        if rules._secret_path(rules._slash(str(p))) or rules.DOTENV.search(p.name):
            raise ValueError("that file holds secrets: it stays on the laptop")
        key = f"{sid}|{p}"
        got = self._files.get(key)
        if got is None or not command.get("offset"):
            if not p.is_file():
                raise ValueError("no such file in this session's folder")
            try:
                if p.stat().st_size > IMAGE_MAX:
                    raise ValueError("that file is too large to download here")
                got = (mimetypes.guess_type(p.name)[0] or "application/octet-stream", p.read_bytes())
            except OSError:
                raise ValueError("that file could not be read") from None
            self._files[key] = got
            while len(self._files) > IMAGES_KEPT:
                self._files.pop(next(iter(self._files)))
        kind, data = got
        offset = command.get("offset") or 0
        if not isinstance(offset, int) or not 0 <= offset <= len(data):
            raise ValueError("no such piece of that file")
        return {"file": {"name": p.name, "type": kind, "size": len(data),
                         "data": base64.b64encode(data[offset:offset + IMAGE_PIECE]).decode()}}

    @staticmethod
    def _sent(session: dict[str, Any], p: Path) -> bool:
        """Whether the session's agent sent its person the file ``p``."""
        def same(x: str) -> str:
            return os.path.normcase(os.path.normpath(x))

        transcript = str(session.get("_transcript") or "")
        if not transcript:
            return False
        for f in transcript_mod.sent_files(transcript):
            try:
                if same(str(Path(f).expanduser().resolve())) == same(str(p)):
                    return True
            except (OSError, ValueError, RuntimeError):
                continue
        return False

    def _history(self, sid: str, after: Any = None) -> list[dict[str, Any]]:  # noqa: ANN401
        """The chat after the phone's cursor (what it has cached), read from
        there; with none, or one that no longer fits the transcript, the
        newest events from its tail, with reset."""
        with self._lock:
            session = self.sessions.get(sid)
            pane = self.panes.get(sid)
        if session is None or session["profile"] is None:
            return []
        out: list[dict[str, Any]] = []
        # always a chat frame, empty when there is no transcript yet: it is
        # how the phone knows the history it asked for has come
        path = session.get("_transcript") or ""
        if not path:
            out.append({"type": "chat", "session": sid, "events": [], "reset": True,
                        "cursor": None})
        else:
            reader = Reader.after(path, session["agent"], after) if after else None
            reset = reader is None
            if reader is None:
                reader = Reader(path, session["agent"])
            events = reader.read()
            fit = self._signed(sid, _fit(events))
            out.append({"type": "chat", "session": sid, "events": fit,
                        "reset": reset or len(fit) < len(events), "cursor": reader.cursor()})
        if pane is not None:
            try:
                out.append({"type": "screen", "session": sid,
                            "text": self._backend(pane).screen(pane)})
            except terminal.TerminalError:
                pass
        return out

    # ── the MCP gates (axor_wrap.mcp_gate) ───────────────────────────────────
    def _sign(self, command: dict[str, Any]) -> dict[str, Any]:
        """A swarm's signing request, from the owner's paired phone: shown in
        this laptop's own words (sign_show: the words and their digest), then
        signed here with this laptop's keys only if the phone said yes to
        exactly those words (sign). The phone holds no key; the laptop signs."""
        from axor_wrap import keys as kk
        from axor_wrap.worker import WorkerError

        swarm, rid = str(command.get("swarm") or ""), str(command.get("request") or "")
        wanted, decline = str(command.get("digest") or ""), command.get("decline") is True
        from axor_wrap import neighbours as nb

        how = {k: command.get(k) for k in ("agents", "runtimes", "model")}

        def ask(lines: list[str]) -> bool:
            if decline:
                return False
            if kk.digest(lines) != wanted:
                raise kk.Unanswered("what is asked changed since you looked — look again")
            return True

        said = ""
        try:
            if command.get("type") == "sign_show":
                lines = nb.shown(self.http, rid, how) if swarm == nb.ASKS else kk.show_request(self.http, kk.load(), swarm, rid)
                return {"lines": lines, "digest": kk.digest(lines)}
            if swarm == nb.ASKS:
                said = nb.sign(self.http, rid, ask, how) or ""
                signed = bool(said)
            else:
                with kk.SIGNING:
                    signed = kk.sign_request(self.http, kk.load(), swarm, rid, ask)
        except (SystemExit, kk.Unanswered, WorkerError) as exc:
            raise ValueError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - a request that does not hold: said, not raised
            raise ValueError(f"this request does not hold: {type(exc).__name__}: {exc}") from None
        _say(f"swarm {swarm}: request {rid} {'signed' if signed else 'declined'} from a phone")
        return {"signed": signed, **({"said": said} if said else {})}

    def _mcp_approve(self, command: dict[str, Any]) -> None:
        """The developer approved a server's changed tools, as the plane showed
        them (its hash): the gates read the pin store and let them through."""
        server, wanted = str(command.get("server") or ""), str(command.get("hash") or "")
        got = mcp_pins.approve(server, wanted)
        if got == "changed":
            raise ValueError("this server's tools changed again — look at the new change")
        if got == "unknown":
            raise ValueError(f"no MCP server {server[:200]!r} ran through Axor on this laptop")
        _say(f"MCP server {server}: its tools approved ({wanted[:12]})")

    def mcp_round(self) -> None:
        """Post the gates' snapshots (each kept until the plane takes it) and
        read the team's mode for a changed tool, each at its own pace."""
        now = self._clock()
        if self._mcp_outbox_at is None or now - self._mcp_outbox_at >= MCP_OUTBOX_S:
            self._mcp_outbox_at = now
            self.post_mcp_snapshots()
        if self._mcp_settings_at is None or now - self._mcp_settings_at >= MCP_SETTINGS_S:
            self._mcp_settings_at = now
            self.gate_mcp_servers()
            try:
                got = self.http("GET", "/v1/mcp/settings", None)
            except Exception:  # noqa: BLE001 - a plane without it: the mode stays as it is
                return
            mcp_pins.set_mode(str((got or {}).get("changed_tools") or ""))

    def gate_mcp_servers(self) -> None:
        """Claude Code's stdio MCP servers behind the gate, in its own config
        and each other account's: an update or a server added later is gated
        without running connect again. A gated config is left as it is."""
        from axor_wrap import mcp_gate
        from axor_wrap.remote import accounts

        try:
            others = [Path(a["dir"]) for a in accounts.detect()
                      if a["agent"] == "claude-code" and not a["standard"]]
        except Exception:  # noqa: BLE001 - the default config is still gated
            others = []
        for folder in [None, *others]:
            try:
                for where, name, what in mcp_gate.install(folder):
                    if what == "gated":
                        _say(f"MCP server {name} ({where}): now through the gate")
            except (OSError, ValueError) as exc:
                _say(f"MCP servers not gated in {mcp_gate.claude_json(folder)}: {exc}")

    def post_mcp_snapshots(self) -> None:
        for path in sorted(mcp_pins.outbox_dir().glob("*.json")):
            try:
                raw = path.read_bytes()
                snap = json.loads(raw)
            except (OSError, ValueError):
                continue
            try:
                self.http("POST", "/v1/mcp/snapshots",
                          {**snap, "node": f"mcp-gate.{self.machine}"})
            except Exception as exc:  # noqa: BLE001 - kept, sent again next round
                if getattr(exc, "status", None) not in (400, 413, 422):
                    _say(f"MCP snapshot of {snap.get('server')}: {exc}")
                    continue
                # the plane will never take this one: said once, not sent again
                _say(f"MCP snapshot of {snap.get('server')} refused: {exc}")
            try:
                # a gate may have written a newer one meanwhile: that one stays
                if path.read_bytes() == raw:
                    path.unlink()
            except OSError:
                pass

    # ── the loop ─────────────────────────────────────────────────────────────
    def run(self, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        _say(f"machine {self.machine}: watching {registry.sessions_dir()}; terminals: "
             f"{', '.join(b.name for b in self.backends) or 'none (read-only)'}")
        if self._load_profiles() is None:
            _say(f"no {profiles.config_path()} — every session is profile 'default'")
        if self.plaintext:
            _say("WARNING: plaintext mode (\"plaintext\": true in host.json) — no encryption, "
                 "and every command the plane relays is carried out with no device's rights "
                 "checked. A development mode only: never on a machine you care about.")
        # each on its own: a plane slow to answer one does not hold the others
        for loop in (self._inbox_loop, self._chat_loop, self._beat_loop):
            threading.Thread(target=loop, args=(stop,), daemon=True).start()
        backoff = 1.0
        while not stop.is_set():
            t0 = time.monotonic()
            try:
                self.tick()
                if time.monotonic() - t0 >= SLOW_ROUND_S:
                    _say(f"slow round: sessions {time.monotonic() - t0:.1f}s")
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - keep running, say why
                _say(f"plane: {exc}")
                stop.wait(backoff)
                backoff = min(backoff * 2, RETRY_MAX_S)
                continue
            stop.wait(TICK_S)

    def _beat_loop(self, stop: threading.Event) -> None:
        """The heartbeat and the MCP gates' round."""
        beat: float | None = None
        while not stop.is_set():
            if beat is None or self._clock() - beat >= HEARTBEAT_S:
                try:
                    self.heartbeat()
                    beat = self._clock()
                except Exception as exc:  # noqa: BLE001 - never fatal: said, tried again
                    # (a first heartbeat refused once took the daemon down with it)
                    _say(f"heartbeat: {exc}")
                    beat = self._clock() - HEARTBEAT_S + HEARTBEAT_RETRY_S
            try:
                self.mcp_round()
            except Exception as exc:  # noqa: BLE001 - never fatal: said, tried again
                _say(f"mcp: {exc}")
            stop.wait(TICK_S)

    def _chat_loop(self, stop: threading.Event) -> None:
        while not stop.wait(CHAT_S):
            try:
                self.send_chat()
            except Exception as exc:  # noqa: BLE001 - the next round sends it again
                _say(f"chat: {exc}")

    def _inbox_loop(self, stop: threading.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                self.poll_inbox()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001
                _say(f"inbox: {exc}")
                stop.wait(backoff)
                backoff = min(backoff * 2, RETRY_MAX_S)


def _agent_runs(anchors: dict[str, str]) -> bool:
    """The agent's own process the hook named (Windows, WSL) still runs."""
    from axor_wrap.windows import process_running

    tag = anchors.get(terminal.AGENT_ANCHOR, "")
    return bool(tag) and bool(process_running(tag))


# how soon after a session ended a new one in its pane is the same chat going on
NEXT_WITHIN_S = 30.0


def _successors(recs: list[dict]) -> dict[str, str]:
    """Each ended session whose pane started another one right after (Claude
    Code's /clear ends one id and starts the next in the same terminal): its
    id → the next one's. A pane is said by its anchors, all of them alike."""
    out: dict[str, str] = {}
    by_pane: dict[str, list[dict]] = {}
    for rec in recs:
        anchors = rec.get("terminal") or {}
        if anchors and rec.get("id"):
            by_pane.setdefault(json.dumps(anchors, sort_keys=True), []).append(rec)
    for same in by_pane.values():
        same.sort(key=lambda r: float(r.get("started") or 0))
        for old, new in zip(same, same[1:]):
            ended = float(old.get("updated") or 0)
            if old.get("status") == "ended" and old.get("agent") == new.get("agent") \
                    and ended - 5 <= float(new.get("started") or 0) <= ended + NEXT_WITHIN_S:
                out[old["id"]] = new["id"]
    return out


def _agent_gone(anchors: dict[str, str]) -> bool:
    """The agent's own process the hook named (Windows, WSL) no longer runs."""
    from axor_wrap.windows import process_running

    tag = anchors.get(terminal.AGENT_ANCHOR, "")
    return bool(tag) and not process_running(tag)


def _fit(events: list[dict[str, Any]], most: int = CHAT_BYTES) -> list[dict[str, Any]]:
    """The newest of the last 1000 events that fit in ``most`` bytes (an
    event's text is already cut to transcript.MAX_TEXT, so one always fits)."""
    kept, size = 0, 0
    for event in reversed(events[-1000:]):
        size += len(json.dumps(event)) + 1
        if size > most:
            break
        kept += 1
    return events[len(events) - kept:]


def _which(binary: str) -> bool:
    import shutil

    return shutil.which(binary) is not None


def _chunks(pairs: list[tuple[Any, dict[str, Any]]]) -> list[list[tuple[Any, dict[str, Any]]]]:
    """(device, frame) pairs in groups that seal to about one request: at most
    MAX_FRAMES, and BATCH_BYTES by their clear size (sealing adds a third)."""
    out: list[list[tuple[Any, dict[str, Any]]]] = []
    size = 0
    for pair in pairs:
        n = (len(json.dumps(pair[1])) * 4) // 3 + 200
        if not out or len(out[-1]) == MAX_FRAMES or size + n > BATCH_BYTES:
            out.append([])
            size = 0
        out[-1].append(pair)
        size += n
    return out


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
    from axor_wrap.daemon import machine_worker

    http, machine = http_client(url, key), machine_id()
    # the daemon's heartbeat, run here or not: one without the jobs would
    # take them off the console while the daemon runs beside this
    host = Host(http, machine=machine, beat=machine_worker(http, url, key, machine).heartbeat)
    from axor_wrap.remote import local

    api = local.start(http, machine, url)
    try:
        host.run()
    except KeyboardInterrupt:
        return 0
    finally:
        if api is not None:
            api.close()
    return 0


def pair_main(url: str | None = None) -> int:
    from axor_wrap import connection
    from axor_wrap.remote import pairing
    from axor_wrap.worker import http_client

    plane, key = connection.plane_url(), connection.ingest_key()
    if not plane or not key:
        _say("not connected — run `axor-wrap connect <plane-url> --key <key>` first")
        return 2
    http = http_client(plane, key)
    from axor_wrap.daemon import machine_worker

    machine = machine_id()
    # the plane binds this machine to your account first; the daemon's
    # heartbeat, so the jobs it runs stay on the console
    host = Host(http, machine=machine, backends=[],
                beat=machine_worker(http, plane, key, machine).heartbeat)
    host.heartbeat()
    try:
        device = pairing.pair(http, host.machine, url or plane)
    except KeyboardInterrupt:
        return 130
    return 0 if device else 1


def devices_main(rest: Sequence[str], *, allow_spawn: bool = False) -> int:
    from axor_wrap.remote import pairing

    store = devices_mod.Devices()
    if not rest:
        return pairing.list_devices(store)
    action, *args = rest
    try:
        if action == "revoke" and len(args) == 1:
            if not store.revoke(args[0]):
                print(f"no device {args[0]}", file=sys.stderr)
                return 1
            print(f"revoked {args[0]}: it sees and sends nothing from now on")
            return 0
        if action == "grant" and len(args) == 2:
            d = store.grant(args[0], args[1], allow_spawn=allow_spawn)
            print(f"{d.id} ({devices_mod.printable(d.label)}): "
                  f"{d.rights}{' + spawn' if d.allow_spawn else ''}")
            if d.kind == "browser" and d.rights == "control":
                print("note: a browser's code comes from the plane — a plane you do not "
                      "control could act as this device (docs/mobile-app-v0.2.md §8.3)")
            return 0
    except KeyError:
        print(f"no device {args[0]}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("usage: axor-wrap host devices [grant <id> view|control [--allow-spawn] | "
          "revoke <id>]", file=sys.stderr)
    return 2


def doctor() -> int:
    """What this laptop can do for the phone, and what to change: `axor-wrap host doctor`."""
    from axor_wrap import connection
    from axor_wrap.remote import shim

    ok = True
    url = connection.plane_url()
    print(f"plane      {url or 'NOT CONNECTED — axor-wrap connect <plane> --key <key>'}")
    ok &= bool(url and connection.ingest_key())
    for b in terminal.backends():
        state = "ready" if b.available() else "not found"
        hint = getattr(b, "hint", lambda: "")()
        print(f"terminal   {b.name:<10} {state}{'  — ' + hint if hint else ''}")
    try:
        import pyte  # noqa: F401
        print("screen     pyte installed: the terminal view is a real screen")
    except ImportError:
        print("screen     pyte missing: the terminal view is the output's tail — "
              "pip install 'axor-wrap[remote]' for a real screen")
    bin_dir = shim.shim_dir()
    shims = sorted(p.name for p in (bin_dir.glob("*") if bin_dir.is_dir() else []))
    on_path = str(bin_dir) in os.environ.get("PATH", "").split(os.pathsep)
    print(f"shim       {', '.join(shims) or 'none'}"
          + ("" if not shims or on_path else "  — not on PATH in this shell yet: open a new one"))
    found = accounts_mod.detect()
    words = [f"{a['name']} ({a['id']})" for a in found]
    print(f"accounts   {', '.join(words) or 'none found'}")
    from axor_wrap.agents.hooks_on import switched_off, warning
    from axor_wrap.daemon import known_repos

    for folder in [Path.home(), *known_repos()]:
        off = switched_off(folder)
        if off:
            ok = False
            print(f"WARNING    {warning(folder, off)}")
    configured = profiles.load()
    print(f"profiles   {profiles.config_path()}: "
          f"{'none (every session is default)' if configured is None else len(configured)}")
    from axor_wrap import service

    unit = service.manager()
    if isinstance(unit, service.Systemd):
        on, what = unit.linger()
        print(f"service    {unit.name}: " + (f"lingering {what}" if on else
              f"lingering off — after a reboot or a WSL restart the daemon waits for "
              f"a login; run: {what}"))
        ok &= on
    seen = registry.load_all()
    print(f"sessions   {len(seen)} recorded in {registry.sessions_dir()}"
          + ("" if seen else " — run an agent once with axor hooks installed "
                             "(axor-wrap agents install claude-code --user)"))
    return 0 if ok else 1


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
