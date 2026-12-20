"""Phones a new machine knows from its install command (no second pairing).

"Add a runner" makes a one-time code in the person's own browser and puts it in
the install command, after the key: ``--key <key>+<code>``. The plane is given
only what the code seals, never the code:

* the **box**: the public keys of the person's devices, sealed with the code.
  ``axor-wrap connect`` takes it from the plane, opens it, and pairs them;
* the **welcome**: this machine's public key with an HMAC of it under the code,
  in the open list of paired devices. A device that holds the code checks it
  and has the machine's key — as if it had scanned the machine's QR.

So neither side takes a key on the plane's word. The code is 130 random bits:
a relay that keeps the box cannot find it. The person's other devices learn the
code from a laptop they are paired with, sealed like everything else there (an
``invite`` command, axor_wrap.remote.host), kept for ``KEEP_S``.

The control plane's docs/remote-sessions-e2e-v0.1.md §3.3;
tests/fixtures/invite-v1.json is checked by the browser's side too.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.remote import e2e, registry
from axor_wrap.remote.devices import Device, Devices, HostKey, printable
from axor_wrap.windows import write_private

VERSION = "axor-invite-v1"
CODE = re.compile(rf"^[{e2e.CODE_ALPHABET}]{{26}}$")
KEEP_S = 7 * 24 * 3600.0
MAX_KEPT = 20
MAX_DEVICES = 50
_DEVICE_ID = re.compile(r"^d-[0-9a-f]{16}$")


def split_key(key: str | None) -> tuple[str | None, str]:
    """``<key>+<code>`` as the install command has it: the key alone (what the
    plane may see) and the code, "" when there is none. A code that is not
    one is an error said without it: it must never be sent as part of a key."""
    if not key or "+" not in key:
        return key, ""
    key, _, code = key.partition("+")
    if not CODE.match(code):
        raise ValueError("the part of the key after + is not whole — copy the command again")
    return key, code


# ── the code's two uses ──────────────────────────────────────────────────────
def _box_key(code: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=VERSION.encode(),
                info=b"box").derive(code.encode())


def open_box(code: str, box: str) -> list[dict[str, str]]:
    """The devices in a box: ``[{id, pub, label}]``. E2EError when it is not
    this code's, or holds anything but devices."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = e2e.b64d(box)
    if len(raw) < 12 + 16:
        raise e2e.E2EError("the box is too short")
    try:
        body = AESGCM(_box_key(code)).decrypt(raw[:12], raw[12:], VERSION.encode())
        devices = json.loads(body)["devices"]
    except InvalidTag as exc:
        raise e2e.E2EError("the box does not open with this code") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise e2e.E2EError("the box holds no devices") from exc
    if not isinstance(devices, list) or len(devices) > MAX_DEVICES:
        raise e2e.E2EError("the box holds no devices")
    out = []
    for d in devices:
        if not isinstance(d, dict) or not _DEVICE_ID.match(str(d.get("id") or "")):
            raise e2e.E2EError("a device in the box has no id")
        e2e.public_from_b64(d.get("pub") or "")
        out.append({"id": d["id"], "pub": d["pub"],
                    "label": printable(str(d.get("label") or ""))[:60] or "a device"})
    return out


def seal_box(code: str, devices: list[dict[str, str]], nonce: bytes) -> str:
    """The browser makes it; here for the test vector."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    body = json.dumps({"devices": devices}, ensure_ascii=False, separators=(",", ":")).encode()
    return e2e.b64e(nonce + AESGCM(_box_key(code)).encrypt(nonce, body, VERSION.encode()))


def welcome_proof(code: str, machine: str, device_id: str, device_pub: str,
                  host_pub: str) -> str:
    msg = f"{VERSION}|{machine}|{device_id}|{device_pub}|{host_pub}".encode()
    return hmac.new(code.encode(), msg, hashlib.sha256).hexdigest()


# ── the new machine ──────────────────────────────────────────────────────────
def accept(http: Callable[[str, str, dict | None], dict], machine: str, code: str, *,
           devices: Devices | None = None, host_key: HostKey | None = None) -> list[Device]:
    """Pair the devices of the command's box: each may see, type and start
    sessions, as one that scanned this machine's code."""
    devices, host_key = devices or Devices(), host_key or HostKey()
    found = open_box(code, str(http("GET", "/v1/runners/invite", None).get("box") or ""))
    host_pub = host_key.public_b64()
    out = []
    for d in found:
        device = Device(id=d["id"], label=d["label"], pub=d["pub"], rights="control",
                        allow_spawn=True, welcome={
                            "host_pub": host_pub,
                            "proof": welcome_proof(code, machine, d["id"], d["pub"], host_pub)})
        devices.add(device)
        out.append(device)
    return out


# ── the laptop the person's devices are paired with ──────────────────────────
class Invites:
    """The codes this laptop passes on to its paired devices."""

    def __init__(self, path: Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = path or registry.base_dir() / "invites.json"
        self._clock = clock

    def _load(self) -> list[dict[str, Any]]:
        try:
            kept = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        now = self._clock()
        return [i for i in kept if isinstance(i, dict) and now - i.get("ts", 0) < KEEP_S] \
            if isinstance(kept, list) else []

    def add(self, code: Any, device_ids: list[str]) -> None:  # noqa: ANN401 - a command's
        if not isinstance(code, str) or not CODE.match(code):
            raise ValueError("not an invite code")
        kept = [i for i in self._load() if i.get("code") != code]
        write_private(self.path, [*kept, {"code": code, "ts": self._clock(),
                                           "for": device_ids}][-MAX_KEPT:])

    def of(self, device_id: str) -> list[str]:
        """The codes for this device: those it was paired for when they came."""
        return [i["code"] for i in self._load() if device_id in i.get("for", [])]
