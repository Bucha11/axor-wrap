"""The console's "Pair a phone", on the laptop itself: a loopback-only API.

The pairing QR carries this laptop's public key and a one-time code, and must
reach the phone without passing through the plane — a plane that handed the
phone another key would sit in the middle of every session
(docs/remote-sessions-e2e-v0.1.md §3). So the console page open in the
laptop's own browser asks the daemon directly, on 127.0.0.1, and draws the QR
itself; the plane only ever sees the phone's answer, as with
``axor-wrap host pair``.

    GET  /v1/local/hello                  this machine: its id, plane, devices
    POST /v1/local/pair                   a new code (any earlier one ends)
    GET  /v1/local/pair/<token>           waiting | confirm (+ sas) | paired | expired
    POST /v1/local/pair/<token>/confirm   {"yes": true|false}: the person's answer
    POST /v1/local/self-pair              {device_id, device_pub, label}: the
                                          browser asking is on this laptop — it
                                          is paired, with no code to compare;
                                          the answer is this laptop's key

Who may ask:

* only 127.0.0.1, on the first free port of ``PORTS`` (fixed, so the page
  finds it without asking anyone; recorded in ``~/.axor/host/local.json``);
* only a request whose ``Host`` is this port on 127.0.0.1 / localhost (no DNS
  rebinding) and whose ``Origin`` is the plane this machine is connected to —
  any other web page is refused, and gets no CORS headers to read a refusal
  with. A POST must be JSON, so a browser always sends a preflight first,
  which is answered (with ``Access-Control-Allow-Private-Network`` for
  Chrome's Private Network Access) for the plane's origin only;
* each pairing has a random token the page that started it holds; its code is
  used once and lives ``pairing.WINDOW_S``. The phone must still prove the
  code, through the plane, from the account that owns this machine; and the
  person at the laptop compares the fingerprint both screens show and says
  yes here, as in the terminal;
* the browser on the laptop itself pairs with no code: it sends its key here
  and gets this laptop's key back, both over loopback, so neither passes
  through the plane — the same two keys a scanned pairing exchanges.

Nothing here is secret beyond the code: the key is never read or sent.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from axor_wrap.remote import pairing as pairing_mod
from axor_wrap.remote import registry
from axor_wrap.remote import e2e
from axor_wrap.remote.devices import Device, Devices, HostKey, printable
from axor_wrap.windows import IS_WINDOWS, host_name

PORTS = (47821, 47822, 47823)


def local_ports() -> tuple[int, ...]:
    """The ports to try here. WSL leaves the first to Windows: the browser
    on Windows reaches a WSL port only when Windows has not taken it."""
    from axor_wrap.windows import in_wsl

    return PORTS[1:] if in_wsl() else PORTS
MAX_BODY = 4096
_DEVICE_ID = re.compile(r"^d-[0-9a-f]{16}$")
_TOKEN = re.compile(r"^/v1/local/pair/([A-Za-z0-9_-]{16,64})(/confirm)?$")

Http = Callable[[str, str, dict | None], dict]


def _say(text: str) -> None:
    print(f"[axor local] {text}", file=sys.stderr, flush=True)


def origin_of(url: str) -> str:
    """``scheme://host[:port]`` of an address, as a browser writes Origin."""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    scheme, netloc = parts.scheme.lower(), parts.netloc.lower()
    default = {"http": ":80", "https": ":443"}.get(scheme, "")
    if default and netloc.endswith(default):
        netloc = netloc[: -len(default)]
    return f"{scheme}://{netloc}"


def record_path() -> Path:
    return registry.base_dir() / "local.json"


class _Job:
    """One pairing the page started, run in a thread of its own."""

    def __init__(self, run: pairing_mod.Pairing) -> None:
        self.run = run
        self.token = secrets.token_urlsafe(24)
        self.state = "waiting"          # confirm | paired | expired | ended
        self.found: list[pairing_mod.Candidate] = []
        self.error = ""
        self.stop = threading.Event()
        self.answered = threading.Event()

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"state": self.state,
                               "expires_in": max(0, int(self.run.left()))}
        if self.state == "confirm" and self.found:
            out.update(sas=self.found[0].sas, label=self.found[0].label)
        if self.run.paired is not None:
            out.update(device_id=self.run.paired.id, label=self.run.paired.label)
        if self.error:
            out["error"] = self.error
        return out


class LocalApi:
    def __init__(self, http: Http, machine: str, plane_url: str, *,
                 devices: Devices | None = None, host_key: HostKey | None = None,
                 window: float = pairing_mod.WINDOW_S, version: str = "") -> None:
        self.http, self.machine, self.plane_url = http, machine, plane_url.rstrip("/")
        self.origin = origin_of(plane_url)
        self.devices = devices or Devices()
        self.host_key = host_key or HostKey()
        self.window = window
        self.version = version
        self.port = 0
        self._lock = threading.Lock()
        self._job: _Job | None = None
        self.server: ThreadingHTTPServer | None = None

    # ── what the page asks ───────────────────────────────────────────────────
    def hello(self) -> dict[str, Any]:
        return {"axor": "axor-wrap", "version": self.version, "machine_id": self.machine,
                "host": host_name()[:120], "plane": self.origin,
                "devices": [d.public() for d in self.devices.load().values()]}

    def start_pairing(self) -> dict[str, Any]:
        run = pairing_mod.Pairing(self.http, self.machine, self.plane_url, devices=self.devices,
                                  host_key=self.host_key, window=self.window, say=_say)
        job = _Job(run)
        with self._lock:
            if self._job is not None:
                self._job.stop.set()            # one code at a time: the old one ends
                self._job.answered.set()
                if self._job.state in ("waiting", "confirm"):
                    self._job.state = "ended"
            self._job = job
        threading.Thread(target=self._wait, args=(job,), name="axor-pair", daemon=True).start()
        return {"pairing": job.token, "link": run.link, "machine_id": self.machine,
                "expires_in": int(run.left())}

    def self_pair(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """The browser on this laptop, paired as a scanned pairing ends — with
        everything — and this laptop's key for it to derive the pair key."""
        device_id, device_pub = body.get("device_id"), body.get("device_pub")
        if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
            return 400, {"error": "device_id is d- and 16 hex digits"}
        try:
            e2e.public_from_b64(device_pub if isinstance(device_pub, str) else "")
        except e2e.E2EError:
            return 400, {"error": "device_pub is not a valid key"}
        label = printable(str(body.get("label") or ""))[:60] or "this laptop's browser"
        device = Device(id=device_id, label=label, pub=device_pub, rights="control",
                        allow_spawn=True)
        self.devices.add(device)
        _say(f"paired this laptop's browser {label!r} ({device_id}) from the console")
        return 201, {"machine_id": self.machine, "host_pub": self.host_key.public_b64(),
                     "device": device.public()}

    def _find(self, token: str) -> _Job | None:
        with self._lock:
            job = self._job
        return job if job is not None and secrets.compare_digest(job.token, token) else None

    def status(self, token: str) -> dict[str, Any] | None:
        job = self._find(token)
        return None if job is None else job.view()

    def confirm(self, token: str, yes: bool) -> tuple[int, dict[str, Any]]:
        job = self._find(token)
        if job is None:
            return 404, {"error": "no such pairing — start again"}
        with self._lock:
            if job.state != "confirm" or not job.found:
                return 409, {"error": "no phone is waiting for an answer", **job.view()}
            found = job.found[0]
            try:
                device = job.run.decide(found, yes)
            except Exception as exc:  # noqa: BLE001 - said to the page, which may ask again
                return 502, {"error": f"the plane did not take the answer: {exc}"[:300],
                             **job.view()}
            job.found.pop(0)
            if device is not None:
                job.state = "paired"
                job.stop.set()
                _say(f"paired {device.label!r} ({device.id}) from the console")
            else:
                job.state = "confirm" if job.found else "waiting"
            job.answered.set()
            return 200, job.view()

    def _wait(self, job: _Job) -> None:
        """Poll the plane for phones answering this code until one is paired,
        the code runs out, or a newer pairing replaces this one."""
        backoff = 1.0
        while not job.stop.is_set():
            if job.run.left() <= 0:
                with self._lock:
                    if job.state in ("waiting", "confirm"):
                        job.state = "expired"
                return
            if job.state == "confirm":
                job.answered.wait(min(5.0, max(0.1, job.run.left())))
                job.answered.clear()
                continue
            try:
                found = job.run.poll()
                backoff, job.error = 1.0, ""
            except Exception as exc:  # noqa: BLE001 - the plane may be down a moment
                job.error = str(exc)[:300]
                job.stop.wait(backoff)
                backoff = min(backoff * 2, 15.0)
                continue
            if found:
                with self._lock:
                    if job.stop.is_set():
                        return
                    job.found.extend(found)
                    job.state = "confirm"

    # ── HTTP ─────────────────────────────────────────────────────────────────
    def serve(self, ports: tuple[int, ...] | None = None) -> int:
        """Listen on the first free port of ``ports`` (default ``local_ports()``;
        127.0.0.1 only); the port, or 0 when every one is taken."""
        api = self

        class Handler(_Handler):
            owner = api

        for port in ports or local_ports():
            try:
                server = _Server(("127.0.0.1", port), Handler)
            except OSError:
                continue
            self.server, self.port = server, server.server_address[1]
            threading.Thread(target=server.serve_forever, name="axor-local",
                             daemon=True).start()
            self._record()
            return self.port
        return 0

    def _record(self) -> None:
        from axor_wrap.remote.devices import _write_private

        with contextlib.suppress(OSError):
            _write_private(record_path(), {"port": self.port, "pid": os.getpid()})

    def close(self) -> None:
        with self._lock:
            if self._job is not None:
                self._job.stop.set()
                self._job.answered.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            with contextlib.suppress(OSError, ValueError):
                if json.loads(record_path().read_text(encoding="utf-8")).get("pid") == os.getpid():
                    record_path().unlink()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows: SO_REUSEADDR there lets a second socket take a port in use —
    # another user's process could answer for this one. Exclusive instead.
    allow_reuse_address = not IS_WINDOWS

    def server_bind(self) -> None:
        if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _Handler(BaseHTTPRequestHandler):
    owner: LocalApi
    server_version = "axor-local"
    sys_version = ""

    def log_message(self, *_args: object) -> None:
        return

    # who is asking
    def _host_ok(self) -> bool:
        port = self.owner.port
        return self.headers.get("Host", "").lower() in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin", "")
        return bool(self.owner.origin) and origin.lower() == self.owner.origin

    def _send(self, status: int, payload: dict[str, Any] | None = None, *,
              cors: bool = True, extra: dict[str, str] | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        if cors:
            self.send_header("Access-Control-Allow-Origin", self.owner.origin)
            self.send_header("Vary", "Origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _refuse(self) -> bool:
        """True when the request was refused (and answered so)."""
        if not self._host_ok():
            self._send(421, {"error": "ask 127.0.0.1"}, cors=False)
            return True
        if not self._origin_ok():
            # no CORS headers: another page cannot even read this refusal
            self._send(403, {"error": "only the plane this machine is connected to"}, cors=False)
            return True
        return False

    def do_OPTIONS(self) -> None:  # noqa: N802 - the preflight
        if self._refuse():
            return
        extra = {"Access-Control-Allow-Methods": "GET, POST",
                 "Access-Control-Allow-Headers": "Content-Type",
                 "Access-Control-Max-Age": "600"}
        if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
            extra["Access-Control-Allow-Private-Network"] = "true"
        self._send(204, None, extra=extra)

    def do_GET(self) -> None:  # noqa: N802
        if self._refuse():
            return
        path = self.path.split("?", 1)[0]
        if path == "/v1/local/hello":
            self._send(200, self.owner.hello())
            return
        m = _TOKEN.match(path)
        if m and not m.group(2):
            found = self.owner.status(m.group(1))
            self._send(404, {"error": "no such pairing — start again"}) if found is None \
                else self._send(200, found)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        # the body is read before any answer, a refusal too: closing with it
        # unread makes Windows reset the connection, and the caller never
        # reads the refusal
        raw = self.rfile.read(length) if 0 <= length <= MAX_BODY else b""
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
        if self._refuse():
            return
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() \
                != "application/json":
            # JSON only: a form post from another page would skip the preflight
            self._send(415, {"error": "JSON only"})
            return
        if not 0 <= length <= MAX_BODY:
            self._send(413, {"error": "too big"})
            return
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._send(400, {"error": "a JSON object"})
            return
        path = self.path.split("?", 1)[0]
        if path == "/v1/local/pair":
            self._send(201, self.owner.start_pairing())
            return
        if path == "/v1/local/self-pair":
            status, payload = self.owner.self_pair(body)
            self._send(status, payload)
            return
        m = _TOKEN.match(path)
        if m and m.group(2):
            yes = body.get("yes")
            if not isinstance(yes, bool):
                self._send(400, {"error": "yes is true or false"})
                return
            status, payload = self.owner.confirm(m.group(1), yes)
            self._send(status, payload)
            return
        self._send(404, {"error": "not found"})


def start(http: Http, machine: str, plane_url: str) -> LocalApi | None:
    """The daemon's loopback API, or None (no free port; said why)."""
    from axor_wrap import __version__

    api = LocalApi(http, machine, plane_url, version=__version__)
    if not api.origin:
        return None
    port = api.serve()
    if not port:
        _say(f"ports {', '.join(map(str, local_ports()))} are all taken: the console on this laptop "
             "cannot pair a phone or itself until one is free")
        return None
    _say(f"the console pairs phones here: 127.0.0.1:{port}, for {api.origin} only")
    return api
