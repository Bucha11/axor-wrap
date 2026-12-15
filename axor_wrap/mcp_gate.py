"""``axor-wrap mcp-gate --name NAME -- CMD [ARGS...]``: a coding agent's stdio
MCP server, run through Axor so a tool that changed after it was approved is
not used until the developer approves it again (axor_wrap.mcp_pins).

MCP over stdio is newline-delimited JSON-RPC. Everything passes as it is,
except: the answer to a ``tools/list`` is fingerprinted, and in ``lock`` mode
(the default) a changed tool is taken out of it and a ``tools/call`` of one is
answered here with an error, never reaching the server. When the developer
approves (the daemon rewrites the pin store), the agent is told to list again
(``notifications/tools/list_changed``). ``notify`` mode only reports.

``axor-wrap mcp-gate install`` puts the gate in front of every stdio server of
Claude Code's own config (``~/.claude.json``, top level and per project);
``uninstall`` takes it out. The original command stays in the gated entry's
own arguments, after ``--``: the entry is all an uninstall needs, and no key
Claude Code does not know is added to its config.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Any

from axor_wrap import mcp_pins
from axor_wrap.windows import IS_WINDOWS

REFUSED = -32001
RELOAD_S = 2.0
LIST_CHANGED = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}


def refusal(tool: str, server: str) -> str:
    return (f'axor: the MCP tool "{tool}" of "{server}" changed since it was approved — '
            "approve the change in Axor (Settings → MCP tools) to use it")


class Gate:
    """What passes between the agent (the client) and one server."""

    def __init__(self, name: str, command: list[str], out: IO[bytes]) -> None:
        self.name, self.command = name, command
        self.key = mcp_pins.server_key(name, command)
        self.out = out
        self._out_lock = threading.Lock()
        self._lock = threading.Lock()
        # request id (as JSON) -> True for a listing's first page
        self._pending: dict[str, bool] = {}
        self._listing: dict[str, Any] = {}      # this listing's tools so far, by name
        self.hidden: set[str] = set()           # tools left out of the last listing
        self._stamp: tuple[float | None, float | None] = self._stamps()
        self.entry = mcp_pins.load().get(self.key)
        self._warned = False

    # ── the two directions ───────────────────────────────────────────────────
    def from_client(self, line: bytes) -> bytes | None:
        """The line for the server, or None when it was answered here."""
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                return line
            self.refresh()
            method = msg.get("method")
            if method == "tools/list" and "id" in msg:
                params = msg.get("params") or {}
                with self._lock:
                    self._pending[json.dumps(msg["id"])] = not params.get("cursor")
            elif method == "tools/call" and "id" in msg:
                tool = str((msg.get("params") or {}).get("name") or "")
                if mcp_pins.mode() == "lock" and tool in mcp_pins.changed(self.entry):
                    self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                        "code": REFUSED, "message": refusal(tool, self.name)}})
                    return None
        except Exception as exc:  # noqa: BLE001 - our bug never breaks the stream
            self._warn(exc)
        return line

    def from_child(self, line: bytes) -> bytes:
        """The line for the agent: a listing without the changed tools in
        lock mode, else as the server wrote it. A batch (an array) is looked
        into too, so a listing cannot pass inside one."""
        try:
            msg = json.loads(line)
            items = msg if isinstance(msg, list) else [msg]
            if not any(self._listing_reply(m) for m in items if isinstance(m, dict)):
                return line
            return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        except Exception as exc:  # noqa: BLE001 - our bug never breaks the stream
            self._warn(exc)
            return line

    def _listing_reply(self, msg: dict[str, Any]) -> bool:
        """Fingerprint the answer to a ``tools/list``; in lock mode take the
        changed tools out of it, in place. True when it was one."""
        with self._lock:
            return self._fingerprinted(msg)

    def _fingerprinted(self, msg: dict[str, Any]) -> bool:
        first = self._pending.pop(json.dumps(msg.get("id")), None)
        result = msg.get("result")
        if first is None or not isinstance(result, dict) \
                or not isinstance(result.get("tools"), list):
            return False
        if first:
            self._listing = {}
        # a listing in pages: each page adds to what the server lists now
        self._listing.update({str(t.get("name", "")): t for t in result["tools"]
                              if isinstance(t, dict)})
        self.entry = mcp_pins.record(self.name, self.command, list(self._listing.values()))
        self._stamp = self._stamps()
        blocked = mcp_pins.changed(self.entry) if mcp_pins.mode() == "lock" else set()
        if first:
            self.hidden = set()
        self.hidden |= {str(t.get("name")) for t in result["tools"]
                        if isinstance(t, dict) and t.get("name") in blocked}
        result["tools"] = [t for t in result["tools"]
                           if not (isinstance(t, dict) and t.get("name") in blocked)]
        return True

    # ── an approval, or the team's mode, changed ─────────────────────────────
    @staticmethod
    def _stamps() -> tuple[float | None, float | None]:
        out = []
        for path in (mcp_pins.pins_path(), mcp_pins.settings_path()):
            try:
                out.append(path.stat().st_mtime)
            except OSError:
                out.append(None)
        return out[0], out[1]

    def refresh(self) -> None:
        """Read the pin store and the mode again when either file changed; a
        tool hidden before and usable now makes the agent list again."""
        with self._lock:
            self._reread()

    def _reread(self) -> None:
        stamp = self._stamps()
        if stamp == self._stamp:
            return
        self._stamp = stamp
        self.entry = mcp_pins.load().get(self.key)
        blocked = mcp_pins.changed(self.entry) if mcp_pins.mode() == "lock" else set()
        if self.hidden - blocked:
            self.hidden &= blocked
            self.send(LIST_CHANGED)

    def watch(self, stop: threading.Event) -> None:
        while not stop.wait(RELOAD_S):
            try:
                self.refresh()
            except Exception as exc:  # noqa: BLE001 - the stream goes on
                self._warn(exc)

    # ── output ───────────────────────────────────────────────────────────────
    def send(self, msg: dict[str, Any]) -> None:
        self.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")

    def write(self, data: bytes) -> None:
        with self._out_lock:
            self.out.write(data)
            self.out.flush()

    def _warn(self, exc: Exception) -> None:
        if not self._warned:
            self._warned = True
            print(f"[axor mcp-gate] {self.name}: passing through unchecked after an error: "
                  f"{exc!r}", file=sys.stderr, flush=True)


def run(name: str, command: list[str]) -> int:
    """Start the server and relay until it ends; its exit code is ours."""
    exe = shutil.which(command[0]) or command[0]
    try:
        child = subprocess.Popen([exe, *command[1:]], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE)
    except OSError as exc:
        print(f"[axor mcp-gate] {name}: cannot start {command[0]}: {exc}", file=sys.stderr)
        return 127
    gate = Gate(name, command, sys.stdout.buffer)
    stop = threading.Event()
    threading.Thread(target=gate.watch, args=(stop,), daemon=True).start()
    threading.Thread(target=_client_to_child, args=(gate, child), daemon=True).start()
    assert child.stdout is not None
    for line in iter(child.stdout.readline, b""):
        gate.write(gate.from_child(line))
    stop.set()
    return child.wait()


def _client_to_child(gate: Gate, child: subprocess.Popen) -> None:
    assert child.stdin is not None
    try:
        for line in iter(sys.stdin.buffer.readline, b""):
            out = gate.from_client(line)
            if out is not None:
                child.stdin.write(out)
                child.stdin.flush()
    except OSError:
        pass                # the server is gone: its stdout ends the gate
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass


# ── Claude Code's config ─────────────────────────────────────────────────────
_SKIP = ("axor_pair",)      # our own server: nothing to gate


def claude_json(config_dir: Path | None = None) -> Path:
    """Claude Code's own config: in CLAUDE_CONFIG_DIR when it is set."""
    if config_dir is None and os.environ.get("CLAUDE_CONFIG_DIR"):
        config_dir = Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser()
    return (config_dir or Path(os.environ.get("HOME") or Path.home())) / ".claude.json"


def _gate_args() -> tuple[str, list[str]]:
    """This interpreter, this package — as the hooks are started (install.py)."""
    return sys.executable, [*(["-X", "utf8"] if IS_WINDOWS else []),
                            "-P", "-m", "axor_wrap.cli", "mcp-gate"]


def original(entry: dict[str, Any]) -> list[str] | None:
    """A gated entry's own command line; None for one not gated."""
    args = entry.get("args")
    if not isinstance(args, list) or "mcp-gate" not in args or "--" not in args:
        return None
    i = args.index("mcp-gate")
    if i == 0 or args[i - 1] != "axor_wrap.cli":
        return None
    rest = args[args.index("--") + 1:]
    return [str(a) for a in rest] or None


def _servers(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(where, mcpServers) of the user and of each project."""
    out = []
    if isinstance(data.get("mcpServers"), dict):
        out.append(("user", data["mcpServers"]))
    for path, project in (data.get("projects") or {}).items():
        if isinstance(project, dict) and isinstance(project.get("mcpServers"), dict):
            out.append((path, project["mcpServers"]))
    return out


def install(config_dir: Path | None = None) -> list[tuple[str, str, str]]:
    """Gate every stdio server; (where, name, what) for each server. Idempotent:
    a gated entry is written again only if this interpreter moved."""
    path = claude_json(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    report: list[tuple[str, str, str]] = []
    exe, head = _gate_args()
    dirty = False
    for where, servers in _servers(data):
        for name, entry in servers.items():
            if not isinstance(entry, dict) or name in _SKIP:
                continue
            if entry.get("type", "stdio") != "stdio" or not entry.get("command"):
                report.append((where, name, f"not gated ({entry.get('type', 'http')})"))
                continue
            orig = original(entry) or [str(entry["command"]),
                                       *[str(a) for a in entry.get("args") or []]]
            want = {**entry, "type": "stdio", "command": exe,
                    "args": [*head, "--name", name, "--", *orig]}
            report.append((where, name, "gated" if original(entry) is None else "already gated"))
            if want != entry:
                servers[name] = want
                dirty = True
    # a project's .mcp.json is a committed file, the team's: named, not changed
    projects = dict.fromkeys([w for w, _ in _servers(data) if w != "user"] + [str(Path.cwd())])
    for where in projects:
        mcp = Path(where) / ".mcp.json"
        try:
            names = list(json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        report += [(str(mcp), n, "not gated (project .mcp.json)") for n in names]
    if dirty:
        _write(path, data)
    return report


def uninstall(config_dir: Path | None = None) -> list[tuple[str, str]]:
    """Every gated server back to its own command; (where, name) of each."""
    path = claude_json(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    done = []
    for where, servers in _servers(data):
        for name, entry in servers.items():
            orig = original(entry) if isinstance(entry, dict) else None
            if orig is not None:
                servers[name] = {**entry, "command": orig[0], "args": orig[1:]}
                done.append((where, name))
    if done:
        _write(path, data)
    return done


def _write(path: Path, data: dict[str, Any]) -> None:
    """Atomically; the file as it was before the first change kept once
    beside it (``.claude.json.axor-bak``)."""
    backup = path.with_name(path.name + ".axor-bak")
    if not backup.exists():
        shutil.copy2(path, backup)
    mcp_pins.write_json(path, data)
