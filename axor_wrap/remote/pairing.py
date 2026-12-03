"""Pair a phone (or a browser) with this laptop: ``axor-wrap host pair``, the
end of ``axor-wrap connect``, and the console's "Pair a phone" (the page in
the laptop's own browser asks the daemon, axor_wrap.remote.local).

docs/remote-sessions-e2e-v0.1.md §3: the laptop shows a link (and a QR when
``qrcode`` is installed) carrying its public key and a one-time code — straight
to the phone, past the plane. The phone answers through the plane with its own
public key and an HMAC of the code; the laptop checks the proof, shows the
short fingerprint both screens display, and the person at the laptop says yes
or no — once, for everything: a device paired here may see, type into and
start sessions, with no further step on the laptop. Rights are lowered from
the device itself (a ``rights`` command, axor_wrap.remote.host) or with
``axor-wrap host devices``; raised only here.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from axor_wrap.remote import e2e
from axor_wrap.remote.devices import Device, Devices, HostKey, printable

WINDOW_S = 300.0

Http = Callable[[str, str, dict | None], dict]


def pair_link(plane_url: str, machine: str, host_pub: str, code: str) -> str:
    query = urlencode({"m": machine, "k": host_pub, "c": code})
    return f"{plane_url.rstrip('/')}/#/sessions/pair?{query}"


def _qr(text: str) -> str:
    try:
        import qrcode
    except ImportError:
        return ""
    qr = qrcode.QRCode(border=1)
    qr.add_data(text)
    qr.make(fit=True)
    import io

    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


@dataclass
class Candidate:
    """A phone that answered with this code: who it says it is, and the
    short fingerprint both screens show."""
    pairing_id: str
    device_id: str
    device_pub: str
    label: str
    sas: str


class Pairing:
    """One pairing: a one-time code shown on this laptop (as a QR, or on the
    console page the laptop's browser shows), the phones that answer it
    checked, and a person's yes or no. Used by ``axor-wrap host pair``,
    ``axor-wrap connect`` and the console's "Pair a phone"
    (axor_wrap.remote.local)."""

    def __init__(self, http: Http, machine: str, plane_url: str, *,
                 devices: Devices | None = None, host_key: HostKey | None = None,
                 clock: Callable[[], float] = time.time, window: float = WINDOW_S,
                 code: str | None = None, say: Callable[[str], None] = print) -> None:
        self.http, self.machine = http, machine
        self.devices = devices or Devices()
        self.host_key = host_key or HostKey()
        self.host_pub = self.host_key.public_b64()
        self.code = code or e2e.new_code()
        self.link = pair_link(plane_url, machine, self.host_pub, self.code)
        self._clock = clock
        self.deadline = clock() + window
        self._say = say
        self.paired: Device | None = None

    def left(self) -> float:
        return self.deadline - self._clock()

    def poll(self) -> list[Candidate]:
        """Wait (up to 20 s) for phones that answered; those that do not know
        this code, or send no valid key, are refused here and now."""
        if self.paired is not None or self.left() <= 0:
            return []        # the code is used once, and only for its window
        wait = max(1, min(20, int(self.left())))
        got = self.http("GET", f"/v1/remote/hosts/{self.machine}/pairings?wait={wait}", None)
        out = []
        for req in got.get("requests") or []:
            found = self._check(req)
            if found is not None:
                out.append(found)
        return out

    def _check(self, req: dict[str, Any]) -> Candidate | None:
        pid = str(req.get("pairing_id") or "")
        device_id, device_pub = str(req.get("device_id") or ""), str(req.get("device_pub") or "")
        label = printable(str(req.get("label") or ""))[:60] or "a device"
        if not e2e.check_proof(self.code, self.machine, device_id, device_pub,
                               str(req.get("proof") or "")):
            # not the code shown here: someone without the link (or the plane)
            self._say(f"Refused a pairing from {label!r}: it does not know this code.")
            _decide(self.http, self.machine, pid, "rejected")
            return None
        try:
            e2e.public_from_b64(device_pub)
            if not device_id or printable(device_id) != device_id:
                raise e2e.E2EError("not a device id")
        except e2e.E2EError:
            self._say(f"Refused a pairing from {label!r}: not a valid key or device id.")
            _decide(self.http, self.machine, pid, "rejected")
            return None
        return Candidate(pid, device_id, device_pub, label, e2e.sas(self.host_pub, device_pub))

    def decide(self, found: Candidate, yes: bool) -> Device | None:
        """The person's answer: a yes pairs the device for everything — it
        may see, type into and start sessions here, with no further step."""
        if not yes:
            _decide(self.http, self.machine, found.pairing_id, "rejected")
            return None
        if self.paired is not None:
            raise ValueError("this code has paired a device already")
        device = Device(id=found.device_id, label=found.label, pub=found.device_pub,
                        rights="control", allow_spawn=True)
        self.devices.add(device)
        _decide(self.http, self.machine, found.pairing_id, "approved")
        self.paired = device
        return device


def pair(http: Http, machine: str, plane_url: str, *, devices: Devices | None = None,
         host_key: HostKey | None = None, ask: Callable[[str], str] = input,
         say: Callable[[str], None] = print, clock: Callable[[], float] = time.time,
         window: float = WINDOW_S, code: str | None = None) -> Device | None:
    """Run one pairing in this terminal; the device paired, or None (refused,
    or time ran out)."""
    run = Pairing(http, machine, plane_url, devices=devices, host_key=host_key, clock=clock,
                  window=window, code=code, say=say)
    qr = _qr(run.link)
    say("Open this on the phone (signed in to the plane) — or scan:" if qr
        else "Open this on the phone, signed in to the plane:")
    if qr:
        say(qr)
    say(f"  {run.link}")
    say(f"Waiting {int(window // 60)} minutes for the phone… (Ctrl-C stops)")
    while run.left() > 0:
        for found in run.poll():
            answer = ask(f"The phone shows {found.sas}. Pair {found.label!r}? It will see, type "
                         "into and start sessions on this laptop. [y/N] ").strip().lower()
            device = run.decide(found, answer in ("y", "yes", "д", "да"))
            if device is None:
                say("Not paired.")
                continue
            say(f"Paired {device.label!r} ({device.id}): it sees, types into and starts "
                "sessions here.")
            say(f"Lower that from the console, or here: axor-wrap host devices grant "
                f"{device.id} view (revoke {device.id} to unpair)")
            return device
    say("No phone answered in time. Pair later from the plane's Sessions page on this "
        "laptop (Pair a phone), or run `axor-wrap host pair` again.")
    return None


def _decide(http: Http, machine: str, pid: str, status: str) -> None:
    http("POST", f"/v1/remote/hosts/{machine}/pairings/{pid}/decision", {"status": status})


def list_devices(devices: Devices | None = None, say: Callable[[str], None] = print) -> int:
    found = (devices or Devices()).load()
    if not found:
        say("No devices paired. Pair one: axor-wrap host pair")
        return 0
    for d in found.values():
        rights = d.rights + (" + spawn" if d.allow_spawn else "")
        say(f"{d.id}  {rights:<16} {d.kind:<8} {printable(d.label)}  "
            f"(paired {time.strftime('%Y-%m-%d', time.localtime(d.created))})")
    return 0
