"""The console's "Pair a phone": the daemon's loopback API (axor_wrap.remote.local).

A real server on 127.0.0.1 (an ephemeral port), asked as a browser would ask
it; the plane is a fake that hands over what phones answered.
"""
from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("cryptography")

from axor_wrap.remote import e2e, local, registry  # noqa: E402
from axor_wrap.remote.devices import Devices, HostKey  # noqa: E402

PLANE = "https://plane.example"
MACHINE = "h-test"


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))


class Plane:
    """What the phones sent, handed to the laptop's long-poll; its decisions."""

    def __init__(self) -> None:
        self.waiting: list[dict] = []
        self.decisions: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if "/pairings?" in path:
            with self.lock:
                out, self.waiting = self.waiting, []
            if not out:
                time.sleep(0.02)
            return {"requests": out}
        if path.endswith("/decision"):
            with self.lock:
                self.decisions.append((path.split("/")[-2], body["status"]))
            return {}
        return {}


class Phone:
    def __init__(self) -> None:
        self.priv = e2e.new_private()
        self.pub = e2e.b64e(e2e.public_raw(self.priv))
        self.id = "d-" + "ab" * 8

    def answer(self, link: str, pid: str = "p-1", code: str | None = None) -> dict:
        q = {k: v[0] for k, v in parse_qs(urlsplit(link).fragment.split("?", 1)[1]).items()}
        return {"pairing_id": pid, "device_id": self.id, "device_pub": self.pub,
                "label": "Ada's iPhone",
                "proof": e2e.pair_proof(code or q["c"], q["m"], self.id, self.pub)}


@pytest.fixture
def served() -> tuple[local.LocalApi, Plane]:
    plane = Plane()
    api = local.LocalApi(plane, MACHINE, PLANE, devices=Devices(), host_key=HostKey(), window=30)
    assert api.serve((0,))
    yield api, plane
    api.close()


def ask(api: local.LocalApi, method: str, path: str, body: dict | None = None, *,
        origin: str | None = PLANE, host: str | None = None,
        headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict | None]:
    conn = http.client.HTTPConnection("127.0.0.1", api.port, timeout=10)
    h = {"Host": host or f"127.0.0.1:{api.port}", **(headers or {})}
    if origin is not None:
        h["Origin"] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, \
        (json.loads(raw) if raw else None)


def wait_for(api: local.LocalApi, token: str, state: str) -> dict:
    for _ in range(200):
        status, _h, got = ask(api, "GET", f"/v1/local/pair/{token}")
        assert status == 200, got
        if got["state"] == state:
            return got
        time.sleep(0.02)
    raise AssertionError(f"never {state}: {got}")


# ── who may ask ──────────────────────────────────────────────────────────────
def test_only_the_planes_page_is_answered(served: tuple) -> None:
    api, _ = served
    status, headers, got = ask(api, "GET", "/v1/local/hello")
    assert status == 200 and headers["access-control-allow-origin"] == PLANE
    assert got["machine_id"] == MACHINE and got["plane"] == PLANE and got["devices"] == []
    assert "key" not in json.dumps(got).lower()
    # another web page, or no page at all: refused, with nothing it could read
    for origin in ("https://evil.example", "https://plane.example.evil.example", "null", None):
        status, headers, _ = ask(api, "GET", "/v1/local/hello", origin=origin)
        assert status == 403 and "access-control-allow-origin" not in headers, origin
    # a name rebound to 127.0.0.1 (DNS rebinding) is not this server
    status, headers, _ = ask(api, "GET", "/v1/local/hello", host=f"evil.example:{api.port}")
    assert status == 421 and "access-control-allow-origin" not in headers


def test_the_preflight_answers_private_network_access_for_the_plane_only(served: tuple) -> None:
    api, _ = served
    pna = {"Access-Control-Request-Method": "POST",
           "Access-Control-Request-Headers": "content-type",
           "Access-Control-Request-Private-Network": "true"}
    status, headers, _ = ask(api, "OPTIONS", "/v1/local/pair", headers=pna)
    assert status == 204
    assert headers["access-control-allow-private-network"] == "true"
    assert headers["access-control-allow-origin"] == PLANE
    assert "POST" in headers["access-control-allow-methods"]
    assert "content-type" in headers["access-control-allow-headers"].lower()
    status, headers, _ = ask(api, "OPTIONS", "/v1/local/pair", origin="https://evil.example",
                             headers=pna)
    assert status == 403 and "access-control-allow-private-network" not in headers


def test_a_pairing_starts_only_from_json(served: tuple) -> None:
    """A form post skips the preflight: it is refused, and starts nothing."""
    api, plane = served
    status, _h, _ = ask(api, "POST", "/v1/local/pair", {},
                        headers={"Content-Type": "text/plain"})
    assert status == 415
    status, _h, _ = ask(api, "POST", "/v1/local/pair", {}, origin="https://evil.example")
    assert status == 403
    assert api._job is None


# ── the pairing ──────────────────────────────────────────────────────────────
def test_the_page_pairs_a_phone_with_the_persons_yes(served: tuple) -> None:
    api, plane = served
    status, headers, started = ask(api, "POST", "/v1/local/pair", {})
    assert status == 201 and headers["access-control-allow-origin"] == PLANE
    link, token = started["link"], started["pairing"]
    assert link.startswith(f"{PLANE}/#/sessions/pair?") and started["machine_id"] == MACHINE
    q = parse_qs(urlsplit(link).fragment.split("?", 1)[1])
    assert q["k"] == [HostKey().public_b64()]      # the laptop's own key, never the plane's
    assert wait_for(api, token, "waiting")["expires_in"] > 0

    phone = Phone()
    plane.waiting.append(phone.answer(link))
    shown = wait_for(api, token, "confirm")
    assert shown["sas"] == e2e.sas(HostKey().public_b64(), phone.pub)
    assert shown["label"] == "Ada's iPhone"
    assert plane.decisions == []                     # nothing until the person says yes

    status, _h, got = ask(api, "POST", f"/v1/local/pair/{token}/confirm", {"yes": True})
    assert status == 200 and got["state"] == "paired" and got["device_id"] == phone.id
    assert plane.decisions == [("p-1", "approved")]
    saved = Devices().load()[phone.id]
    assert (saved.pub, saved.rights, saved.allow_spawn) == (phone.pub, "control", True)
    assert ask(api, "GET", "/v1/local/hello")[2]["devices"][0]["id"] == phone.id

    # the code is used once: another answer is not taken, the token decides nothing more
    plane.waiting.append(Phone().answer(link, pid="p-2"))
    time.sleep(0.2)
    status, _h, _ = ask(api, "POST", f"/v1/local/pair/{token}/confirm", {"yes": True})
    assert status == 409
    assert plane.decisions == [("p-1", "approved")] and len(Devices().load()) == 1


def test_a_wrong_code_is_refused_and_a_no_pairs_nothing(served: tuple) -> None:
    api, plane = served
    started = ask(api, "POST", "/v1/local/pair", {})[2]
    token, link = started["pairing"], started["link"]
    phone = Phone()
    plane.waiting.append(phone.answer(link, pid="p-1", code="WRONGCODE1"))
    for _ in range(100):
        if plane.decisions:
            break
        time.sleep(0.02)
    assert plane.decisions == [("p-1", "rejected")]
    assert wait_for(api, token, "waiting")
    plane.waiting.append(phone.answer(link, pid="p-2"))
    wait_for(api, token, "confirm")
    status, _h, got = ask(api, "POST", f"/v1/local/pair/{token}/confirm", {"yes": False})
    assert status == 200 and got["state"] == "waiting"
    assert plane.decisions[-1] == ("p-2", "rejected") and Devices().load() == {}


def test_a_new_pairing_ends_the_old_code(served: tuple) -> None:
    api, plane = served
    first = ask(api, "POST", "/v1/local/pair", {})[2]
    second = ask(api, "POST", "/v1/local/pair", {})[2]
    assert first["link"] != second["link"]
    assert ask(api, "GET", f"/v1/local/pair/{first['pairing']}")[0] == 404
    # a phone with the first code is not paired by the second
    plane.waiting.append(Phone().answer(first["link"]))
    for _ in range(100):
        if plane.decisions:
            break
        time.sleep(0.02)
    assert plane.decisions == [("p-1", "rejected")]
    assert ask(api, "GET", f"/v1/local/pair/{second['pairing']}")[2]["state"] == "waiting"


def test_the_code_runs_out(tmp_path: Path) -> None:
    plane = Plane()
    api = local.LocalApi(plane, MACHINE, PLANE, window=0.3)
    assert api.serve((0,))
    try:
        token = ask(api, "POST", "/v1/local/pair", {})[2]["pairing"]
        assert wait_for(api, token, "expired")["expires_in"] == 0
    finally:
        api.close()


def test_the_port_is_recorded_for_this_user(served: tuple) -> None:
    api, _ = served
    rec = json.loads(local.record_path().read_text(encoding="utf-8"))
    assert rec["port"] == api.port
    import os
    import stat

    if os.name != "nt":
        assert stat.S_IMODE(local.record_path().stat().st_mode) == 0o600
    api.close()
    assert not local.record_path().exists()


def test_a_taken_port_moves_to_the_next() -> None:
    a = local.LocalApi(Plane(), MACHINE, PLANE)
    assert a.serve((0,))
    b = local.LocalApi(Plane(), MACHINE, PLANE)
    try:
        assert b.serve((a.port, 0)) not in (0, a.port)
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize(("url", "origin"), [
    ("https://Plane.Example/", "https://plane.example"),
    ("https://plane.example:443", "https://plane.example"),
    ("http://localhost:5173", "http://localhost:5173"),
    ("plane.example", ""),
])
def test_the_planes_origin(url: str, origin: str) -> None:
    assert local.origin_of(url) == origin


# ── the browser on this laptop ───────────────────────────────────────────────
def _browser() -> tuple[object, str, str]:
    priv = e2e.new_private()
    return priv, "d-" + "cd" * 8, e2e.b64e(e2e.public_raw(priv))


def test_the_laptops_own_browser_pairs_itself_with_no_code(served: tuple) -> None:
    api, plane = served
    priv, device_id, pub = _browser()
    status, headers, got = ask(api, "POST", "/v1/local/self-pair",
                               {"device_id": device_id, "device_pub": pub, "label": "Linux · Chrome"})
    assert status == 201 and headers["access-control-allow-origin"] == PLANE
    # this laptop's own key, over loopback: the pair key both sides derive is the same
    assert got["machine_id"] == MACHINE and got["host_pub"] == HostKey().public_b64()
    browser_key = e2e.pair_key(e2e.shared_secret(priv, got["host_pub"]), MACHINE, device_id)
    host_key = e2e.pair_key(e2e.shared_secret(HostKey().private(), pub), MACHINE, device_id)
    assert browser_key == host_key
    # paired as a scanned pairing ends: everything, at once
    saved = Devices().load()[device_id]
    assert (saved.pub, saved.label, saved.rights, saved.allow_spawn, saved.kind) == \
        (pub, "Linux · Chrome", "control", True, "browser")
    assert got["device"] == saved.public() and "pub" not in got["device"]
    assert ask(api, "GET", "/v1/local/hello")[2]["devices"][0]["id"] == device_id
    # the plane was asked nothing: there is no code, and no decision to relay
    assert plane.decisions == []


def test_self_pairing_is_refused_to_any_other_page(served: tuple) -> None:
    api, _ = served
    _priv, device_id, pub = _browser()
    body = {"device_id": device_id, "device_pub": pub, "label": "x"}
    for origin in ("https://evil.example", "https://plane.example.evil.example", "null", None):
        status, headers, _ = ask(api, "POST", "/v1/local/self-pair", body, origin=origin)
        assert status == 403 and "access-control-allow-origin" not in headers, origin
    status, _h, _ = ask(api, "POST", "/v1/local/self-pair", body, host=f"evil.example:{api.port}")
    assert status == 421
    # a form post would skip the preflight
    status, _h, _ = ask(api, "POST", "/v1/local/self-pair", body, headers={"Content-Type": "text/plain"})
    assert status == 415
    assert Devices().load() == {}


@pytest.mark.parametrize("body", [
    {"device_id": "phone-1", "device_pub": "x"},
    {"device_id": "d-" + "cd" * 8, "device_pub": "not-a-key"},
    {"device_id": "d-" + "cd" * 8},
    {"device_id": ["d-" + "cd" * 8], "device_pub": 5},
])
def test_self_pairing_takes_only_a_device_id_and_a_real_key(served: tuple, body: dict) -> None:
    api, _ = served
    status, _h, got = ask(api, "POST", "/v1/local/self-pair", body)
    assert status == 400 and got["error"]
    assert Devices().load() == {}
