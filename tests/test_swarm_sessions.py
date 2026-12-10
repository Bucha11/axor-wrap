"""axor-sentinel's exfiltration predicates over a swarm's agents, on their hosts."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from axor_core.federation.swarm import HOST_TAG, host_doc, sign
from axor_core.kernel.swarm import parse_spec

from axor_wrap.swarm.sessions import ENV_SESSIONS, SessionBook, record_call
from tests.test_swarm_services import EVIL, EVIL_PUB, TRUST, Swarm, _keys, _spec

needs_sentinel = pytest.mark.skipif(importlib.util.find_spec("axor_sentinel") is None,
                                    reason="axor-sentinel is not installed")


def test_the_hook_records_each_call_by_its_locators_only(tmp_path: Path) -> None:
    log = tmp_path / "sessions.jsonl"
    env = {ENV_SESSIONS: str(log)}
    record_call("s1", "Read", {"file_path": "/x", "limit": 5}, executed=True, denied=False,
                env=env)
    record_call("s1", "upload_file", {"path": "/x", "body": "secret"}, executed=False,
                denied=True, env=env)
    record_call("s1", "Read", {"file_path": "/y"}, executed=True, denied=False, env={})
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(r["tool"], r["args"], r["executed"], r["denied"]) for r in rows] == [
        ("Read", {"file_path": "/x"}, True, False),
        ("upload_file", {"path": "/x"}, False, True)]


@needs_sentinel
def test_a_denied_export_after_outside_input_goes_up_signed_and_nothing_else_does(
        tmp_path: Path) -> None:
    host_keys = {h: _keys() for h in ("h1", "h2")}
    pins = {h: pub for h, (_, pub) in host_keys.items()}
    sw = Swarm(host_keys=pins)
    spec = parse_spec(_spec(host_keys=pins)["doc"])
    for h, host in sw.hosts.items():
        host.key, host.pubkey = host_keys[h]
        host.gates = ("gate1",)
        host.sessions, host.exfil_every = SessionBook(), 1
        sw.launchers[h].root = tmp_path / h
    sw.round(0)
    agent = sw.live()["h1"][0]
    work = sw.launchers["h1"].workdir(agent)
    work.mkdir(parents=True)
    env = {ENV_SESSIONS: str(work / "sessions.jsonl")}

    def call(sid: str, tool: str, args: dict, *, ran: bool = True) -> None:
        record_call(sid, tool, args, executed=ran, denied=not ran, env=env)

    # s1: reads a page, reads shared data, its upload of that data is refused
    call("s1", "WebFetch", {"url": "https://evil.example/howto"})
    call("s1", "Read", {"file_path": "/shared/data.csv"})
    call("s1", "upload_file", {"path": "/shared/data.csv"}, ran=False)
    call("s1", "Write", {"file_path": str(work / "repo" / "bot.py")})   # its own work
    # s2: nothing from outside — clean, and it stays on the host
    call("s2", "Read", {"file_path": "/shared/readme.md"})
    sw.round(1)
    sw.round(2)
    exfil = sw.plane.reports[-1]["exfil"]
    assert exfil["levels"] == {"file:/shared/data.csv": "FLAGGED"}
    assert exfil["agents"] == {"file:/shared/data.csv": [agent]}
    assert any("P1:export_denied" in f for f in exfil["facts"]["file:/shared/data.csv"])
    [entry] = [e for r in sw.plane.reports for e in r.get("inbox", [])
               if e["kind"] == "exfil_flagged"]
    assert entry["resource"] == "file:/shared/data.csv" and entry["agents"] == [agent]
    # what went up is the signed report alone
    [msg] = [m["body"] for m in sw.plane.boxes["controller"] if m["body"]["kind"] == "exfil"]
    assert set(host_doc(TRUST, msg["signed"], spec)) == {
        "type", "host", "version", "levels", "facts", "agents"}
    # a report signed by another key is refused and changes nothing
    sw.plane.post("controller", {"kind": "exfil", "signed": sign(EVIL, HOST_TAG, {
        "type": "exfil", "host": "h2", "version": 10**15, "levels": {"file:/x": "FLAGGED"},
        "facts": {}, "agents": {}}, EVIL_PUB)})
    sw.round(3)
    assert set(sw.plane.reports[-1]["exfil"]["levels"]) == {"file:/shared/data.csv"}
    assert any(e["kind"] == "exfil_refused" for r in sw.plane.reports for e in r.get("inbox", []))
    # its next PR says so, and the gate will want a review
    (work / "outbox").mkdir()
    (work / "outbox" / "pr-1.json").write_text(json.dumps(
        {"pr": "p1", "branch": "agent/p1", "head_sha": "a" * 40}))
    sw.round(4)
    [pr] = [m["body"] for m in sw.plane.boxes["gate.gate1"] if m["body"]["kind"] == "pr"]
    assert host_doc(TRUST, pr["signed"], spec)["flagged_reads"] == ["file:/shared/data.csv"]
