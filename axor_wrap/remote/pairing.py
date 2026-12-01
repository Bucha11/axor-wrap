"""``axor-wrap host pair`` — pair a phone (or a browser) with this laptop.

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


def pair(http: Http, machine: str, plane_url: str, *, devices: Devices | None = None,
         host_key: HostKey | None = None, ask: Callable[[str], str] = input,
         say: Callable[[str], None] = print, clock: Callable[[], float] = time.time,
         window: float = WINDOW_S, code: str | None = None) -> Device | None:
    """Run one pairing; the device paired, or None (refused, or time ran out)."""
    devices = devices or Devices()
    host_key = host_key or HostKey()
    host_pub = host_key.public_b64()
    code = code or e2e.new_code()
    link = pair_link(plane_url, machine, host_pub, code)
    qr = _qr(link)
    say("Open this on the phone (signed in to the plane) — or scan:" if qr
        else "Open this on the phone, signed in to the plane:")
    if qr:
        say(qr)
    say(f"  {link}")
    say(f"Waiting {int(window // 60)} minutes for the phone… (Ctrl-C stops)")
    deadline = clock() + window
    while clock() < deadline:
        wait = max(1, min(20, int(deadline - clock())))
        got = http("GET", f"/v1/remote/hosts/{machine}/pairings?wait={wait}", None)
        for req in got.get("requests") or []:
            result = _consider(http, machine, code, host_pub, req, devices, ask, say)
            if result is not None:
                return result
    say("No phone answered in time. Run `axor-wrap host pair` again.")
    return None


def _decide(http: Http, machine: str, pid: str, status: str) -> None:
    http("POST", f"/v1/remote/hosts/{machine}/pairings/{pid}/decision", {"status": status})


def _consider(http: Http, machine: str, code: str, host_pub: str, req: dict[str, Any],
              devices: Devices, ask: Callable[[str], str],
              say: Callable[[str], None]) -> Device | None:
    pid = str(req.get("pairing_id") or "")
    device_id, device_pub = str(req.get("device_id") or ""), str(req.get("device_pub") or "")
    label = printable(str(req.get("label") or ""))[:60] or "a device"
    if not e2e.check_proof(code, machine, device_id, device_pub, str(req.get("proof") or "")):
        # not the code shown here: someone without the link (or the plane)
        say(f"Refused a pairing from {label!r}: it does not know this code.")
        _decide(http, machine, pid, "rejected")
        return None
    try:
        e2e.public_from_b64(device_pub)
        if not device_id or printable(device_id) != device_id:
            raise e2e.E2EError("not a device id")
    except e2e.E2EError:
        say(f"Refused a pairing from {label!r}: not a valid key or device id.")
        _decide(http, machine, pid, "rejected")
        return None
    fingerprint = e2e.sas(host_pub, device_pub)
    answer = ask(f"The phone shows {fingerprint}. Pair {label!r}? It will see, type into "
                 "and start sessions on this laptop. [y/N] ").strip().lower()
    if answer not in ("y", "yes", "д", "да"):
        _decide(http, machine, pid, "rejected")
        say("Not paired.")
        return None
    device = Device(id=device_id, label=label, pub=device_pub, rights="control",
                    allow_spawn=True)
    devices.add(device)
    _decide(http, machine, pid, "approved")
    say(f"Paired {label!r} ({device_id}): it sees, types into and starts sessions here.")
    say(f"Lower that from the console, or here: axor-wrap host devices grant {device_id} view "
        f"(revoke {device_id} to unpair)")
    return device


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
