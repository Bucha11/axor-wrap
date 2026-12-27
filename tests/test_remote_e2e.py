"""Phase 1.2: what a paired device sees is sealed for it alone, and the relay
can neither read it nor forge a command (docs/remote-sessions-e2e-v0.1.md).

The phone here is played by the same e2e functions, from the device's side.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.agents.events import parse_event  # noqa: E402
from axor_wrap import machine as machine_mod  # noqa: E402
from axor_wrap.remote import team
from axor_wrap.remote import e2e, registry, terminal  # noqa: E402
from axor_wrap.remote.devices import Device, Devices, HostKey  # noqa: E402
from axor_wrap.remote.host import Host  # noqa: E402
from axor_wrap.remote.pairing import pair  # noqa: E402

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "remote-e2e-v1.json").read_text(encoding="utf-8"))
MACHINE = "h-test"


# ── the primitives, pinned ───────────────────────────────────────────────────
def _priv_from_jwk(jwk: dict) -> object:
    return e2e.private_from_int(int.from_bytes(e2e.b64d(jwk["d"]), "big"))


def test_the_vectors_the_browser_is_checked_against_still_hold() -> None:
    v = VECTORS
    host, dev = _priv_from_jwk(v["host_private_jwk"]), _priv_from_jwk(v["device_private_jwk"])
    assert e2e.b64e(e2e.public_raw(host)) == v["host_pub"]
    assert e2e.b64e(e2e.public_raw(dev)) == v["device_pub"]
    secret = e2e.shared_secret(host, v["device_pub"])
    assert e2e.b64e(secret) == v["shared_secret"] == e2e.b64e(e2e.shared_secret(dev, v["host_pub"]))
    key = e2e.pair_key(secret, v["machine_id"], v["device_id"])
    assert e2e.b64e(key) == v["pair_key"]
    assert {f["direction"] for f in v["frames"]} == {e2e.H2D, e2e.D2H, e2e.H2P}
    assert {} in [f["message"] for f in v["frames"]]
    for f in v["frames"]:
        assert f["aad_utf8"].encode() == e2e.aad(f["direction"], v["machine_id"],
                                                 v["device_id"], f["n"])
        sealed = e2e.seal(key, f["direction"], v["machine_id"], v["device_id"], f["n"],
                          f["message"], nonce=e2e.b64d(f["nonce"]))
        assert sealed["ct"] == f["ct"]
        assert e2e.open_sealed(key, f["direction"], v["machine_id"], v["device_id"],
                               sealed) == f["message"]
    p = v["pairing"]
    assert e2e.pair_proof(p["code"], v["machine_id"], v["device_id"], v["device_pub"]) \
        == p["proof"]
    assert e2e.sas(v["host_pub"], v["device_pub"]) == p["sas"]


def test_the_vectors_file_is_what_the_generator_writes() -> None:
    """scripts/gen_remote_vectors.py writes it; the control plane keeps a
    byte-identical copy, so the published frames never change."""
    import runpy

    gen = runpy.run_path(str(Path(__file__).parent.parent / "scripts" / "gen_remote_vectors.py"))
    assert gen["render"]() == (Path(__file__).parent / "fixtures" / "remote-e2e-v1.json") \
        .read_text(encoding="utf-8")


def test_a_frame_moved_replayed_or_touched_does_not_open() -> None:
    key = bytes(32)
    sealed = e2e.seal(key, e2e.D2H, MACHINE, "d-1", 5, {"type": "text", "text": "ls"})
    for direction, machine, device, frame in [
        (e2e.H2D, MACHINE, "d-1", sealed),                      # turned around
        (e2e.D2H, "h-other", "d-1", sealed),                    # another laptop
        (e2e.D2H, MACHINE, "d-2", sealed),                      # another device
        (e2e.D2H, MACHINE, "d-1", {**sealed, "n": 6}),          # another counter
        # touched: its last characters changed (never to what they already were)
        (e2e.D2H, MACHINE, "d-1", {**sealed, "ct": sealed["ct"][:-2]
                                   + ("BB" if sealed["ct"].endswith("AA") else "AA")}),
    ]:
        with pytest.raises(e2e.E2EError):
            e2e.open_sealed(key, direction, machine, device, frame)


# ── a laptop and a phone ─────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv("AXOR_PROFILES", str(tmp_path / "profiles.json"))


class Phone:
    def __init__(self, host_pub: str, device_id: str = "d-0123456789abcdef") -> None:
        self.id = device_id
        self.priv = e2e.new_private()
        self.pub = e2e.b64e(e2e.public_raw(self.priv))
        self.key = e2e.pair_key(e2e.shared_secret(self.priv, host_pub), MACHINE, device_id)
        self.n = e2e.Counter()

    def send(self, message: dict, seq: int = 1) -> dict:
        return {"type": "sealed", "from": self.id, "seq": seq,
                **e2e.seal(self.key, e2e.D2H, MACHINE, self.id, self.n.next(), message)}

    def read(self, posted: list[dict]) -> list[dict]:
        return [e2e.open_sealed(self.key, e2e.H2D, MACHINE, self.id, f)
                for f in posted if f["type"] == "sealed" and f["to"] == self.id]


class Plane:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.commands: list[dict] = []
        self.pairings: list[dict] = []
        self.decisions: list[tuple[str, str]] = []
        self.notices: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up"):
            self.posted.extend(body["frames"])
            return {}
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": 0}
        if "/pairings?" in path:
            out, self.pairings = self.pairings, []
            return {"requests": out}
        if path.endswith("/notify"):
            self.notices.append(body)
            return {"devices": 1}
        if path.endswith("/decision"):
            self.decisions.append((path.split("/")[-2], body["status"]))
            return {}
        return {}


class Wez(terminal.WezTerm):
    def available(self) -> bool:
        return True


class Runner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], env: dict | None = None) -> str:
        self.calls.append(list(argv))
        return {"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7"}]', "get-text": "$ screen",
                "stat=,comm=": "Ss -zsh\nS+ claude\n"}.get(argv[2], "")


def _session(tmp_path: Path) -> None:
    t = tmp_path / "s.jsonl"
    t.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {
        "role": "user", "content": "the secret plan"}}) + "\n")
    registry.record(parse_event("claude-code", {
        "hook_event_name": "Stop", "session_id": "s1", "cwd": "/w",
        "transcript_path": str(t)}), {"HOME": "/h", "WEZTERM_PANE": "7"})


def typed(run: Runner) -> int:
    return len([c for c in run.calls if c[2] == "send-text"])


def _host(plane: Plane, run: Runner) -> Host:
    return Host(plane, machine=MACHINE, backends=[Wez(run)], load_profiles=lambda: None,
                plaintext=False)


def test_with_nothing_paired_nothing_leaves(tmp_path: Path) -> None:
    _session(tmp_path)
    plane = Plane()
    _host(plane, Runner()).tick()
    assert plane.posted == [{"type": "devices", "sealed": True, "devices": []}]


def test_the_paired_set_is_said_again_for_a_plane_that_restarted(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    import axor_wrap.remote.host as host_mod

    _session(tmp_path)
    plane, clock = Plane(), [1000.0]
    monkeypatch.setattr(host_mod.time, "monotonic", lambda: clock[0])
    host = _host(plane, Runner())
    host.tick()
    host.tick()
    assert [f["type"] for f in plane.posted] == ["devices"]        # once while nothing changed
    clock[0] += host_mod.DEVICES_EVERY_S + 1
    host.tick()
    assert [f["type"] for f in plane.posted] == ["devices", "devices"]


def test_a_paired_phone_reads_what_the_plane_cannot(tmp_path: Path) -> None:
    _session(tmp_path)
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()
    assert "the secret plan" not in json.dumps(plane.posted)        # the plane's view
    assert plane.posted[0] == {"type": "devices", "sealed": True, "devices": [
        {"id": phone.id, "label": "iPhone", "rights": "view", "allow_spawn": False,
         "kind": "browser"}]}
    frames = phone.read(plane.posted)
    assert [f["type"] for f in frames] == ["sessions", "chat"]
    assert frames[1]["events"][0]["text"] == "the secret plan"
    # another device's key opens nothing
    stranger = Phone(host.host_key.public_b64(), "d-fedcba9876543210")
    with pytest.raises(e2e.E2EError):
        e2e.open_sealed(stranger.key, e2e.H2D, MACHINE, phone.id, plane.posted[1])


def test_a_watching_device_cannot_type_until_the_laptop_says_so(tmp_path: Path) -> None:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.snapshot()
    plane.commands = [phone.send({"type": "text", "session": "claude-code:s1",
                                  "text": "rm -rf ~"}, seq=1)]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    # said in the console's terms: nothing for the phone to type on the laptop
    assert not result["ok"] and "open Sessions and press Pair a phone" in result["error"]
    assert "axor-wrap" not in result["error"]
    assert not [c for c in run.calls if c[2] == "send-text"]

    Devices().grant(phone.id, "control")
    plane.posted.clear()
    plane.commands = [phone.send({"type": "text", "session": "claude-code:s1",
                                  "text": "run the tests"}, seq=2)]
    host.poll_inbox()
    assert [f for f in phone.read(plane.posted) if f["type"] == "result"][0]["ok"]
    assert ["wezterm", "cli", "send-text", "--pane-id", "7", "--", "run the tests"] in run.calls
    # spawning needs its own flag
    plane.posted.clear()
    plane.commands = [phone.send({"type": "spawn", "agent": "claude-code", "cwd": "/w"}, 3)]
    host.poll_inbox()
    assert not phone.read(plane.posted)[0]["ok"]


def test_the_plane_cannot_replay_forge_or_speak_for_a_revoked_device(tmp_path: Path) -> None:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control"))
    host.snapshot()
    envelope = phone.send({"type": "keys", "session": "claude-code:s1", "keys": ["esc"]})
    plane.commands = [envelope]
    host.poll_inbox()
    sent = typed(run)
    plane.commands = [envelope]                                     # replayed
    plane.commands.append({**phone.send({"type": "keys", "session": "claude-code:s1",
                                         "keys": ["enter"]}), "ct": "AAAA" * 8})  # forged
    plane.commands.append({"type": "text", "session": "claude-code:s1", "text": "x"})  # clear
    plane.posted.clear()
    host.poll_inbox()
    assert typed(run) == sent and plane.posted == []
    # the counter is on disk: a restarted host refuses the old frame too
    again = _host(plane, run)
    again.snapshot()
    plane.commands = [envelope]
    again.poll_inbox()
    assert typed(run) == sent
    # revoked: no answer at all, and no content sealed for it any more
    Devices().revoke(phone.id)
    plane.posted.clear()
    plane.commands = [phone.send({"type": "keys", "session": "claude-code:s1",
                                  "keys": ["esc"]})]
    host.poll_inbox()
    host.tick()
    assert typed(run) == sent
    assert [f["type"] for f in plane.posted] == ["devices"]


def test_sync_and_history_come_from_the_laptop_not_the_plane(tmp_path: Path) -> None:
    _session(tmp_path)
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()
    plane.posted.clear()
    plane.commands = [phone.send({"type": "sync"}, 1),
                      phone.send({"type": "history", "session": "claude-code:s1"}, 2)]
    host.poll_inbox()
    got = phone.read(plane.posted)
    kinds = [f["type"] for f in got]
    assert kinds == ["sessions", "result", "chat", "screen", "result"]
    assert got[2]["reset"] and got[2]["events"][0]["text"] == "the secret plan"
    assert got[3]["text"] == "$ screen"


# ── pairing ──────────────────────────────────────────────────────────────────
def _request(phone: Phone, code: str, pid: str = "p-1", proof: str | None = None) -> dict:
    return {"pairing_id": pid, "device_id": phone.id, "device_pub": phone.pub,
            "label": "iPhone",
            "proof": proof or e2e.pair_proof(code, MACHINE, phone.id, phone.pub)}


def test_pairing_takes_the_code_and_the_persons_yes(tmp_path: Path) -> None:
    key = HostKey()
    phone = Phone(key.public_b64())
    plane = Plane()
    asked: list[str] = []
    plane.pairings = [_request(phone, "CODE123456")]
    device = pair(plane, MACHINE, "https://plane", host_key=key, code="CODE123456",
                  ask=lambda q: asked.append(q) or "y", say=lambda _s: None)
    assert device is not None and device.id == phone.id
    assert plane.decisions == [("p-1", "approved")]
    assert e2e.sas(key.public_b64(), phone.pub) in asked[0]
    assert "Pair 'iPhone'? It will see, type into and start sessions on this laptop. [y/N]" \
        in asked[0]
    # the one yes is all it takes: no grant afterwards on the laptop
    saved = Devices().load()[phone.id]
    assert saved.pub == phone.pub and (saved.rights, saved.allow_spawn) == ("control", True)
    assert all(saved.may(c) for c in ("sync", "text", "keys", "spawn"))


def test_pairing_refuses_a_wrong_code_and_a_no(tmp_path: Path) -> None:
    key = HostKey()
    phone = Phone(key.public_b64())
    plane = Plane()
    clock = iter(range(0, 10_000, 100))
    plane.pairings = [_request(phone, "WRONGCODE1", pid="p-1"),
                      _request(phone, "CODE123456", pid="p-2")]
    out = pair(plane, MACHINE, "https://plane", host_key=key, code="CODE123456",
               ask=lambda _q: "n", say=lambda _s: None, clock=lambda: next(clock),
               window=250)
    assert out is None
    assert plane.decisions == [("p-1", "rejected"), ("p-2", "rejected")]
    assert Devices().load() == {}


def test_a_device_paired_while_the_host_runs_gets_the_whole_picture(tmp_path: Path) -> None:
    """Found end to end: the sessions went out before anything was paired,
    and a device paired later never got them."""
    _session(tmp_path)
    plane = Plane()
    host = _host(plane, Runner())
    host.tick()                                   # nothing paired yet: nothing sent
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    plane.posted.clear()
    host.tick()
    kinds = [f["type"] for f in phone.read(plane.posted)]
    assert kinds == ["sessions", "chat"]


def test_history_of_a_session_without_a_transcript_still_answers(tmp_path: Path) -> None:
    """Found end to end: the phone waited for a chat frame that never came."""
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": "s2",
                                                "cwd": "/w"}), {"HOME": "/h"})
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.snapshot()
    plane.commands = [phone.send({"type": "history", "session": "claude-code:s2"})]
    host.poll_inbox()
    chat = [f for f in phone.read(plane.posted) if f["type"] == "chat"]
    assert chat == [{"type": "chat", "session": "claude-code:s2", "events": [], "reset": True,
                     "cursor": None}]


# ── the chat after the phone's cursor ────────────────────────────────────────
def _line(n: int) -> str:
    return json.dumps({"type": "user", "uuid": f"u{n}", "message": {
        "role": "user", "content": f"message {n}"}}) + "\n"


def _history(host: Host, plane: Plane, phone: Phone, after: object = None) -> dict:
    plane.posted.clear()
    command = {"type": "history", "session": "claude-code:s1", "id": "c-h"}
    if after is not None:
        command["after"] = after
    plane.commands = [phone.send(command)]
    host.poll_inbox()
    (chat,) = [f for f in phone.read(plane.posted) if f["type"] == "chat"]
    assert chat.pop("id") == "c-h"          # the answer names the command it answers
    return chat


def _paired_host(plane: Plane) -> tuple[Host, Phone]:
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64(), "d-0123456789abcdef")
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.snapshot()
    return host, phone


def test_history_after_a_cursor_reads_only_what_came_after_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The phone keeps the chat and its cursor; opening it again asks only for
    what came since — read from the cursor's offset, not the whole file, and
    by a host that restarted in between too."""
    from axor_wrap.remote import transcript

    _session(tmp_path)
    t = tmp_path / "s.jsonl"
    with t.open("a") as f:
        f.writelines(_line(n) for n in range(3000))
    plane = Plane()
    host, phone = _paired_host(plane)
    first = _history(host, plane, phone)
    assert first["reset"] and first["events"][-1]["text"] == "message 2999"
    assert first["cursor"] == f"{t.stat().st_size}:" + first["cursor"].split(":")[1]

    with t.open("a") as f:
        f.writelines([_line(3000), _line(3001)])
    again = _host(plane, Runner())              # the host restarted: the cursor holds
    again.snapshot()                            # (its topic read from the head, once)
    parsed: list[dict] = []
    real = transcript.claude_events
    monkeypatch.setattr(transcript, "claude_events", lambda line: parsed.append(line) or real(line))
    got = _history(again, plane, phone, first["cursor"])
    assert not got["reset"]
    assert [e["text"] for e in got["events"]] == ["message 3000", "message 3001"]
    assert len(parsed) == 2                       # two lines read, not 3000
    assert got["cursor"] != first["cursor"]
    # nothing since: nothing sent, still no reset
    nothing = _history(again, plane, phone, got["cursor"])
    assert nothing == {**got, "events": []}


def test_a_message_followed_by_megabytes_of_tool_output_still_comes(tmp_path: Path) -> None:
    """A turn with screenshots writes megabytes of lines that are no events
    after the person's message: a phone back after it asks from its cursor and
    gets the message, not only the transcript's last 2 MB (its "sent" bubble
    never met the message and stayed for good)."""
    from axor_wrap.remote import transcript

    _session(tmp_path)
    t = tmp_path / "s.jsonl"
    with t.open("a") as f:
        f.write(_line(0))
    plane = Plane()
    host, phone = _paired_host(plane)
    cursor = _history(host, plane, phone)["cursor"]
    blob = json.dumps({"type": "api-request-blob", "data": "x" * 500_000}) + "\n"
    with t.open("a") as f:
        f.write(_line(1))
        f.writelines([blob] * 6)
        f.write(_line(2))
    assert t.stat().st_size - int(cursor.split(":")[0]) > transcript.MAX_READ
    got = _history(host, plane, phone, cursor)
    assert not got["reset"]
    assert [e["text"] for e in got["events"]] == ["message 1", "message 2"]


def test_a_first_read_reaches_back_past_megabytes_of_tool_output(tmp_path: Path) -> None:
    """Opened without a cursor, the chat is the transcript's tail: when its
    last 2 MB are screenshots (lines that are no events), the host reads
    further back for a chat, not the twenty lines those 2 MB held."""
    from axor_wrap.remote import transcript

    _session(tmp_path)
    t = tmp_path / "s.jsonl"
    blob = json.dumps({"type": "api-request-blob", "data": "x" * 500_000}) + "\n"
    with t.open("a") as f:
        f.writelines(_line(n) for n in range(300))
        f.writelines([blob] * 6)
        f.writelines(_line(n) for n in range(300, 305))
    plane = Plane()
    host, phone = _paired_host(plane)
    got = _history(host, plane, phone)
    texts = [e["text"] for e in got["events"]]
    assert len(texts) >= transcript.FIRST_EVENTS
    assert texts[-1] == "message 304" and "message 299" in texts


@pytest.mark.parametrize("change", ["rewritten", "shorter", "not a cursor"])
def test_a_cursor_that_no_longer_fits_the_transcript_starts_over(tmp_path: Path,
                                                                change: str) -> None:
    _session(tmp_path)
    t = tmp_path / "s.jsonl"
    with t.open("a") as f:
        f.writelines(_line(n) for n in range(5))
    plane = Plane()
    host, phone = _paired_host(plane)
    cursor = _history(host, plane, phone)["cursor"]
    if change == "rewritten":       # compacted: as long or longer, other bytes
        t.write_text("".join(_line(n) for n in range(100, 110)))
    elif change == "shorter":
        t.write_text(_line(200))
    else:
        cursor = "12345"
    got = _history(host, plane, phone, cursor)
    assert got["reset"]
    assert got["events"][-1]["text"] == {"rewritten": "message 109", "shorter": "message 200",
                                         "not a cursor": "message 4"}[change]


def test_a_frame_sealed_later_never_reaches_the_plane_first(tmp_path: Path) -> None:
    """The phone drops a frame whose counter is not above the last it opened:
    the tick's frames must not overtake the history answer sealed before them
    (the phone then waited for a history it had dropped)."""
    import threading

    _session(tmp_path)
    t = tmp_path / "s.jsonl"
    plane = Plane()
    host, phone = _paired_host(plane)
    host.tick()
    plane.posted.clear()
    ticks: list[threading.Thread] = []
    up = plane.__call__

    def slow_history_post(method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up") and not ticks:
            # the history's answer is on its way when the tick finds a new line
            with t.open("a") as f:
                f.write(_line(1))
            ticks.append(threading.Thread(target=host.tick))
            ticks[0].start()
            ticks[0].join(timeout=1.0)
        return up(method, path, body)

    host.http = slow_history_post
    plane.commands = [phone.send({"type": "history", "session": "claude-code:s1"})]
    host.poll_inbox()
    ticks[0].join()
    ns = [f["n"] for f in plane.posted if f["type"] == "sealed"]
    assert len(ns) >= 3 and ns == sorted(ns)




def test_a_commands_answer_goes_out_between_the_requests_of_a_long_history(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Found when a new session took a minute to start from the phone: the
    laptop's answer waited for the whole history a round was sending (tens of
    seconds on Windows). It now goes out after the request in flight."""
    import threading
    import time

    from axor_wrap.remote import host as host_mod

    monkeypatch.setattr(host_mod, "BATCH_BYTES", 20_000)
    plane = Plane()
    host, phone = _paired_host(plane)
    host.emit([{"type": "sessions", "sessions": [], "terminals": []}])
    plane.posted.clear()
    history = [{"type": "chat", "session": "claude-code:s1", "reset": False, "cursor": i,
                "events": [{"id": f"e{i}", "role": "assistant", "text": "x" * 1000}]}
               for i in range(100)]
    answer: list[threading.Thread] = []
    up = plane.__call__

    def slow_post(method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up") and not answer:
            # a command is answered while the first request of the history is in flight
            answer.append(threading.Thread(target=host.emit, args=(
                [{"type": "result", "ref": 1, "ok": True, "error": None}],)))
            answer[0].start()
            until = time.monotonic() + 5
            while host._wanting == 0 and time.monotonic() < until:
                time.sleep(0.001)
        return up(method, path, body)

    host.http = slow_post
    host.emit(history)
    answer[0].join()
    read = [f["type"] for f in phone.read(plane.posted)]
    assert read.count("chat") == 100 and read.count("result") == 1
    assert read.index("result") < 20, read.index("result")      # not after the whole history
    ns = [f["n"] for f in plane.posted if f["type"] == "sealed"]
    assert ns == sorted(ns)                                     # and nothing the phone drops as a replay


# ── push (docs/push-v0.1.md) ─────────────────────────────────────────────────
def _turn(tmp_path: Path, kind: str, message: str = "") -> None:
    registry.record(parse_event("claude-code", {"hook_event_name": kind, "session_id": "s1",
                                                "cwd": "/w/api"}),
                    {"HOME": "/h", "WEZTERM_PANE": "7"}, message=message)


def test_a_session_that_turns_to_wait_pushes_a_notice_only_its_phone_reads(
        tmp_path: Path) -> None:
    _turn(tmp_path, "UserPromptSubmit")
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()                                  # the first look: no notice
    assert plane.notices == []
    _turn(tmp_path, "Notification", "permission_prompt Claude needs your permission to use Bash")
    host.tick()
    (notice,) = plane.notices
    assert (notice["device"], notice["kind"]) == (phone.id, "session_permission")
    assert "api" not in json.dumps({**notice, "sealed": ""})       # the plane sees no session, no repo
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, notice["sealed"])
    with pytest.raises(e2e.E2EError):            # not a feed frame the plane could replay
        e2e.open_sealed(phone.key, e2e.H2D, MACHINE, phone.id, notice["sealed"])
    assert inner["title"] == "Asks for permission · api"
    assert inner["url"] == "/#/sessions/h-test/claude-code%3As1"
    host.tick()                                  # still waiting: said once
    assert len(plane.notices) == 1
    _turn(tmp_path, "Stop")                      # a turn that ended asks nothing: no push
    host.tick()
    assert len(plane.notices) == 1
    _turn(tmp_path, "Notification", "idle_prompt Claude is waiting for your input")
    host.tick()
    assert len(plane.notices) == 1
    _turn(tmp_path, "Notification", "elicitation_dialog Claude Code needs your input")
    host.tick()
    assert [n["kind"] for n in plane.notices] == ["session_permission", "session_waiting"]
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, plane.notices[1]["sealed"])
    assert inner["title"] == "Waits for you · api"


def test_a_session_that_finishes_its_task_pushes_done(tmp_path: Path) -> None:
    _turn(tmp_path, "SessionStart")
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()                                  # the first look: no notice
    _turn(tmp_path, "UserPromptSubmit")
    host.tick()
    assert plane.notices == []                   # started, nothing finished
    _turn(tmp_path, "Stop")
    host.tick()
    (notice,) = plane.notices
    assert notice["kind"] == "session_done"
    assert "api" not in json.dumps({**notice, "sealed": ""})
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, notice["sealed"])
    assert inner["title"] == "Done · api"
    assert inner["url"] == "/#/sessions/h-test/claude-code%3As1"
    host.tick()                                  # still done: said once
    _turn(tmp_path, "Notification", "idle_prompt Claude is waiting for your input")
    host.tick()
    assert len(plane.notices) == 1
    _turn(tmp_path, "Notification", "elicitation_dialog Claude Code needs your input")
    host.tick()
    _turn(tmp_path, "Stop")                      # an answered question is not a task done
    host.tick()
    assert [n["kind"] for n in plane.notices] == ["session_done", "session_waiting"]


def test_a_session_that_starts_or_is_done_at_the_first_look_pushes_nothing(
        tmp_path: Path) -> None:
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()                                  # no session yet
    _turn(tmp_path, "SessionStart")              # a new session comes in done
    host.tick()
    assert plane.notices == []
    _turn(tmp_path, "UserPromptSubmit")
    _turn(tmp_path, "Stop")                      # done before a look saw it working
    host.tick()
    assert plane.notices == []


def test_a_profiles_quiet_hours_hold_its_notices(tmp_path: Path) -> None:
    (tmp_path / "profiles.json").write_text(json.dumps({"profiles": [
        {"name": "Работа", "match": {"home": "/h"}, "notify": "09:00-19:00"}]}))
    from axor_wrap.remote import profiles

    _turn(tmp_path, "UserPromptSubmit")
    plane = Plane()
    host = Host(plane, machine=MACHINE, backends=[Wez(Runner())], load_profiles=profiles.load,
                plaintext=False)
    host._local_minutes = lambda: 22 * 60          # 22:00, after hours  # noqa: SLF001
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()
    _turn(tmp_path, "Notification", "elicitation_dialog Claude Code needs your input")
    host.tick()
    _turn(tmp_path, "UserPromptSubmit")
    host.tick()
    _turn(tmp_path, "Stop")
    host.tick()
    assert plane.notices == []
    assert profiles.notify_now("22:00-08:00", 23 * 60) and profiles.notify_now("22:00-08:00", 60)
    assert not profiles.notify_now("22:00-08:00", 12 * 60)
    assert profiles.notify_now("nonsense", 0)    # a broken window never mutes


def test_pairing_the_same_key_again_does_not_reopen_its_old_frames(tmp_path: Path) -> None:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control"))
    host.snapshot()
    envelope = phone.send({"type": "keys", "session": "claude-code:s1", "keys": ["esc"]})
    plane.commands = [envelope]
    host.poll_inbox()
    sent = typed(run)
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control"))
    plane.commands = [envelope]
    host.poll_inbox()
    assert typed(run) == sent


def test_a_change_waits_for_another_process_holding_the_devices_file(tmp_path: Path) -> None:
    """`host devices revoke` and the running host's counter both rewrite the
    file: one must not save over the other's change."""
    import os
    import threading

    store = Devices()
    store.add(Device(id="d-1", label="iPhone", pub="x"))
    fd = os.open(store.path.with_name(store.path.name + ".lock"), os.O_RDWR)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)     # another process, mid-change
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)             # another process, mid-change
    revoking = threading.Thread(target=store.revoke, args=("d-1",))
    revoking.start()
    revoking.join(0.3)
    assert revoking.is_alive() and "d-1" in store.load()
    if os.name == "nt":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)
    revoking.join(5)
    assert store.load() == {}
    if os.name != "nt":     # Windows: an ACL (tests/test_remote_conpty.py)
        assert oct(store.path.with_name(store.path.name + ".lock").stat().st_mode & 0o777) == "0o600"


def test_the_laptops_key_is_made_once_and_never_silently_replaced(tmp_path: Path) -> None:
    import os

    first = HostKey()
    pub = first.public_b64()
    if os.name != "nt":     # Windows: an ACL (tests/test_remote_conpty.py)
        assert oct(first.path.stat().st_mode & 0o777) == "0o600"
    assert HostKey().public_b64() == pub
    # another process wrote its key first: that one is kept
    late = HostKey()
    late.path.unlink()
    winner = e2e.new_private()
    late.path.write_text(json.dumps({"private_pem": e2e.private_to_pem(winner)}))
    assert e2e.public_raw(late._make()) == e2e.public_raw(winner)  # noqa: SLF001
    # a key that does not read is an error, not a new key
    late.path.write_text("{broken")
    with pytest.raises(RuntimeError, match="cannot read"):
        HostKey().private()
    assert late.path.read_text() == "{broken"


def test_the_counter_never_repeats_across_threads() -> None:
    """The host seals from its tick and its inbox thread at once."""
    import sys
    import threading

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    counter, got = e2e.Counter(), []

    def run() -> None:
        got.extend(counter.next() for _ in range(20_000))

    threads = [threading.Thread(target=run) for _ in range(8)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(interval)
    assert len(set(got)) == len(got)


def test_a_devices_label_cannot_reach_the_owners_terminal_as_escapes(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from axor_wrap.remote.host import devices_main
    from axor_wrap.remote.pairing import list_devices

    key = HostKey()
    phone = Phone(key.public_b64())
    plane = Plane()
    said: list[str] = []
    plane.pairings = [{**_request(phone, "CODE123456"), "label": "\x1b]0;pwned\x07iPhone\x9b2J"}]
    device = pair(plane, MACHINE, "https://plane", host_key=key, code="CODE123456",
                  ask=lambda q: said.append(q) or "y", say=said.append)
    assert device is not None and device.label == "]0;pwnediPhone2J"
    # a label stored before, raw
    Devices().add(Device(id="d-old", label="old\x1b[31m", pub=phone.pub))
    list_devices(say=said.append)
    assert devices_main(["grant", "d-old", "control"]) == 0
    printed = "".join(said) + capsys.readouterr().out
    assert not any(c in printed for c in "\x1b\x07\x9b")
    # an id with control characters is not paired at all
    bad = Phone(key.public_b64(), "d-\x1b[2J")
    plane.pairings = [_request(bad, "CODE123456")]
    clock = iter(range(0, 10_000, 100))
    assert pair(plane, MACHINE, "https://plane", host_key=key, code="CODE123456",
                ask=lambda _q: "y", say=said.append, clock=lambda: next(clock),
                window=250) is None


def test_a_result_names_its_command_inside_the_seal(tmp_path: Path) -> None:
    """`seq` is the plane's: the device's own id comes back sealed, so the
    plane cannot point a result at another command."""
    _session(tmp_path)
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.snapshot()
    plane.commands = [phone.send({"type": "sync", "id": "c-1"}, 1),
                      phone.send({"type": "history", "session": "claude-code:s1",
                                  "id": "c-2"}, 2),
                      phone.send({"type": "screen", "session": "claude-code:s1",
                                  "id": "c-3"}, 3),
                      phone.send({"type": "text", "session": "claude-code:s1", "text": "x",
                                  "id": "c-4"}, 4),
                      phone.send({"type": "screen", "session": "claude-code:s1"}, 5),
                      phone.send({"type": "screen", "session": "claude-code:s1",
                                  "id": "x" * 65}, 6)]
    host.poll_inbox()
    results = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    assert [(r["ref"], r.get("id"), r["ok"]) for r in results] == [
        (1, "c-1", True), (2, "c-2", True), (3, "c-3", True), (4, "c-4", False),
        (5, None, True), (6, None, True)]
    assert "id" not in results[4]


# ── rights lowered from the console ─────────────────────────────────────────
def _rights(phone: Phone, plane: Plane, host: Host, seq: int, **command: object) -> dict:
    plane.posted.clear()
    plane.commands = [phone.send({"type": "rights", "id": f"c{seq}", **command}, seq)]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    assert result["id"] == f"c{seq}"
    return result


def test_a_device_lowers_its_own_rights_and_they_hold(tmp_path: Path) -> None:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control",
                         allow_spawn=True))
    host.snapshot()
    assert _rights(phone, plane, host, 1, device=phone.id, rights="control",
                   allow_spawn=False)["ok"]
    assert (Devices().load()[phone.id].rights, Devices().load()[phone.id].allow_spawn) == \
        ("control", False)
    assert _rights(phone, plane, host, 2, device=phone.id, rights="view",
                   allow_spawn=False)["ok"]
    # the paired set the console shows says so at once
    assert {"type": "devices", "sealed": True, "devices": [
        {"id": phone.id, "label": "iPhone", "rights": "view", "allow_spawn": False,
         "kind": "browser"}]} in plane.posted
    plane.posted.clear()
    plane.commands = [phone.send({"type": "text", "session": "claude-code:s1", "text": "x"}, 3)]
    host.poll_inbox()
    assert not phone.read(plane.posted)[0]["ok"] and typed(run) == 0


@pytest.mark.parametrize("start,asked", [
    (("view", False), {"rights": "control", "allow_spawn": False}),
    (("control", False), {"rights": "control", "allow_spawn": True}),
    (("view", False), {"rights": "control", "allow_spawn": True}),
])
def test_raising_rights_is_refused_from_the_console(tmp_path: Path, start: tuple,
                                                   asked: dict) -> None:
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=start[0],
                         allow_spawn=start[1]))
    result = _rights(phone, plane, host, 1, device=phone.id, **asked)
    assert result == {"type": "result", "ref": 1, "id": "c1", "ok": False,
                      "error": "raising a device's rights is done on the laptop"}
    d = Devices().load()[phone.id]
    assert (d.rights, d.allow_spawn) == start


def test_a_device_can_unpair_another_and_it_is_gone(tmp_path: Path) -> None:
    _session(tmp_path)
    plane, run = Plane(), Runner()
    host = _host(plane, run)
    phone = Phone(host.host_key.public_b64())
    laptop_tab = Phone(host.host_key.public_b64(), "d-fedcba9876543210")
    for d in (phone, laptop_tab):
        Devices().add(Device(id=d.id, label="x", pub=d.pub, rights="control"))
    host.snapshot()
    assert _rights(phone, plane, host, 1, device=laptop_tab.id, rights="none")["ok"]
    assert list(Devices().load()) == [phone.id]
    plane.posted.clear()
    plane.commands = [laptop_tab.send({"type": "keys", "session": "claude-code:s1",
                                       "keys": ["esc"]})]
    host.poll_inbox()
    assert plane.posted == [] and typed(run) == 0          # no answer, nothing typed


@pytest.mark.parametrize("command,why", [
    ({"device": "d-nobody", "rights": "view"}, "no device"),
    ({"rights": "admin"}, "rights are one of"),
    ({"rights": "view", "allow_spawn": "yes"}, "allow_spawn"),
])
def test_a_rights_command_the_host_cannot_apply_says_why(tmp_path: Path, command: dict,
                                                        why: str) -> None:
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control"))
    result = _rights(phone, plane, host, 1, **{"device": phone.id, **command})
    assert not result["ok"] and why in result["error"]
    assert Devices().load()[phone.id].rights == "control"


# ── the plane forgets, or does not take a post: the laptop says it all again ──
class FlakyPlane(Plane):
    """A plane with a boot id, that can be down, and that cuts off a body over
    `limit` bytes (nginx in front of the real one: 1 MB) instead of taking it."""

    def __init__(self, limit: int = 1_000_000) -> None:
        super().__init__()
        self.boot, self.down, self.limit = "boot-1", False, limit
        self.requests: list[list[dict]] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if self.down or len(json.dumps(body)) > self.limit:
            raise OSError("EOF occurred in violation of protocol")
        if path.endswith("/up"):
            self.requests.append(body["frames"])
        return {**super().__call__(method, path, body), "boot": self.boot}


def _paired(plane: Plane, tmp_path: Path) -> tuple[Host, Phone]:
    _session(tmp_path)
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    return host, phone


def test_a_post_the_plane_did_not_take_is_followed_by_the_whole_picture(tmp_path: Path) -> None:
    """Found on a deploy: a tick's frames lost to a 502 never went out again."""
    plane = FlakyPlane()
    host, phone = _paired(plane, tmp_path)
    plane.down = True
    with pytest.raises(OSError):
        host.tick()
    plane.down = False
    host.tick()
    assert plane.posted[0]["type"] == "devices"
    frames = phone.read(plane.posted)
    assert [f["type"] for f in frames] == ["sessions", "chat"]
    assert frames[1]["reset"] and frames[1]["events"][0]["text"] == "the secret plan"


def test_a_restarted_plane_gets_the_whole_picture_again(tmp_path: Path) -> None:
    """The plane keeps it all in memory: after a deploy the phone saw no
    sessions while the laptop had two, until something changed."""
    plane = FlakyPlane()
    host, phone = _paired(plane, tmp_path)
    host.tick()
    host.poll_inbox()
    plane.posted.clear()
    host.tick()
    assert plane.posted == []                       # the same plane: nothing new to say
    plane.boot = "boot-2"                           # it restarted
    host.poll_inbox()
    host.tick()
    assert plane.posted[0]["type"] == "devices"
    frames = phone.read(plane.posted)
    assert [f["type"] for f in frames] == ["sessions", "chat"]
    assert frames[1]["reset"] and frames[1]["events"][0]["text"] == "the secret plan"


def test_big_transcripts_go_out_in_pieces_the_plane_takes(tmp_path: Path) -> None:
    """Found on a laptop with a 32 MB transcript: the first post (devices,
    sessions, every chat) was one body far over the limit, cut off every time."""
    for sid in ("s1", "s2"):
        t = tmp_path / f"{sid}.jsonl"
        t.write_text("".join(json.dumps({"type": "user", "uuid": f"{sid}-{i}", "message": {
            "role": "user", "content": f"{i} " + "x" * 3500}}) + "\n" for i in range(1500)))
        registry.record(parse_event("claude-code", {
            "hook_event_name": "Stop", "session_id": sid, "cwd": "/w",
            "transcript_path": str(t)}), {"HOME": "/h", "WEZTERM_PANE": "7"})
    plane = FlakyPlane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    host.tick()
    first = plane.requests[0]
    assert first[0]["type"] == "devices"
    assert [f["type"] for f in phone.read(first)] == ["sessions"]   # on its own, first
    chats = [f for f in phone.read(plane.posted) if f["type"] == "chat"]
    assert sorted(c["session"] for c in chats) == ["claude-code:s1", "claude-code:s2"]
    for chat in chats:                              # the newest that fit
        assert 0 < len(chat["events"]) < 1000
        assert chat["events"][-1]["text"].startswith("1499 ")
    assert len(plane.requests) >= 2                 # sessions on their own, then the tails
    assert all(len(json.dumps(r)) <= 520_000 for r in plane.requests)


def test_a_push_names_the_session_by_its_topic_and_its_folder_below(tmp_path: Path) -> None:
    plane = Plane()
    host = _host(plane, Runner())
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub))
    session = {"id": "claude-code:s1", "title": "api", "agent": "claude-code",
               "topic": "Billing: Paddle plan and licences", "last_tool": "Bash"}
    assert host.notify(session, "done") == 1
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, plane.notices[0]["sealed"])
    assert inner["title"].endswith("· Billing: Paddle plan and licences")
    assert inner["body"] == "api · claude-code · Bash"
    host.notify({**session, "topic": ""}, "done")      # no topic yet: its folder
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, plane.notices[1]["sealed"])
    assert inner["title"].endswith("· api") and inner["body"] == "claude-code · Bash"


# ── a team runner's people (axor_wrap.remote.team) ───────────────────────────
class Workspace(Plane):
    """A plane that names these devices in its answer to a heartbeat."""

    def __init__(self) -> None:
        super().__init__()
        self.people: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path == "/v1/machines/heartbeat":
            return {"chat_devices": self.people}
        return super().__call__(method, path, body)


def _named(phone: Phone, person: str) -> dict:
    return {"id": phone.id, "pub": phone.pub, "label": "Phone", "person": person}


def _runner(monkeypatch: pytest.MonkeyPatch, yes: bool = True) -> None:
    monkeypatch.setattr(machine_mod, "load", lambda: {"runner": "ak_1"} if yes else {})


def test_a_laptop_takes_no_device_from_the_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _runner(monkeypatch, yes=False)
    host = _host(Workspace(), Runner())
    phone = Phone(host.host_key.public_b64())
    team.take({"chat_devices": [_named(phone, "ann@acme.io")]})
    assert Devices().load() == {}
    # one that was a runner and is a laptop now keeps none of the team's
    Devices().add(Device(id=phone.id, label="x", pub=phone.pub, person="ann@acme.io"))
    team.take({})
    assert Devices().load() == {}


def test_a_colleague_chats_until_the_workspace_says_no(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _runner(monkeypatch)
    _session(tmp_path)
    plane, run = Workspace(), Runner()
    host = _host(plane, run)
    ann = Phone(host.host_key.public_b64())
    paired = Phone(host.host_key.public_b64(), "d-00000000000000ff")
    Devices().add(Device(id=paired.id, label="mine", pub=paired.pub, rights="control"))
    host.tick()
    plane.people = [_named(ann, "ann@acme.io"), {"id": "d-1", "pub": "x"}, "junk"]
    plane.commands = [{"type": "people", "seq": 1}]      # told at once, not at the next heartbeat
    host.poll_inbox()
    assert set(Devices().load()) == {ann.id, paired.id}
    host.tick()
    assert any(f["type"] == "chat" for f in ann.read(plane.posted))
    plane.commands = [ann.send({"type": "text", "session": "claude-code:s1", "text": "go on"})]
    host.poll_inbox()
    wrote = typed(run)
    assert wrote
    host.heartbeat()                                     # her counter is kept
    assert Devices().load()[ann.id].last_n > 0

    plane.people = []
    host.heartbeat()
    assert set(Devices().load()) == {paired.id}          # the one paired here stays
    plane.commands = [ann.send({"type": "text", "session": "claude-code:s1", "text": "again"})]
    host.poll_inbox()
    assert typed(run) == wrote


def test_a_message_says_who_wrote_it_and_only_they_hear_when_it_waits(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _runner(monkeypatch)
    _session(tmp_path)
    plane = Workspace()
    host = _host(plane, Runner())
    ann = Phone(host.host_key.public_b64())
    bob = Phone(host.host_key.public_b64(), "d-00000000000000bb")
    plane.people = [_named(ann, "ann@acme.io"), _named(bob, "bob@acme.io")]
    host.heartbeat()
    host.tick()
    plane.commands = [ann.send({"type": "text", "session": "claude-code:s1", "text": "go  on"})]
    host.poll_inbox()
    with (tmp_path / "s.jsonl").open("a") as f:
        f.write(json.dumps({"type": "user", "uuid": "u2", "message": {
            "role": "user", "content": "go on"}}) + "\n")
    plane.posted.clear()
    host.tick()
    for phone in (ann, bob):
        (event,) = [e for f in phone.read(plane.posted) if f["type"] == "chat" for e in f["events"]]
        assert (event["text"], event["by"]) == ("go on", "ann@acme.io")
    host.notify(host.snapshot()[0], "asks")
    assert [n["device"] for n in plane.notices] == [ann.id]
    assert "go on" not in team.Authors().path.read_text()
