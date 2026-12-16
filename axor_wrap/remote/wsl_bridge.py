"""WSL's WezTerm panes, driven by the Windows daemon.

In WSL the Windows WezTerm is reached through ``wezterm.exe`` — WSL interop,
which breaks after a sleep or a long uptime (``UtilAcceptVsock: accept4
failed 110`` for every .exe until ``wsl --shutdown``). The Windows daemon of
the same user runs ``wezterm.exe`` natively, so it does that for the WSL
daemon: requests and answers are files in ``%USERPROFILE%\\.axor\\wsl-bridge``
(``/mnt/c/Users/<user>/.axor/wsl-bridge`` in WSL). The Windows drive is
shared over a channel of its own (drvfs), which keeps working while interop
is broken; WSL2's default NAT networking cannot reach Windows' 127.0.0.1, so
a local port would not do.

A request is ``<id>.req``, written whole (a temporary name, then renamed),
signed with HMAC-SHA256 under the secret the Windows daemon keeps in the
folder (``secret``, readable by this Windows user alone). The Windows daemon
takes it (deletes it), refuses one that is stale (older than REQUEST_TTL_S
by its file time) or seen before, does the one operation and answers in
``<id>.res``, signed the same way; the WSL side reads and deletes it.

What can be asked is exactly what the WSL WezTerm backend does: ``ping``,
``list``, ``get-text`` and ``send-text`` of a pane, and ``spawn`` — a new tab
running ``wsl.exe -d <distro> --cd <folder> --exec env K=V … <argv>`` in one
of this user's own distros. Nothing else runs on Windows: the program a tab
opens is always ``wsl.exe``, and what runs there runs inside WSL, as the WSL
daemon could run it anyway. A provider key rides to it sealed (the
``provider-exec`` launcher opens it inside WSL).
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from axor_wrap.remote import terminal

FOLDER = "wsl-bridge"
SECRET = "secret"
# where Windows keeps its users' profiles, seen from WSL
USERS_ROOT = Path("/mnt/c/Users")
REQUEST_TTL_S = 10.0      # an older request is not done (nobody waits for it any more)
ANSWER_TTL_S = 60.0       # an answer nobody took is removed
SERVE_POLL_S = 0.02
OP_TIMEOUT_S = 5.0
# a request the Windows daemon took is being carried out: its answer is waited
# for this long — a busy daemon answered late, and the text was typed again
TAKEN_TIMEOUT_S = 30.0
SPAWN_TIMEOUT_S = 15.0
PING_TIMEOUT_S = 1.5
UP_TTL_S = 30.0           # how long "the Windows daemon answers" (or not) is trusted
MAX_BYTES = 2_000_000
OPS = ("ping", "list", "get-text", "send-text", "spawn")
_ID = re.compile(r"[0-9a-f]{32}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class Unanswered(terminal.TerminalError):
    """The Windows daemon did not answer (not running, too old, or gone quiet).
    ``taken``: it took the request first — it may have been carried out."""

    taken = False


def _say(text: str) -> None:
    print(f"[axor bridge] {text}", file=sys.stderr, flush=True)


def _canon(body: dict[str, Any]) -> bytes:
    return json.dumps({k: v for k, v in body.items() if k != "mac"}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True).encode()


def sign(secret: bytes, body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "mac": hmac.new(secret, _canon(body), hashlib.sha256).hexdigest()}


def signed(secret: bytes, body: dict[str, Any]) -> bool:
    mac = body.get("mac")
    return isinstance(mac, str) and hmac.compare_digest(
        mac, hmac.new(secret, _canon(body), hashlib.sha256).hexdigest())


def _write(path: Path, body: dict[str, Any]) -> None:
    """Whole or not at all: the other side never reads half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(body), encoding="utf-8")
    os.replace(tmp, path)


# ── Windows: the daemon that runs wezterm.exe ───────────────────────────────

def windows_folder() -> Path:
    return Path.home() / ".axor" / FOLDER


def user_distros() -> list[str]:
    """This Windows user's WSL distros (HKCU ...\\Lxss): the only ones a tab
    is opened in."""
    try:
        import winreg
    except ImportError:
        return []
    out: list[str] = []
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Microsoft\Windows\CurrentVersion\Lxss")
    except OSError:
        return out
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            with contextlib.suppress(OSError), winreg.OpenKey(root, sub) as key:
                name = winreg.QueryValueEx(key, "DistributionName")[0]
                if isinstance(name, str) and name:
                    out.append(name)
    return out


class Server:
    """The Windows daemon's half: answers the WSL daemon's requests."""

    def __init__(self, folder: Path | None = None, *, run: terminal.Runner | None = None,
                 binary: str | None = None,
                 distros: Callable[[], list[str]] = user_distros,
                 clock: Callable[[], float] = time.time) -> None:
        from axor_wrap.windows import wezterm_binary

        self.folder = folder or windows_folder()
        self._run = run or terminal.default_runner
        self._bin = binary or wezterm_binary()
        self._distros = distros
        self._clock = clock
        self._seen: dict[str, float] = {}
        self.secret = b""

    def prepare(self) -> None:
        """The folder and its secret (made once, this user's alone); what a
        previous run left there is removed."""
        from axor_wrap.windows import protect

        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / SECRET
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if not re.fullmatch(r"[0-9a-f]{64}", text):
            text = secrets.token_hex(32)
            tmp = path.with_name(SECRET + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        protect(path)
        self.secret = text.encode()
        for p in self.folder.iterdir():
            if p.suffix in (".req", ".res", ".tmp") and p.name != SECRET:
                with contextlib.suppress(OSError):
                    p.unlink()

    def serve(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.once()
            except OSError as exc:
                _say(f"{exc}")
                stop.wait(1.0)
            stop.wait(SERVE_POLL_S)

    def once(self) -> int:
        """Every request waiting now, answered; the count."""
        now = self._clock()
        done = 0
        for p in sorted(self.folder.iterdir()):
            if p.name.endswith(".req"):
                self._take(p, now)
                done += 1
            elif p.name.endswith((".res", ".tmp")):
                with contextlib.suppress(OSError):
                    if now - p.stat().st_mtime > ANSWER_TTL_S:
                        p.unlink()
        self._seen = {k: t for k, t in self._seen.items() if now - t <= ANSWER_TTL_S}
        return done

    def _take(self, path: Path, now: float) -> None:
        try:
            age = now - path.stat().st_mtime
            raw = path.read_bytes()[:MAX_BYTES + 1]
            path.unlink()
        except OSError:
            return                 # taken already, or half gone
        try:
            body = json.loads(raw) if len(raw) <= MAX_BYTES else None
        except ValueError:
            body = None
        rid = path.name[:-4]
        if not isinstance(body, dict) or body.get("id") != rid or not _ID.fullmatch(rid) \
                or not signed(self.secret, body):
            return                 # not ours to answer: no answer at all
        if age > REQUEST_TTL_S or rid in self._seen:
            return
        self._seen[rid] = now
        try:
            out = self.do(str(body.get("op")), body.get("args") or {})
            answer: dict[str, Any] = {"id": rid, "ok": True, "out": out}
        except (terminal.TerminalError, ValueError, TypeError) as exc:
            answer = {"id": rid, "ok": False, "error": str(exc)[:500]}
        with contextlib.suppress(OSError):
            _write(self.folder / f"{rid}.res", sign(self.secret, answer))

    def do(self, op: str, args: dict[str, Any]) -> str:
        """One operation, checked: nothing beyond these runs."""
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        cli = [self._bin, "cli"]
        if op == "ping":
            return "pong"
        if op == "list":
            return self._run([*cli, "list", "--format", "json"], None)
        if op in ("get-text", "send-text"):
            pane = str(args.get("pane") or "")
            if not pane.isdigit():
                raise ValueError("a pane id is a number")
            if op == "get-text":
                return self._run([*cli, "get-text", "--pane-id", pane], None)
            text = args.get("text")
            if not isinstance(text, str):
                raise ValueError("send-text needs text")
            paste = [] if args.get("paste", True) else ["--no-paste"]
            return self._run([*cli, "send-text", "--pane-id", pane, *paste, "--", text], None)
        if op == "spawn":
            return self._spawn(args)
        raise ValueError(f"unknown op {op!r}")

    def _spawn(self, args: dict[str, Any]) -> str:
        distro = str(args.get("distro") or "")
        if distro and distro not in self._distros():
            raise ValueError(f"{distro!r} is not a WSL distro of this Windows user")
        cwd, argv, env = args.get("cwd"), args.get("argv"), args.get("env") or {}
        if not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd:
            raise ValueError("cwd must be an absolute WSL path")
        if not isinstance(argv, list) or not argv or not all(
                isinstance(a, str) and "\0" not in a for a in argv):
            raise ValueError("argv must be a list of strings")
        if not isinstance(env, dict) or not all(
                isinstance(k, str) and _ENV_NAME.fullmatch(k) and isinstance(v, str)
                and "\0" not in v for k, v in env.items()):
            raise ValueError("env must map names to strings")
        where = ["--new-window"] if args.get("window") else []
        prog = ["wsl.exe", *(["-d", distro] if distro else []), "--cd", cwd, "--exec",
                "/usr/bin/env", *(f"{k}={v}" for k, v in env.items()), *argv]
        out = self._run([self._bin, "cli", "spawn", *where, "--", *prog], None).strip()
        if not out.isdigit():
            raise terminal.TerminalError(f"wezterm cli spawn answered {out[:80]!r}, not a pane id")
        return out


def start(stop: threading.Event) -> Server | None:
    """The Windows daemon serves its WSL distros (a thread); None when the
    folder cannot be made."""
    server = Server()
    try:
        server.prepare()
    except OSError as exc:
        _say(f"no WSL bridge: {exc}")
        return None
    threading.Thread(target=server.serve, args=(stop,), name="axor-wsl-bridge",
                     daemon=True).start()
    return server


# ── WSL: the daemon that asks ───────────────────────────────────────────────

def find_folder(root: Path | None = None) -> Path | None:
    """The Windows daemon's bridge folder, from WSL: the profile whose
    folder has a secret this user can read (other users' profiles are closed
    to it); the newest when there are several."""
    root = USERS_ROOT if root is None else root
    found: list[tuple[float, Path]] = []
    with contextlib.suppress(OSError):
        for profile in root.iterdir():
            secret = profile / ".axor" / FOLDER / SECRET
            with contextlib.suppress(OSError):
                if os.access(secret, os.R_OK):
                    found.append((secret.stat().st_mtime, secret.parent))
    return max(found)[1] if found else None


class Client:
    """The WSL daemon's half. ``up()``: the Windows daemon answers now
    (asked at most every UP_TTL_S); ``call``: one operation, its output."""

    def __init__(self, folder: Path | None = None, *,
                 find: Callable[[], Path | None] = find_folder,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._folder = folder
        self._find = find
        self._clock = clock
        self._sleep = sleep
        self._secret = b""
        self._up: tuple[float, bool] | None = None
        self._lock = threading.Lock()

    def _ready(self) -> tuple[Path, bytes] | None:
        if self._folder is not None and self._secret:
            return self._folder, self._secret
        folder = self._folder or self._find()
        if folder is None:
            return None
        try:
            text = (folder / SECRET).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        self._folder, self._secret = folder, text.encode()
        return folder, self._secret

    def up(self) -> bool:
        now = self._clock()
        with self._lock:
            seen = self._up
        if seen is not None and now - seen[0] <= UP_TTL_S:
            return seen[1]
        try:
            ok = self.call("ping", timeout=PING_TIMEOUT_S) == "pong"
        except terminal.TerminalError:
            ok = False
        with self._lock:
            self._up = (self._clock(), ok)
        return ok

    def _mark_down(self) -> None:
        with self._lock:
            self._up = (self._clock(), False)

    def call(self, op: str, *, timeout: float | None = None, **args: Any) -> str:  # noqa: ANN401
        """Raises Unanswered when the Windows daemon does not answer in time
        (it is then taken as down), TerminalError when it refused."""
        ready = self._ready()
        if ready is None:
            raise Unanswered("the Windows daemon's bridge folder is not there")
        folder, secret = ready
        rid = secrets.token_hex(16)
        req, res = folder / f"{rid}.req", folder / f"{rid}.res"
        try:
            _write(req, sign(secret, {"v": 1, "id": rid, "op": op, "args": args}))
        except OSError as exc:
            self._mark_down()
            raise Unanswered(f"the bridge folder: {exc}") from exc
        limit = timeout if timeout is not None else \
            SPAWN_TIMEOUT_S if op == "spawn" else OP_TIMEOUT_S
        start, wait = self._clock(), 0.005
        while True:
            try:
                raw = res.read_bytes()
            except FileNotFoundError:
                raw = None
            except PermissionError:
                raw = None                # Windows: the answer is being renamed in; read it next time
            except OSError as exc:
                raise Unanswered(f"the bridge folder: {exc}") from exc
            if raw is not None:
                with contextlib.suppress(OSError):
                    res.unlink()
                break
            if self._clock() - start > limit:
                try:
                    req.unlink()          # nobody took it: it goes too
                    taken = False
                except FileNotFoundError:
                    taken = True          # taken: it is being done
                except OSError:
                    taken = False
                if taken and limit < TAKEN_TIMEOUT_S:
                    limit = TAKEN_TIMEOUT_S
                    continue
                self._mark_down()
                late = Unanswered(f"the Windows daemon did not answer {op!r} in {limit:g} s")
                late.taken = taken
                raise late
            self._sleep(wait)
            wait = min(wait * 1.5, 0.03)
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise Unanswered(f"an unreadable answer to {op!r}") from exc
        if not isinstance(body, dict) or body.get("id") != rid or not signed(secret, body):
            self._secret = b""            # a new secret: read again next time
            raise Unanswered(f"an answer to {op!r} not signed by the Windows daemon")
        if not body.get("ok"):
            raise terminal.TerminalError(str(body.get("error") or f"{op} refused"))
        return str(body.get("out") or "")

    # what WezTerm asks
    def list(self) -> str:
        return self.call("list")

    def get_text(self, pane: str) -> str:
        return self.call("get-text", pane=pane)

    def send_text(self, pane: str, text: str, *, paste: bool = True) -> None:
        self.call("send-text", pane=pane, text=text, paste=paste)

    def spawn(self, distro: str, cwd: str, argv: Sequence[str], env: dict[str, str],
              *, window: bool = False) -> str:
        return self.call("spawn", distro=distro, cwd=cwd, argv=list(argv), env=dict(env),
                         window=window)
