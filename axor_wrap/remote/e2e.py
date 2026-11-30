"""End-to-end encryption between this laptop and its owner's paired devices.

The control plane relays what passes between them: a relay or backend that
is compromised can read none of it, nor forge it. Not so a plane that serves
altered code: the pairing page and the browser's code come from the plane,
so whoever controls what it serves controls the browser's end. Spec: the control plane's docs/remote-sessions-e2e-v0.1.md
(with test vectors in test-vectors/remote-e2e-v1.json, which the browser
implementation is checked against).

Only standard, high-level primitives from ``cryptography``: ECDH P-256,
HKDF-SHA256, AES-256-GCM, HMAC-SHA256. Nothing hand-rolled.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

VERSION = "axor-remote-v1"
PAIR_VERSION = "axor-pair-v1"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # base32-ish, no 0/O/1/I
CODE_LEN = 10                                         # ~50 bits
H2D, D2H = "h2d", "d2h"
H2P = "h2p"          # a push notice: same key and counter, never a valid feed frame


class E2EError(ValueError):
    """A frame that does not open, or a proof that does not hold."""


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    if not isinstance(text, str):
        raise E2EError("not base64 text")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise E2EError("not base64url") from exc


def _ec():  # noqa: ANN202 - the cryptography module, imported late
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError as exc:      # pragma: no cover - the install hint
        raise RuntimeError("remote sessions need `cryptography`: "
                           "pip install 'axor-wrap[remote]'") from exc
    return ec


# ── keys ─────────────────────────────────────────────────────────────────────
def new_private() -> Any:  # noqa: ANN401 - EllipticCurvePrivateKey
    ec = _ec()
    return ec.generate_private_key(ec.SECP256R1())


def private_from_int(value: int) -> Any:  # noqa: ANN401 - for test vectors
    ec = _ec()
    return ec.derive_private_key(value, ec.SECP256R1())


def private_to_pem(key: Any) -> str:  # noqa: ANN401
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def private_from_pem(text: str) -> Any:  # noqa: ANN401
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(text.encode(), password=None)


def public_raw(key: Any) -> bytes:  # noqa: ANN401 - private or public key
    from cryptography.hazmat.primitives import serialization

    pub = key.public_key() if hasattr(key, "public_key") else key
    return pub.public_bytes(serialization.Encoding.X962,
                            serialization.PublicFormat.UncompressedPoint)


def public_from_b64(text: str) -> Any:  # noqa: ANN401
    ec = _ec()
    raw = b64d(text)
    if len(raw) != 65 or raw[0] != 4:
        raise E2EError("a public key is an uncompressed P-256 point (65 bytes)")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise E2EError("not a point on P-256") from exc


def shared_secret(private: Any, peer_pub_b64: str) -> bytes:  # noqa: ANN401
    ec = _ec()
    return private.exchange(ec.ECDH(), public_from_b64(peer_pub_b64))


def pair_key(secret: bytes, machine_id: str, device_id: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=VERSION.encode(),
                info=f"{machine_id}|{device_id}".encode()).derive(secret)


# ── pairing ──────────────────────────────────────────────────────────────────
def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def pair_proof(code: str, machine_id: str, device_id: str, device_pub_b64: str) -> str:
    msg = f"{PAIR_VERSION}|{machine_id}|{device_id}|{device_pub_b64}".encode()
    return hmac.new(code.encode(), msg, hashlib.sha256).hexdigest()


def check_proof(code: str, machine_id: str, device_id: str, device_pub_b64: str,
                proof: str) -> bool:
    want = pair_proof(code, machine_id, device_id, device_pub_b64)
    return isinstance(proof, str) and hmac.compare_digest(want, proof.lower())


def sas(host_pub_b64: str, device_pub_b64: str) -> str:
    digest = hashlib.sha256(b64d(host_pub_b64) + b64d(device_pub_b64)).hexdigest()[:8].upper()
    return f"{digest[:4]}-{digest[4:]}"


# ── frames ───────────────────────────────────────────────────────────────────
def aad(direction: str, machine_id: str, device_id: str, n: int) -> bytes:
    return f"{VERSION}|{direction}|{machine_id}|{device_id}|{n}".encode()


def seal(key: bytes, direction: str, machine_id: str, device_id: str, n: int,
         message: dict[str, Any], nonce: bytes | None = None) -> dict[str, Any]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12) if nonce is None else nonce
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    ct = AESGCM(key).encrypt(nonce, body, aad(direction, machine_id, device_id, n))
    return {"n": n, "nonce": b64e(nonce), "ct": b64e(ct)}


def open_sealed(key: bytes, direction: str, machine_id: str, device_id: str,
                frame: dict[str, Any]) -> dict[str, Any]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    n = frame.get("n")
    if not isinstance(n, int) or isinstance(n, bool):
        raise E2EError("a sealed frame carries its counter `n`")
    nonce = b64d(frame.get("nonce", ""))
    if len(nonce) != 12:
        raise E2EError("the nonce is 12 bytes")
    try:
        body = AESGCM(key).decrypt(nonce, b64d(frame.get("ct", "")),
                                   aad(direction, machine_id, device_id, n))
    except InvalidTag as exc:
        raise E2EError("the frame does not open with this pair's key") from exc
    try:
        message = json.loads(body)
    except ValueError as exc:
        raise E2EError("the frame opened to something that is not JSON") from exc
    if not isinstance(message, dict):
        raise E2EError("the frame opened to something that is not an object")
    return message


@dataclass
class Counter:
    """Microseconds since the epoch, never repeating, never going back."""

    last: int = 0
    # the host seals from its tick and its inbox thread at once
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def next(self) -> int:
        with self._lock:
            self.last = max(time.time_ns() // 1000, self.last + 1)
            return self.last
