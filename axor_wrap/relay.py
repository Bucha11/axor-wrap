"""Asking a colleague's computer through the control plane both are connected
to: neither opens a port, and no VPN is needed.

The computer that does the work keeps a request to the plane open
(:class:`Box`); whoever asks it posts there (:func:`transport`). The plane
carries both and reads neither: a question is sealed to a key of the swarm
asked, with a key made for that question alone, and the answer to the same
key. It sees who asks whom, when, and how much. What passes inside is what
passes over a direct address, signed by either swarm's own key
(axor_core.federation.peer_http), so one who holds the plane can lose it or
delay it, and cannot make it up.

An address is ``axor:<the swarm's public key>.<its sealing key>``. Only who
signs with the first takes what is asked there.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from axor_wrap.remote import e2e

log = logging.getLogger(__name__)
SCHEME = "axor:"
ADDRESS = r"axor:[0-9a-f]{64}\.[A-Za-z0-9_-]{87}"
VERSION = "axor-relay-v1"
MOST = 1 << 20               # of one question or answer, as over a direct address
WAIT_S, AGAIN_S, SLOWEST_S = 20.0, 1.0, 30.0
AT_ONCE = 16
POLL_S = 5.0                 # how often a result is asked for through the plane
_ASKS = re.compile(r"/card|/tasks(?:/[A-Za-z0-9._:-]{1,200}){0,3}")


def _private(sk: str) -> Any:  # noqa: ANN401
    """The swarm's sealing key, made from its federation key: one secret to keep."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551       # P-256
    raw = HKDF(algorithm=hashes.SHA256(), length=48, salt=VERSION.encode(), info=b"seal").derive(bytes.fromhex(sk))
    return e2e.private_from_int(int.from_bytes(raw, "big") % (order - 1) + 1)


def address(sk: str) -> str:
    """Where the swarm of this federation key is asked."""
    from axor_core.federation import org as fo

    return f"{SCHEME}{fo.public_of(sk)}.{e2e.b64e(e2e.public_raw(_private(sk)))}"


def is_one(url: str) -> bool:
    return url.startswith(SCHEME)


def said(url: str) -> str:
    """An address for a person."""
    return "through the console, sealed so that it cannot be read there" if is_one(url) else f"at {url}"


def _key(secret: bytes, box: str, eph: str) -> bytes:
    return e2e.pair_key(secret, f"{VERSION}|{box}", eph)


def _once(box: str, sk: str) -> dict[str, Any]:
    """That we are the swarm of ``box``, now."""
    from axor_core.federation.signing import Ed25519Signer

    at = int(time.time())
    return {"at": at, "sig": Ed25519Signer(bytes.fromhex(sk)).sign(f"{VERSION}|{box}|{at}".encode()).hex()}


# ── who asks ──

def transport(gateway: Any, peer: str, url: str, *, call: Callable | None = None, **more: Any) -> Any:  # noqa: ANN401
    """Our side of tasks to ``peer``, at a direct address or through the plane."""
    from axor_core.federation.peer_http import HttpPeerTransport, PeerRefused

    if not is_one(url):
        return HttpPeerTransport(gateway, peer, url, **more)
    if not re.fullmatch(ADDRESS, url):
        raise PeerRefused("this is no address of a computer")
    box, _, seal_to = url[len(SCHEME):].partition(".")

    class Through(HttpPeerTransport):
        def _call(self, method: str, path: str, body: Any = None) -> Any:  # noqa: ANN401
            from axor_wrap.worker import WorkerError

            asked = {"method": method, "path": path, "body": body}
            if len(json.dumps(asked)) > MOST:
                raise PeerRefused("too much for one message")
            own = e2e.new_private()
            eph = e2e.b64e(e2e.public_raw(own))
            key = _key(e2e.shared_secret(own, seal_to), box, eph)
            try:
                got = (call or _plane())("POST", f"/v1/relay/{box}/ask", {"eph": eph, **e2e.seal(key, "ask", box, eph, 0, asked)})
                answer = e2e.open_sealed(key, "answer", box, eph, got)
            except WorkerError as exc:
                refused = PeerRefused({404: "their computer is not connected to the console now",
                                   504: "their computer did not answer in time"}.get(exc.status or 0, f"the console: {exc}"))
                refused.away = exc.status in (None, 404, 429, 500, 502, 503, 504)      # it may be back in a while
                raise refused from exc
            except (e2e.E2EError, AttributeError, TypeError) as exc:
                raise PeerRefused(f"an answer that is not theirs: {exc}") from exc
            code, said = answer.get("code"), answer.get("body")
            if not isinstance(code, int) or code >= 400:
                raise PeerRefused(f"{code} {said.get('refused', '') if isinstance(said, dict) else ''}".strip())
            return said

    return Through(gateway, peer, url, **more)


def _plane() -> Callable:
    from axor_wrap import keys as kk

    try:
        return kk._plane()
    except SystemExit as exc:
        from axor_core.federation.peer_http import PeerRefused

        raise PeerRefused(str(exc)) from None


# ── who is asked ──

class Box:
    """What is asked of the swarm of ``sk`` through the plane, handed to its
    gateway at ``local`` (this computer alone reaches it), and answered."""

    def __init__(self, sk: str, local: str, call: Callable, *, sleep: Callable[[float], Any] | None = None) -> None:
        from axor_core.federation import org as fo

        self.sk, self.local, self.call, self.box, self.private = sk, local, call, fo.public_of(sk), _private(sk)
        self.over = threading.Event()
        self.sleep = sleep or self.over.wait
        self.free = threading.BoundedSemaphore(AT_ONCE)
        # not through a proxy: it is this computer
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    def run(self) -> None:
        failed, told = 0, ""
        while not self.over.is_set():
            try:
                got = self.call("POST", f"/v1/relay/{self.box}/take", {**_once(self.box, self.sk), "wait": WAIT_S})
                asks = got["asks"]
            except Exception as exc:  # noqa: BLE001 - the plane is away: asked again
                failed += 1
                if str(exc) != told:
                    told = str(exc)
                    log.warning("nothing can be asked through the console now: %s", told[:300])
                self.sleep(min(SLOWEST_S, AGAIN_S * 2 ** min(failed, 6)))
                continue
            if told:
                log.info("the console is reached again")
            failed, told = 0, ""
            for ask in asks:
                self.free.acquire()
                threading.Thread(target=self._one, args=(ask,), daemon=True).start()

    def _one(self, ask: dict[str, Any]) -> None:
        try:
            eph = ask["eph"]
            key = _key(e2e.shared_secret(self.private, eph), self.box, eph)
            code, body = self._here(e2e.open_sealed(key, "ask", self.box, eph, ask))
            self.call("POST", f"/v1/relay/{self.box}/answer", {
                **_once(self.box, self.sk), "id": ask["id"], **e2e.seal(key, "answer", self.box, eph, 1, {"code": code, "body": body})})
        except Exception as exc:  # noqa: BLE001 - one that does not open or was given up is no reason to stop
            log.warning("a question through the console was not answered: %s", str(exc)[:300])
        finally:
            self.free.release()

    def _here(self, asked: dict[str, Any]) -> tuple[int, Any]:
        method, path, body = asked.get("method"), asked.get("path"), asked.get("body")
        if method not in ("GET", "POST") or not isinstance(path, str) or not _ASKS.fullmatch(path):
            return 404, {"refused": "no such route"}
        req = urllib.request.Request(self.local + path, method=method, headers={"Content-Type": "application/json"},
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with self.open(req, timeout=WAIT_S) as resp:
                return resp.status, json.loads(resp.read(MOST))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read(MOST))
            except ValueError:
                return exc.code, {}
