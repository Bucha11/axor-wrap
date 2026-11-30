"""Write tests/fixtures/remote-e2e-v1.json: the end-to-end test vectors.

The browser implementation is checked against the same file (the control
plane's test-vectors/remote-e2e-v1.json, copied over byte for byte), so a
frame once published keeps its nonce and its bytes; new frames are added at
the end.

    uv run python scripts/gen_remote_vectors.py [path]
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from axor_wrap.remote import e2e

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "remote-e2e-v1.json"
MACHINE = "h-0123456789abcdef"
DEVICE = "d-test-device"
HOST_D = "bxbgv93FtT_LJWWrJe2Auo3yy9_YU-X3Qix9RKg2rss"
DEVICE_D = "AH3x4KnQkdgo-wPZTDui6VzrYc0eu_ozhBpIoxtmX_I"
CODE = "K7QX2MPRTA"

# (direction, n, message, nonce): the published ones first, unchanged
FRAMES: list[tuple[str, int, dict[str, Any], str]] = [
    (e2e.H2D, 1732870000000001, {"type": "sessions", "sessions": [], "terminals": ["tmux"]},
     "d836azpixRZsgdoO"),
    (e2e.D2H, 1732870000000002, {"type": "text", "session": "claude-code:s1",
                                 "text": "привет\nмир", "submit": True},
     "t4mMzftTZKsWUo8K"),
    (e2e.H2P, 1732870000000003, {
        "title": "Ждёт разрешения · api", "body": "Работа · claude-code · Bash",
        "url": f"/#/sessions/{MACHINE}/claude-code%3As1",
        "tag": "s:" + hashlib.sha256(f"{MACHINE}|claude-code:s1".encode()).hexdigest()[:16]},
     e2e.b64e(hashlib.sha256(b"remote-e2e-v1 frame 3").digest()[:12])),
    (e2e.D2H, 1732870000000004, {}, e2e.b64e(hashlib.sha256(b"remote-e2e-v1 frame 4").digest()[:12])),
]


def _jwk(d_b64: str) -> tuple[Any, dict[str, str]]:
    key = e2e.private_from_int(int.from_bytes(e2e.b64d(d_b64), "big"))
    raw = e2e.public_raw(key)
    return key, {"kty": "EC", "crv": "P-256", "d": d_b64, "x": e2e.b64e(raw[1:33]),
                 "y": e2e.b64e(raw[33:])}


def vectors() -> dict[str, Any]:
    host, host_jwk = _jwk(HOST_D)
    device, device_jwk = _jwk(DEVICE_D)
    host_pub, device_pub = e2e.b64e(e2e.public_raw(host)), e2e.b64e(e2e.public_raw(device))
    secret = e2e.shared_secret(host, device_pub)
    key = e2e.pair_key(secret, MACHINE, DEVICE)
    frames = []
    for direction, n, message, nonce in FRAMES:
        sealed = e2e.seal(key, direction, MACHINE, DEVICE, n, message, nonce=e2e.b64d(nonce))
        frames.append({
            "direction": direction, "n": n, "message": message,
            "plaintext_utf8": json.dumps(message, ensure_ascii=False, separators=(",", ":")),
            "aad_utf8": e2e.aad(direction, MACHINE, DEVICE, n).decode(),
            "nonce": sealed["nonce"], "ct": sealed["ct"]})
    return {
        "spec": "docs/remote-sessions-e2e-v0.1.md",
        "version": e2e.VERSION,
        "machine_id": MACHINE,
        "device_id": DEVICE,
        "host_private_jwk": host_jwk,
        "device_private_jwk": device_jwk,
        "host_pub": host_pub,
        "device_pub": device_pub,
        "shared_secret": e2e.b64e(secret),
        "hkdf_salt_utf8": e2e.VERSION,
        "hkdf_info_utf8": f"{MACHINE}|{DEVICE}",
        "pair_key": e2e.b64e(key),
        "frames": frames,
        "pairing": {
            "code": CODE,
            "proof_msg_utf8": f"{e2e.PAIR_VERSION}|{MACHINE}|{DEVICE}|{device_pub}",
            "proof": e2e.pair_proof(CODE, MACHINE, DEVICE, device_pub),
            "sas": e2e.sas(host_pub, device_pub),
        },
    }


def render() -> str:
    return json.dumps(vectors(), ensure_ascii=False, indent=1) + "\n"


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT
    out.write_text(render(), encoding="utf-8")
    print(f"wrote {out}")
