"""The work API, in the daemon: what a tool on this computer hands to the
factory of a repository, and how it goes (outside-tools §3, §4).

A Unix socket ``~/.axor/work.sock``, 0600 in a 0700 folder (on Windows the
named pipe ``\\\\.\\pipe\\axor-work-<user>``, this user's alone): only the
person's own processes reach it, and no port is open. One JSON line in, one
out. It knows nothing of tools: ``tool`` is what the caller says it is.

Which agent calls is found here, not said: the peer's process id, then its
parents (agents/callers). A caller among whose parents an agent's session
runs is that session (``by_session``), whatever its environment says. The go
is a person's: it is refused to such a caller, to one whose parents cannot be
read, and to one that was not started from a terminal.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.agents import callers
from axor_wrap.agents import factory_settings as fs
from axor_wrap.work import into, items
from axor_wrap.work.client import MAX_LINE, socket_path

log = logging.getLogger(__name__)
CODES = ("no_repo", "not_allowed", "over_limit", "bad_request", "not_found", "gone", "busy", "off")
TOOLS = ("orca", "bb", "t3code", "paseo", "vibekanban", "symphony", "gastown", "claudesquad", "gnomish", "cli", "mcp", "acp")
WAIT_S = 540                       # as a lead's collect: a caller that needs longer asks again
LIST_MOST = 200
WAITING_MOST = 10                  # items of one repository that wait for a go at once
MAX_TEXT = 14_000
MAX_ANSWER = 4_000
_TOOL = re.compile(r"[a-z][a-z0-9-]{0,30}")
_ENGINE = re.compile(r"engine:([a-z][a-z0-9-]{0,30})")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")
# agent CLIs, by how they are started: what a process among the caller's parents must not be
AGENT_NAMES = {"claude", "codex", "qwen", "claude.exe", "codex.exe", "qwen.exe"}
AGENT_PARTS = ("@anthropic-ai/claude-code", "/claude-code/", "@openai/codex", "@qwen-code/")


class Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


# ── who calls ─────────────────────────────────────────────────────────────

def _linux_stat(pid: int) -> tuple[int, int]:
    """(parent, controlling terminal) of a process, from /proc."""
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    rest = raw[raw.rindex(")") + 2:].split()
    return int(rest[1]), int(rest[4])


def _ps(pid: int, field: str) -> str:
    got = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=10, check=False)
    if got.returncode or not got.stdout.strip():
        raise OSError(f"ps knows no process {pid}")
    return got.stdout.strip()


def parents(pid: int) -> list[int] | None:
    """``pid`` and every process above it, up to the first; None when one of them cannot be read."""
    chain: list[int] = []
    try:
        if sys.platform == "win32":
            from axor_wrap.windows import _kernel32, _processes

            table = _processes(_kernel32())
        while pid > 1 and pid not in chain and len(chain) < 128:
            chain.append(pid)
            if sys.platform.startswith("linux"):
                pid = _linux_stat(pid)[0]
            elif sys.platform == "win32":
                if pid not in table:
                    return None
                pid = table[pid][0]
            else:
                pid = int(_ps(pid, "ppid"))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return chain


def _argv(pid: int) -> list[str]:
    try:
        if sys.platform.startswith("linux"):
            return [x for x in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0") if x]
        if sys.platform == "win32":
            from axor_wrap.windows import _kernel32, _processes

            return [(_processes(_kernel32()).get(pid) or (0, ""))[1]]
        return _ps(pid, "command").split()
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _agent(pid: int) -> bool:
    argv = _argv(pid)
    return bool(argv) and (os.path.basename(argv[0]).lower() in AGENT_NAMES or any(
        part in arg for arg in argv[:3] for part in AGENT_PARTS))


def _terminal(pid: int) -> bool:
    """Whether it was started from a terminal: an agent's tools run without one."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_stat(pid)[1] != 0
        if sys.platform == "win32":
            return True                               # a console is not told apart from outside it there
        return _ps(pid, "tty") not in ("??", "-", "")
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def not_a_person(pid: int | None) -> str:
    """Why the caller is not the person at their own terminal ("": it is)."""
    if pid is None:
        return "the daemon cannot tell which process asks"
    chain = parents(pid)
    if chain is None:
        return "the daemon cannot read the parents of the process that asks"
    if (session := callers.agent_session_of(pid)) is not None:
        return f"it comes from the session of an agent ({session.get('agent') or 'an agent'})"
    if any(_agent(p) for p in chain):
        return "an agent's process is among its parents"
    if not _terminal(pid):
        return "it was not typed in a terminal"
    return ""


def session_of(pid: int | None) -> str:
    if pid is None:
        return ""
    got = callers.agent_session_of(pid)
    return str(got.get("session") or "") if got else ""


# ── the calls ─────────────────────────────────────────────────────────────

class Api:
    """The calls of §3.2. ``poke``: the factory looks now, not at its next minute."""

    def __init__(self, poke: Callable[[], None] = lambda: None) -> None:
        self.poke = poke
        self._common: dict[str, tuple[str, float]] = {}

    def handle(self, request: Any, pid: int | None) -> dict:  # noqa: ANN401 - a caller's JSON
        try:
            if not isinstance(request, dict):
                raise Refused("bad_request", "a request is one JSON object")
            tool = str(request.get("tool") or "")
            if not _TOOL.fullmatch(tool):
                raise Refused("bad_request", "a request names its tool: orca, bb, t3code, gnomish, cli, mcp, acp or another name")
            do = {"submit": self.submit, "status": self.status, "wait": self.wait, "answer": self.answer,
                  "go": self.go, "cancel": self.cancel, "result": self.result, "list": self.list,
                  "ways": self.ways}.get(str(request.get("op") or ""))
            if do is None:
                raise Refused("bad_request", "op is one of submit, status, wait, answer, go, cancel, result, list, ways")
            return {"ok": True, **do(request, tool, pid)}
        except Refused as r:
            return {"ok": False, "error": {"code": r.code, "message": r.message}}
        except Exception as exc:  # noqa: BLE001 - said to the caller, never the daemon's end
            log.exception("the work API failed")
            return {"ok": False, "error": {"code": "busy", "message": f"it failed here ({type(exc).__name__}): try again"}}

    # where it goes

    def _git_common(self, folder: str) -> str:
        got, at = self._common.get(folder, ("", 0.0))
        if time.monotonic() - at < 60:
            return got
        try:
            out = subprocess.run(["git", "-C", folder, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
            got = os.path.realpath(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError):
            got = ""
        self._common[folder] = (got, time.monotonic())
        return got

    def _entry(self, checkout: str) -> dict:
        """The factory entry whose repository this checkout is (a worktree of it counts)."""
        from axor_wrap.agents import factory

        if not checkout or not os.path.isabs(checkout) or not os.path.isdir(checkout):
            raise Refused("no_repo", f"{checkout or 'no folder'} is not a folder here: give the checkout's full path")
        common = self._git_common(checkout)
        if not common:
            raise Refused("no_repo", f"{checkout} is not a git checkout")
        for e in factory.entries():
            if self._git_common(e["checkout"]) == common:
                return e
        raise Refused("no_repo", f"no factory on this computer takes the work of {checkout}: turn one on for its "
                                 "repository in the console (Factory), with this computer leading it")

    @staticmethod
    def _item(request: dict) -> dict:
        item_id = str(request.get("id") or "")
        if not items.valid(item_id):
            raise Refused("bad_request", "id names an item, w-…")
        got = items.load(item_id)
        if got is None:
            raise Refused("not_found", f"no item {item_id} on this computer")
        if got.get("gone"):
            items.forget(item_id)                     # said once
            raise Refused("gone", f"{item_id}: {got['gone']}")
        return got

    # the calls

    def submit(self, r: dict, tool: str, pid: int | None) -> dict:
        checkout = os.path.realpath(str(r.get("checkout") or ""))
        e = self._entry(checkout)
        s, repo = e["settings"], e["repo"]
        o = s["outside"]
        frm = str(r.get("from") or tool)
        if not _TOOL.fullmatch(frm):
            raise Refused("bad_request", "from is the name of a tool")
        if e.get("off"):
            raise Refused("not_allowed", f"the factory of {repo} is off on this computer: turn it on in the console "
                                         f"(Factory → {repo}), and allow your tools there under From your tools")
        if frm not in o["from"]:
            raise Refused("not_allowed", f"{frm} may not hand work to the factory of {repo}: add it under From your "
                                         "tools in its settings, in the console (Factory → Settings)")
        text = str(r.get("text") or "").strip()
        if not text or len(text) > MAX_TEXT:
            raise Refused("bad_request", f"text is the work, 1 to {MAX_TEXT} characters")
        way = str(r.get("way") or "auto")
        if way == "auto":
            chosen = s["ways"] if s["mode"] == "auto" else [s["mode"]]
            if missing := [w for w in chosen if w not in o["ways"]]:
                raise Refused("not_allowed", f"auto may choose {', '.join(missing)} in {repo}, which your tools may not "
                                             f"ask for ({', '.join(o['ways']) or 'none'}): name a way")
        elif m := _ENGINE.fullmatch(way):
            if "engine" not in o["ways"]:
                raise Refused("not_allowed", f"your tools may not give {repo}'s work to an engine")
            raise Refused("not_allowed", f"no engine named {m.group(1)} is set up for {repo} on this computer")
        elif way not in fs.WAYS:
            raise Refused("bad_request", "way is auto, single, tree, swarm or engine:<name>")
        elif way not in o["ways"]:
            raise Refused("not_allowed", f"your tools may ask {repo} for {', '.join(o['ways']) or 'no way'}, not {way}")
        deliver = str(r.get("deliver") or "branch")
        if deliver not in fs.DELIVER:
            raise Refused("bad_request", "deliver is branch, pr or into")
        if deliver == "into" and frm != fs.INTO_FROM:
            raise Refused("not_allowed", "into is for a Gnomish stage alone: deliver as branch or pr")
        if deliver not in o["deliver"]:
            raise Refused("not_allowed", f"work from your tools is delivered to {repo} as {' or '.join(o['deliver'])}"
                                         + (": add into under From your tools in its settings, in the console "
                                            "(Factory → Settings)" if deliver == "into" else ""))
        base = str(r.get("base") or "")
        if base and (not _BRANCH.fullmatch(base) or ".." in base):
            raise Refused("bad_request", "base is a branch")
        into_at: dict = {}
        if deliver == "into":                         # it starts where the stage's working copy is
            if base:
                raise Refused("bad_request", "into starts at the working copy's own commit: give no base")
            try:
                at, ref = into.copy_of(e["checkout"], checkout)
            except ValueError as exc:
                raise Refused("no_repo", str(exc)) from None
            into_at = {"into_base": at, "into_ref": ref}
        paths = r.get("paths") or []
        if not isinstance(paths, list) or len(paths) > 50 or not all(
                isinstance(p, str) and p and len(p) <= 200 and not p.startswith(("/", "\\")) and ".." not in p.split("/")
                and "\0" not in p for p in paths):
            raise Refused("bad_request", "paths are at most 50 globs inside the repository")
        title = " ".join(str(r.get("title") or text.splitlines()[0]).split())[:150]
        from axor_wrap.agents.factory import GO_FIRST, LEVEL, _day

        if not fs.holds(LEVEL, o["level"]):            # the factory's own agents: per_call, always enough
            raise Refused("not_allowed", f"the factory's agents run under {LEVEL}, below outside.level {o['level']}")

        with items.changed:
            live = [i for i in items.every() if i.get("repo", "").lower() == repo.lower()
                    and i["state"] not in items.ENDED and not i.get("cancel")]
            waits = [i for i in live if any(a["kind"] == "go" for a in i.get("asks") or [])]
            if len(live) - len(waits) >= o["at_once"]:
                raise Refused("over_limit", f"{len(live) - len(waits)} items from your tools are in work in {repo}, of "
                                            f"{o['at_once']} at once: submit again when one is done")
            if len(waits) >= WAITING_MOST:
                raise Refused("over_limit", f"{len(waits)} items wait for a person's go in {repo}: no more are taken "
                                            "before those are let go or cancelled")
            today = (e.get("days") or {}).get(_day(), 0)
            if s["tokens_day"] and today >= s["tokens_day"]:
                raise Refused("over_limit", f"{today:,} tokens of {repo} were spent today, of {s['tokens_day']:,}: "
                                            "submit again tomorrow")
            first = way != "auto" and fs.go_for(o, way, way == "swarm")
            item_id = items.new_id()
            items.private_folder()
            item = items.save({
                "id": item_id, "repo": repo, "checkout": checkout, "from": frm, "by_session": session_of(pid),
                "title": title, "text": text, "way": way, "base": base, "paths": paths, "deliver": deliver,
                "state": "waiting", "outside": True,
                "asks": [{"id": "a-go", "kind": "go", "text": GO_FIRST, "by": "axor"}] if first else [],
                "branch": f"axor/work/{item_id}" if deliver != "pr" else "", "head": "", "pr": None, **into_at,
                "tokens": 0, "started": items.now(), "level": LEVEL, "why": "" if first else "it waits for a free place",
                "answers": [], "told": [], "log": [], "cancel": None, "go": None,
                **({"waiting_since": round(time.time())} if first else {})})
        self.poke()
        return {"id": item["id"], "state": item["state"]}

    def status(self, r: dict, tool: str, pid: int | None) -> dict:
        return items.shown(self._item(r))

    def wait(self, r: dict, tool: str, pid: int | None) -> dict:
        until = str(r.get("until") or "any")
        if until not in ("asks", "done", "any"):
            raise Refused("bad_request", "until is asks, done or any")
        try:
            most = min(WAIT_S, max(0.0, float(r.get("timeout_s", WAIT_S))))
        except (TypeError, ValueError):
            raise Refused("bad_request", f"timeout_s is a number of seconds, at most {WAIT_S}") from None
        first = self._item(r)
        was = (first["state"], [a["id"] for a in first.get("asks") or []])

        def ready(item: dict | None) -> bool:
            if item is None or item.get("gone") or item["state"] in (*items.ENDED, "stuck"):
                return True
            if until == "asks":
                return bool(item.get("asks"))
            return until == "any" and (item["state"], [a["id"] for a in item.get("asks") or []]) != was

        deadline = time.monotonic() + most
        with items.changed:
            item = first
            while not ready(item):
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"state": item["state"], "waited": True}
                items.changed.wait(min(left, 5.0))    # a change written by another process is seen too
                item = items.load(first["id"])
        return items.shown(self._item(r))

    def answer(self, r: dict, tool: str, pid: int | None) -> dict:
        item = self._item(r)
        ask = next((a for a in item.get("asks") or [] if a["id"] == str(r.get("ask") or "")), None)
        if ask is None:
            raise Refused("bad_request", f"{item['id']} does not ask that now; it asks: "
                                         + (", ".join(f"{a['id']} ({a['kind']})" for a in item.get("asks") or []) or "nothing"))
        text = str(r.get("text") or "").strip()
        if not text or len(text) > MAX_ANSWER:
            raise Refused("bad_request", f"text is the answer, 1 to {MAX_ANSWER} characters")
        by = items.CALLER if not_a_person(pid) else items.PERSON

        def add(item: dict) -> None:
            answers = item.setdefault("answers", [])
            answers.append({"id": f"r{len(answers) + 1}-{item['id']}", "ask": ask["id"], "kind": ask["kind"],
                            "by": by, "from": tool, "text": text, "at": items.now()})

        got = items.change(item["id"], add) or item
        self.poke()
        note = "" if by == items.PERSON or ask["kind"] == "question" else (
            f"Taken as words for the agents, not as {'a go' if ask['kind'] == 'go' else 'an allow'}: that is a person's, "
            f"in the console (Factory → the item), on the paired phone, or `axor-wrap work go {item['id']}` "
            "typed in a terminal that is not an agent's.")
        return {**items.shown(got), **({"note": note} if note else {})}

    def go(self, r: dict, tool: str, pid: int | None) -> dict:
        item = self._item(r)
        if why := not_a_person(pid):
            raise Refused("not_allowed", f"a go is a person's, and this one is refused: {why}. Give it in the console "
                                         f"(Factory → the item), on the paired phone, or type `axor-wrap work go "
                                         f"{item['id']}` in a terminal that is not an agent's")
        if not any(a["kind"] == "go" for a in item.get("asks") or []):
            raise Refused("bad_request", f"{item['id']} does not wait for a go now ({item['state']})")
        from axor_wrap.agents import factory

        by = f"a terminal on this computer (process {pid})"
        e = next((x for x in factory.entries() if x["repo"].lower() == item["repo"].lower()), {})
        it = (e.get("open") or {}).get(item["id"])
        if it is not None and it["stage"] in factory.GO:
            factory.go(e["repo"], item["id"], factory.mark(it), by)     # as the console's, for exactly what waits
            got = item
        else:                                         # not taken yet: it is taken with its go
            got = items.change(item["id"], lambda i: i.update(go={"by": by, "at": items.now()}, asks=[],
                                                              why="it waits for a free place")) or item
        self.poke()
        return items.shown(got)

    def cancel(self, r: dict, tool: str, pid: int | None) -> dict:
        item = self._item(r)
        if item["state"] in items.ENDED:
            return items.shown(item)
        from axor_wrap.agents import factory

        why = " ".join(str(r.get("why") or "").split())[:300]
        e = next((x for x in factory.entries() if x["repo"].lower() == item["repo"].lower()), {})
        taken = item["id"] in (e.get("open") or {})

        def end(i: dict) -> None:
            i["cancel"] = {"why": why, "by": tool, "at": items.now()}
            if not taken:                             # nothing of it runs: over now
                i.update(state="cancelled", asks=[], why=f"cancelled: {why or 'no reason given'}", ended=round(time.time()))

        got = items.change(item["id"], end) or item
        self.poke()
        return items.shown(got)

    def result(self, r: dict, tool: str, pid: int | None) -> dict:
        return items.result(self._item(r))

    def list(self, r: dict, tool: str, pid: int | None) -> dict:
        try:
            most = max(1, min(LIST_MOST, int(r.get("limit") or 50)))
        except (TypeError, ValueError):
            raise Refused("bad_request", f"limit is 1 to {LIST_MOST}") from None
        checkout = str(r.get("checkout") or "")
        repo = self._entry(os.path.realpath(checkout))["repo"].lower() if checkout else ""
        return {"items": [items.shown(i) for i in items.every() if not repo or i.get("repo", "").lower() == repo][:most]}

    def ways(self, r: dict, tool: str, pid: int | None) -> dict:
        """What this checkout's factory takes from a tool (the ACP agent's modes)."""
        e = self._entry(os.path.realpath(str(r.get("checkout") or "")))
        s, o = e["settings"], e["settings"]["outside"]
        auto = all(w in o["ways"] for w in (s["ways"] if s["mode"] == "auto" else [s["mode"]]))
        return {"repo": e["repo"], "off": bool(e.get("off")), "ways": [*(["auto"] if auto else []),
                                                                      *(w for w in fs.WAYS if w in o["ways"])],
                "deliver": o["deliver"], "from": o["from"], "go": o["go"]}


# ── the transport ─────────────────────────────────────────────────────────

class UnixServer:
    """The socket, a thread for each caller: a ``wait`` holds its own only."""

    def __init__(self, api: Api, path: str | None = None) -> None:
        self.api, self.path = api, path or socket_path()
        self._sock: socket.socket | None = None
        self._stop = threading.Event()

    def start(self) -> UnixServer:
        where = Path(self.path)
        if where.parent == items.folder().parent:
            items.private_folder()
        else:
            where.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if where.exists() or where.is_symlink():
            with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1.0)
                probe.connect(self.path)
                raise RuntimeError(f"another daemon serves {self.path}")
            where.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            sock.bind(self.path)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        sock.listen(32)
        sock.settimeout(1.0)
        self._sock = sock
        threading.Thread(target=self._accept, name="axor-work-api", daemon=True).start()
        return self

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()          # type: ignore[union-attr]
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), name="axor-work-call", daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        with conn:
            if not _same_user(conn):
                return
            pid = callers.peer_pid(conn)
            conn.settimeout(30.0)
            try:
                raw = _read_line(conn.recv)
            except OSError:
                return
            try:
                request = json.loads(raw)
            except ValueError:
                request = None
            answer = self.api.handle(request, pid)
            conn.settimeout(None)
            with contextlib.suppress(OSError):
                conn.sendall((json.dumps(answer, ensure_ascii=False) + "\n").encode())

    def close(self) -> None:
        self._stop.set()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            with contextlib.suppress(OSError):
                os.unlink(self.path)


def _same_user(conn: socket.socket) -> bool:
    """Linux says who the peer runs as; elsewhere the socket's 0600 in a 0700 folder holds."""
    if not sys.platform.startswith("linux"):
        return True
    try:
        uid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERCRED", 17),
                                                  struct.calcsize("3i")))[1]
    except (OSError, struct.error):
        return False
    return uid == os.getuid()


def _read_line(read: Callable[[int], bytes]) -> bytes:
    got = bytearray()
    while not got.endswith(b"\n"):
        part = read(65536)
        if not part:
            break
        got += part
        if len(got) > MAX_LINE:
            raise OSError("a request is at most 4 MB")
    return bytes(got)


class PipeServer:
    """Windows: the named pipe, whose ACL lets in its owner alone, never a remote client."""

    def __init__(self, api: Api, name: str | None = None) -> None:
        self.api, self.name = api, name or socket_path()
        self._stop = threading.Event()

    def start(self) -> PipeServer:
        self._k32 = _pipe_api()
        threading.Thread(target=self._accept, name="axor-work-api", daemon=True).start()
        return self

    def _accept(self) -> None:
        import ctypes

        k32, first = self._k32, True
        sa = _owner_only()
        while not self._stop.is_set():
            flags = 0x00000003 | (0x00080000 if first else 0)       # DUPLEX | FIRST_PIPE_INSTANCE
            handle = k32.CreateNamedPipeW(self.name, flags, 0x00000008, 255, 65536, 65536, 0,
                                          ctypes.byref(sa))      # REJECT_REMOTE_CLIENTS, byte mode
            if handle in (None, 0, ctypes.c_void_p(-1).value):
                log.error("the work pipe %s could not be made (%s)", self.name, ctypes.get_last_error())
                return
            first = False
            if not k32.ConnectNamedPipe(handle, None) and ctypes.get_last_error() != 535:    # PIPE_CONNECTED
                k32.CloseHandle(handle)
                continue
            if self._stop.is_set():
                k32.CloseHandle(handle)
                return
            threading.Thread(target=self._one, args=(handle,), name="axor-work-call", daemon=True).start()

    def _one(self, handle: Any) -> None:  # noqa: ANN401
        import ctypes
        from ctypes import wintypes

        k32 = self._k32

        def read(n: int) -> bytes:
            buf, got = ctypes.create_string_buffer(n), wintypes.DWORD()
            if not k32.ReadFile(handle, buf, n, ctypes.byref(got), None) and ctypes.get_last_error() != 234:
                return b""
            return buf.raw[:got.value]

        try:
            pid = callers.peer_pid(handle)
            try:
                request = json.loads(_read_line(read))
            except (OSError, ValueError):
                request = None
            data = (json.dumps(self.api.handle(request, pid), ensure_ascii=False) + "\n").encode()
            done = wintypes.DWORD()
            while data and k32.WriteFile(handle, data, len(data), ctypes.byref(done), None):
                data = data[done.value:]
            k32.FlushFileBuffers(handle)
            k32.DisconnectNamedPipe(handle)
        finally:
            k32.CloseHandle(handle)

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError), open(self.name, "r+b", buffering=0):     # its ConnectNamedPipe returns
            pass


def _pipe_api() -> Any:  # noqa: ANN401
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    for f in ("FlushFileBuffers", "DisconnectNamedPipe", "CloseHandle"):
        getattr(k32, f).argtypes = [wintypes.HANDLE]
    return k32


def _owner_only() -> Any:  # noqa: ANN401
    """SECURITY_ATTRIBUTES whose DACL grants the pipe's owner, and nobody else, anything."""
    import ctypes
    from ctypes import wintypes

    class Attributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    sd = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;GA;;;OW)", 1, ctypes.byref(sd), None):
        raise OSError(f"the pipe's ACL could not be made ({ctypes.get_last_error()})")
    return Attributes(ctypes.sizeof(Attributes), sd, False)


def serve(factory: Any = None) -> Any:  # noqa: ANN401 - the daemon's Factory
    """The API for this daemon, started; ``close()`` ends it."""
    api = Api(poke=factory.poked.set if factory is not None else (lambda: None))
    return (PipeServer(api) if sys.platform == "win32" else UnixServer(api)).start()
