"""A phone a new machine knows from its install command: the plane carries the
sealed keys and the machine's answer, and can change neither."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.remote import e2e, invite, registry, terminal  # noqa: E402
from axor_wrap.remote.devices import Device, Devices, HostKey  # noqa: E402
from axor_wrap.remote.host import Host  # noqa: E402

V = json.loads((Path(__file__).parent / "fixtures" / "invite-v1.json").read_text(encoding="utf-8"))
CODE = V["code"]
MACHINE = "h-test"


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv("AXOR_PROFILES", str(tmp_path / "profiles.json"))


class Phone:
    def __init__(self, n: int) -> None:
        self.id = f"d-{n:016x}"
        self.priv = e2e.new_private()
        self.pub = e2e.b64e(e2e.public_raw(self.priv))
        self.n = e2e.Counter()

    def entry(self) -> dict[str, str]:
        return {"id": self.id, "pub": self.pub, "label": "phone"}

    def key(self, host_pub: str) -> bytes:
        return e2e.pair_key(e2e.shared_secret(self.priv, host_pub), MACHINE, self.id)

    def send(self, host_pub: str, message: dict) -> dict:
        return {"type": "sealed", "from": self.id, "seq": 1,
                **e2e.seal(self.key(host_pub), e2e.D2H, MACHINE, self.id, self.n.next(), message)}

    def read(self, host_pub: str, posted: list[dict]) -> list[dict]:
        return [e2e.open_sealed(self.key(host_pub), e2e.H2D, MACHINE, self.id, f)
                for f in posted if f["type"] == "sealed" and f["to"] == self.id]


class Plane:
    def __init__(self, box: str = "") -> None:
        self.box = box
        self.posted: list[dict] = []
        self.commands: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path == "/v1/runners/invite":
            return {"box": self.box}
        if path.endswith("/up"):
            self.posted.extend(body["frames"])
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": 0}
        return {}


def _host(plane: Plane) -> Host:
    class None_(terminal.WezTerm):
        def available(self) -> bool:
            return False

    return Host(plane, machine=MACHINE, backends=[None_()], load_profiles=lambda: None,
                plaintext=False)


def test_the_vector_the_browser_is_checked_against() -> None:
    assert invite.open_box(CODE, V["box"]) == V["devices"]
    assert invite.seal_box(CODE, V["devices"], e2e.b64d(V["nonce"])) == V["box"]
    d = V["devices"][0]
    assert invite.welcome_proof(CODE, V["machine_id"], d["id"], d["pub"], V["host_pub"]) \
        == V["proof"]


def test_the_code_is_taken_off_the_key() -> None:
    assert invite.split_key(f"ak_x+{CODE}") == ("ak_x", CODE)
    assert invite.split_key("ak_x") == ("ak_x", "")
    assert invite.split_key(None) == (None, "")
    for cut in (f"ak_x+{CODE[:-1]}", "ak_x+"):
        with pytest.raises(ValueError) as said:
            invite.split_key(cut)
        assert CODE[:10] not in str(said.value)


def test_a_box_of_another_code_or_changed_is_refused() -> None:
    other = "A" + CODE[1:]
    changed = e2e.b64e(e2e.b64d(V["box"])[:-1] + b"\x00")
    for code, box in ((other, V["box"]), (CODE, changed), (CODE, ""), (CODE, V["box"][:20])):
        with pytest.raises(e2e.E2EError):
            invite.open_box(code, box)
    bad = invite.seal_box(CODE, [{"id": "d-1", "pub": "x", "label": ""}], bytes(12))
    with pytest.raises(e2e.E2EError):
        invite.open_box(CODE, bad)


def test_a_new_machine_pairs_the_phone_and_the_phone_checks_its_key() -> None:
    phone = Phone(1)
    plane = Plane(invite.seal_box(CODE, [phone.entry()], bytes(12)))
    (device,) = invite.accept(plane, MACHINE, CODE)
    assert (device.rights, device.allow_spawn) == ("control", True)
    host = _host(plane)
    host.tick()
    (said,) = plane.posted[0]["devices"]
    host_pub = said["welcome"]["host_pub"]
    assert host_pub == HostKey().public_b64()
    assert said["welcome"]["proof"] == invite.welcome_proof(CODE, MACHINE, phone.id, phone.pub,
                                                            host_pub)
    assert CODE not in json.dumps(plane.posted)
    # with that key it writes, and the welcome is over
    plane.posted.clear()
    plane.commands = [phone.send(host_pub, {"type": "sync", "id": "c1"})]
    host.poll_inbox()
    assert phone.read(host_pub, plane.posted)[-1]["ok"] is True
    host.tick()
    assert all("welcome" not in d for f in plane.posted if f["type"] == "devices"
               for d in f["devices"])


def _laptop(*devices: Device) -> tuple[Plane, Host, str]:
    for d in devices:
        Devices().add(d)
    plane = Plane()
    host = _host(plane)
    return plane, host, host.host_key.public_b64()


def _device(p: Phone, rights: str = "control", spawn: bool = True) -> Device:
    return Device(id=p.id, label="phone", pub=p.pub, rights=rights, allow_spawn=spawn)


def test_a_laptop_passes_the_code_to_its_other_devices() -> None:
    asks, other, viewer = Phone(1), Phone(2), Phone(3)
    plane, host, pub = _laptop(_device(asks), _device(other), _device(viewer, "view", False))
    plane.commands = [asks.send(pub, {"type": "invite", "id": "c1", "code": CODE})]
    host.poll_inbox()
    (answer,) = [f for f in asks.read(pub, plane.posted) if f["type"] == "result"]
    assert answer["ok"] and answer["id"] == "c1"
    # only those that may do all the asking one may
    assert sorted(d["id"] for d in answer["devices"]) == [asks.id, other.id]
    assert {d["pub"] for d in answer["devices"]} == {asks.pub, other.pub}
    assert {"type": "invite", "code": CODE} in other.read(pub, plane.posted)
    assert all(f["type"] != "invite" for f in viewer.read(pub, plane.posted))
    assert CODE not in json.dumps(plane.posted)
    # one that was off then hears it when it next syncs; after a week nobody does
    plane.posted.clear()
    plane.commands = [other.send(pub, {"type": "sync", "id": "c2"})]
    host.poll_inbox()
    assert {"type": "invite", "code": CODE} in other.read(pub, plane.posted)
    host.invites._clock = lambda: invite.time.time() + invite.KEEP_S + 1
    assert host.invites.of(other.id) == []


def test_who_may_pass_a_code_and_what_is_one() -> None:
    typist, full = Phone(1), Phone(2)
    plane, host, pub = _laptop(_device(typist, "control", False), _device(full))
    plane.commands = [typist.send(pub, {"type": "invite", "id": "c1", "code": CODE}),
                      full.send(pub, {"type": "invite", "id": "c2", "code": "nope"})]
    host.poll_inbox()
    for phone in (typist, full):
        (answer,) = [f for f in phone.read(pub, plane.posted) if f["type"] == "result"]
        assert answer["ok"] is False and "devices" not in answer
    assert host.invites.of(full.id) == []
