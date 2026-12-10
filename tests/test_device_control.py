"""Approve from the phone: a device paired with this laptop with control
allows a refused call once, pauses, resumes, stops, or limits a session's
agent — its sealed command carried by the laptop's host to the session's own
sidecar, which opens it with the laptop's key and checks it again. No operator
key. A watching device, an unpaired one, a replayed, forged or clear frame and
anything else that reaches the sidecar's socket do nothing, and the plane
learns only the outcome."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.agents import client  # noqa: E402
from axor_wrap.agents.events import parse_event  # noqa: E402
from axor_wrap.agents.sidecar import Sidecar, call_key  # noqa: E402
from axor_wrap.remote import registry  # noqa: E402
from axor_wrap.remote.devices import Device, Devices, HostKey  # noqa: E402

from tests.test_allow_once import CMD, _Link, bash, ev  # noqa: E402
from tests.test_remote_e2e import MACHINE, Phone, Plane, Runner, _host  # noqa: E402

SID = "codex:s1"


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv("AXOR_PROFILES", str(tmp_path / "profiles.json"))
    monkeypatch.setattr("axor_wrap.agents.sidecar.NOTES_TTL", 0.0)
    monkeypatch.setattr("axor_wrap.agents.sidecar.HOLD_SECONDS", 0.0)
    registry.record(parse_event("codex", {"hook_event_name": "Stop", "session_id": "s1",
                                          "cwd": str(tmp_path)}), {"HOME": "/h"})


def _car() -> Sidecar:
    # pinned operator keys: the signed posture, where a plane's unsigned allow is ignored
    link = _Link()
    return Sidecar("/repo", enforce=True, link_factory=lambda n: link,
                   operator_keys={"op_ui": "00" * 32})


def _phone(rights: str = "control") -> Phone:
    phone = Phone(HostKey().public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=rights))
    return phone


def _carried(phone: Phone, command: dict) -> dict:
    """What the host hands the sidecar for a frame it took: the frame itself."""
    envelope = phone.send(command)
    assert Devices().accept_counter(phone.id, envelope["n"])    # the host's own check
    return {"machine": MACHINE, "sealed": {k: envelope[k] for k in ("from", "n", "nonce", "ct")}}


def _allow(**over: object) -> dict:
    return {"type": "allow_once", "session": SID, "ask": 7, "tool": "bash",
            "args_hash": call_key("bash", {"command": CMD}), "detail": CMD, **over}


# ── the sidecar ──────────────────────────────────────────────────────────────
def test_a_paired_devices_allow_lets_exactly_that_call_through_once() -> None:
    car, phone = _car(), _phone()
    assert car.handle(bash(CMD, "t1"))["allow"] is False
    got = car.device(_carried(phone, _allow()))
    assert got == {"act": "allow_once", "ask": 7, "ok": True, "node_id": next(iter(car.by_node))}
    # the agent is told, by this sidecar, at its next step
    told = car.handle(ev("PostToolUse", tool_name="Bash", tool_input={"command": "ls"},
                         tool_use_id="t0", tool_response="ok"))
    assert "allowed once from iPhone" in told["note"] and CMD in told["note"]
    assert "allowed once from iPhone" in told["user_message"]
    assert car.handle(bash(CMD, "t2"))["allow"] is True
    assert car.handle(bash(CMD, "t3"))["allow"] is False          # once
    # the same ask allowed again, in a new frame: taken once
    assert car.device(_carried(phone, _allow()))["ok"] is False
    assert car.handle(bash(CMD, "t4"))["allow"] is False


@pytest.mark.parametrize("over", [
    {"detail": "ls"},                                   # not the call the person saw
    {"args_hash": call_key("bash", {"command": "rm -rf /"})},   # another call
    {"tool": "write"},
    {"session": "codex:other"},                         # another session
])
def test_an_allow_for_a_call_nobody_asked_about_lets_nothing_through(over: dict) -> None:
    car, phone = _car(), _phone()
    car.handle(bash(CMD, "t1"))
    assert car.device(_carried(phone, _allow(**over)))["ok"] is False
    assert car.handle(bash(CMD, "t2"))["allow"] is False


def test_nothing_but_the_devices_own_sealed_frame_is_carried_out() -> None:
    """The sidecar's socket is this user's, and so the agent's: what reaches
    it must be a frame only the device could seal, sent last, with control."""
    car, phone = _car(), _phone()
    car.handle(bash(CMD, "t1"))
    # what an agent could write: the command in the clear, or the old shape
    assert car.device({"machine": MACHINE, "act": "allow_once", **_allow()})["ok"] is False
    assert car.device({"machine": MACHINE, "sealed": _allow()})["ok"] is False
    # sealed with a key that is not the device's
    stranger = Phone(HostKey().public_b64(), phone.id)
    env = stranger.send(_allow())
    Devices().accept_counter(phone.id, env["n"])
    assert "does not open" in car.device({"machine": MACHINE, "sealed": env})["error"]
    # the device's own frame, for another machine
    assert car.device({**_carried(phone, _allow()), "machine": "h-other"})["ok"] is False
    # an older frame of the device's, sent again after a newer one
    old = _carried(phone, _allow())
    _carried(phone, {"type": "sync"})
    assert "old command" in car.device(old)["error"]
    # the newest one twice: once
    new = _carried(phone, {"type": "hold", "session": SID, "state": "paused"})
    assert car.device(new)["ok"] is True
    assert car.device(new)["ok"] is False
    # a watching device
    Devices().grant(phone.id, "view")
    assert "may not" in car.device(_carried(phone, _allow()))["error"]
    assert car.handle(bash(CMD, "t2"))["allow"] is False


def test_pause_resume_and_stop_from_a_paired_device_hold_the_agent() -> None:
    car, phone = _car(), _phone()
    assert car.handle(bash("ls", "t1"))["allow"] is True

    def hold(state: str) -> dict:
        return car.device(_carried(phone, {"type": "hold", "session": SID, "state": state}))

    assert hold("paused")["state"] == "paused"
    out = car.handle(bash("ls", "t2"))
    assert out["allow"] is False and "paused this agent from their paired device" in out["reason"]
    assert hold("running")["state"] == "running"
    assert car.handle(bash("ls", "t3"))["allow"] is True
    assert hold("stopped") == {"act": "stop", "ok": True, "node_id": next(iter(car.by_node)),
                               "state": "stopped"}
    out = car.handle(bash("ls", "t4"))
    assert out["allow"] is False and out.get("halt") is True
    assert hold("running")["ok"] is False                       # a stop stands
    assert car.handle(bash("ls", "t5"))["allow"] is False


def test_a_calls_limit_from_a_paired_device_counts_from_now() -> None:
    car, phone = _car(), _phone()
    car.handle(bash("ls", "t1"))

    def cap(more: object) -> dict:
        return car.device(_carried(phone, {"type": "cap", "session": SID, "more": more}))

    got = cap(1)
    assert got["ok"] and got["act"] == "cap" and got["cap"] == got["calls"] + 1
    assert car.handle(bash("ls", "t2"))["allow"] is True
    out = car.handle(bash("ls", "t3"))
    assert out["allow"] is False and "paired device" in out["reason"]
    assert cap(50)["cap"] == got["cap"]                 # a higher one does not raise it
    assert cap("lots")["ok"] is False
    assert cap(None)["act"] == "uncap"
    assert car.handle(bash("ls", "t4"))["allow"] is True


# ── the host: the device's sealed command, its rights, its counter ───────────
def _laptop(monkeypatch: pytest.MonkeyPatch, rights: str = "control"):
    car = _car()
    car.handle(bash(CMD, "t1"))                         # refused, asked
    carried: list[tuple[str, dict]] = []

    def device(cwd: str, message: dict) -> dict:
        carried.append((cwd, message))
        return car.device(json.loads(json.dumps(message)))

    monkeypatch.setattr(client, "device", device)
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=rights))
    host.snapshot()
    return car, host, plane, phone, carried


def test_the_host_hands_a_control_devices_allow_over_and_tells_the_plane_only_the_outcome(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    car, host, plane, phone, carried = _laptop(monkeypatch)
    envelope = phone.send({**_allow(), "id": "c1"}, seq=1)
    plane.commands = [envelope]
    host.poll_inbox()
    (result,) = phone.read(plane.posted)
    assert result["ok"] is True and result["id"] == "c1"
    # the frame itself, as sealed: the sidecar opens it
    assert carried == [(str(tmp_path), {"machine": MACHINE, "sealed": {
        k: envelope[k] for k in ("from", "n", "nonce", "ct")}})]
    node = next(iter(car.by_node))
    control = [f for f in plane.posted if f["type"] == "control"]
    assert control == [{"type": "control", "act": "allow_once", "node": node,
                        "device": phone.id, "label": "iPhone", "ask": 7}]
    assert CMD not in json.dumps(control)                 # what the call was stays sealed
    # the plane's record goes out before the device's answer
    kinds = [f["type"] for f in plane.posted]
    assert kinds.index("control") < kinds.index("sealed")
    assert car.handle(bash(CMD, "t2"))["allow"] is True


def test_pause_stop_and_a_limit_go_through_the_host_too(monkeypatch: pytest.MonkeyPatch) -> None:
    car, host, plane, phone, _ = _laptop(monkeypatch)
    plane.commands = [phone.send({"type": "hold", "session": SID, "state": "paused",
                                  "ask": 7, "id": "p1"}, seq=1)]
    host.poll_inbox()
    assert phone.read(plane.posted)[0]["ok"] is True
    assert [f for f in plane.posted if f["type"] == "control"][0]["ask"] == 7
    assert car.handle(bash("ls", "t9"))["allow"] is False
    plane.commands = [phone.send({"type": "hold", "session": SID, "state": "stopped"}, seq=2),
                      phone.send({"type": "cap", "session": SID, "more": 20}, seq=3)]
    host.poll_inbox()
    acts = [f for f in plane.posted if f["type"] == "control"]
    assert [f["act"] for f in acts] == ["pause", "stop", "cap"]
    assert isinstance(acts[-1]["cap"], int)
    assert car.handle(bash("ls", "t10")).get("halt") is True


def test_a_watching_device_cannot_allow_or_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    car, host, plane, phone, carried = _laptop(monkeypatch, rights="view")
    plane.commands = [phone.send(_allow(), seq=1),
                      phone.send({"type": "hold", "session": SID, "state": "stopped"}, 2)]
    host.poll_inbox()
    results = phone.read(plane.posted)
    assert [r["ok"] for r in results] == [False, False]
    assert "Pair a phone" in results[0]["error"]
    assert carried == [] and not [f for f in plane.posted if f["type"] == "control"]
    assert car.handle(bash(CMD, "t2"))["allow"] is False


def test_the_plane_cannot_allow_replay_or_speak_for_an_unpaired_device(
        monkeypatch: pytest.MonkeyPatch) -> None:
    car, host, plane, phone, carried = _laptop(monkeypatch)
    # in the clear, as the plane could write it: not carried out
    plane.commands = [{"type": "allow_once", "session": SID, "tool": "bash",
                       "args_hash": call_key("bash", {"command": CMD}), "detail": CMD}]
    host.poll_inbox()
    # a device never paired here: no answer at all
    stranger = Phone(host.host_key.public_b64(), "d-fedcba9876543210")
    plane.commands = [stranger.send(_allow(), seq=2)]
    host.poll_inbox()
    assert carried == [] and plane.posted == []
    # the phone's own command, replayed: carried once
    envelope = phone.send({"type": "hold", "session": SID, "state": "paused"}, seq=3)
    plane.commands = [envelope]
    host.poll_inbox()
    plane.commands = [envelope]
    host.poll_inbox()
    assert len(carried) == 1
    assert car.handle(bash(CMD, "t2"))["allow"] is False


def test_a_session_with_no_sidecar_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _, host, plane, phone, _ = _laptop(monkeypatch)

    def nobody(cwd: str, message: dict) -> dict:
        raise FileNotFoundError(cwd)

    monkeypatch.setattr(client, "device", nobody)
    plane.commands = [phone.send(_allow(), seq=1)]
    host.poll_inbox()
    (result,) = phone.read(plane.posted)
    assert result["ok"] is False and "Axor does not run for this session" in result["error"]
    assert not [f for f in plane.posted if f["type"] == "control"]


def test_the_sidecar_is_found_where_the_agents_terminal_put_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AXOR_SIDECAR_SOCKET", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    with pytest.raises(FileNotFoundError):
        client.device(str(tmp_path), {"machine": MACHINE})
    asked: list[tuple[str, dict]] = []
    monkeypatch.setattr(client, "_request", lambda path, msg, t: asked.append((path, msg)) or {})
    path = Path(client.socket_path(client.workspace_root(str(tmp_path))))
    path.write_text("")
    client.device(str(tmp_path), {"machine": MACHINE})
    assert asked == [(str(path), {"op": "device", "machine": MACHINE})]


@pytest.mark.skipif(os.name == "nt", reason="a unix socket")
def test_a_pause_reaches_a_running_sidecar_over_its_socket(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's way in, end to end: the workspace's sidecar answers `device`
    on its socket, and the agent's next call is held."""
    import asyncio
    import threading
    import time

    from axor_wrap.agents import sidecar as sidecar_mod

    path = str(tmp_path / "s.sock")
    monkeypatch.setenv("AXOR_SIDECAR_SOCKET", path)
    monkeypatch.setenv("AXOR_PLANE_URL", "")
    threading.Thread(target=lambda: asyncio.run(sidecar_mod.serve(str(tmp_path), path, idle=5)),
                     daemon=True).start()
    deadline = time.time() + 5
    while not os.path.exists(path) and time.time() < deadline:
        time.sleep(0.05)
    phone = _phone()
    call = parse_event("codex", {"session_id": "s1", "cwd": str(tmp_path),
                                 "hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "tool_input": {"command": "ls"}, "tool_use_id": "t1"})
    assert client._request(path, call.to_wire(), 10)["allow"] is True
    got = client.device(str(tmp_path), _carried(phone, {"type": "hold", "session": SID,
                                                       "state": "paused"}))
    assert got["ok"] is True and got["act"] == "pause"
    held = client._request(path, {**call.to_wire(), "tool_use_id": "t2"}, 30)
    assert held["allow"] is False and "paused" in held["reason"]
