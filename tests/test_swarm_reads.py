"""What swarm agents read, hashed by their hosts, named on the gate's signed ask."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from axor_core.federation.swarm import GATE_TAG, host_doc, sign
from axor_core.kernel.swarm import parse_spec

from axor_wrap.swarm.reads import ENV_READS, ReadBook, record
from tests.test_swarm_services import (
    EVIL,
    EVIL_PUB,
    GATE,
    GATE_PUB,
    TRUST,
    Swarm,
    _keys,
    _spec,
)


def test_the_hook_records_only_what_names_a_resource(tmp_path: Path) -> None:
    log = tmp_path / "reads.jsonl"
    env = {ENV_READS: str(log)}
    record("Read", {"file_path": "/shared/notes.md", "limit": 10}, {"content": "x"}, env)
    record("WebFetch", {"url": "https://docs.example.com/a?b=1&a=2", "prompt": "p"}, "ok", env)
    record("Bash", {"command": "cat /shared/notes.md"}, "ok", env)           # names no resource
    record("Read", {"file_path": "/x"}, {"is_error": True}, env)             # did not come back
    record("Read", {"file_path": "/y"}, "ok", {})                            # not a swarm agent
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["args"] for r in rows] == [{"file_path": "/shared/notes.md"},
                                         {"url": "https://docs.example.com/a?b=1&a=2"}]


needs_sentinel = pytest.mark.skipif(importlib.util.find_spec("axor_sentinel") is None,
                                    reason="axor-sentinel is not installed")


@needs_sentinel
def test_the_host_hashes_sentinel_ids_and_leaves_out_the_agents_own_files(tmp_path: Path) -> None:
    own = tmp_path / "agent"
    own.mkdir()
    log = own / "reads.jsonl"
    env = {ENV_READS: str(log)}
    record("Read", {"file_path": "/shared/notes.md"}, "ok", env)
    record("read_file", {"path": "/shared/./notes.md"}, "ok", env)           # the same resource
    record("Read", {"file_path": str(own / "repo" / "bot.py")}, "ok", env)   # its own copy
    record("WebFetch", {"url": "https://docs.example.com/a"}, "ok", env)
    book = ReadBook(b"salt")
    book.scan("a#1", log, own)
    sent = book.hashes("a#1")
    assert len(sent) == 2
    assert book.reveal(sent) == {sent[0]: "file:/shared/notes.md",
                                 sent[1]: "url:docs.example.com/a"}
    assert ReadBook(b"other").key("file:/shared/notes.md") != sent[0]   # keyed, not a plain hash
    record("Read", {"file_path": "/shared/more.md"}, "ok", env)
    book.scan("a#1", log, own)                                             # only the new lines
    assert len(book.hashes("a#1")) == 3


@needs_sentinel
def test_a_host_sends_reads_with_an_answer_and_names_them_only_when_the_gate_asks(
        tmp_path: Path) -> None:
    host_keys = {h: _keys() for h in ("h1", "h2")}
    pins = {h: pub for h, (_, pub) in host_keys.items()}
    sw = Swarm(host_keys=pins)
    spec = parse_spec(_spec(host_keys=pins)["doc"])
    for h, host in sw.hosts.items():
        host.key, host.pubkey = host_keys[h]
        host.gates, host.gate_key, host.reads = ("gate1",), GATE_PUB, ReadBook(b"salt")
        sw.launchers[h].root = tmp_path / h
    sw.round(0)
    agent = sw.live()["h1"][0]
    work = sw.launchers["h1"].workdir(agent)
    work.mkdir(parents=True, exist_ok=True)
    record("Read", {"file_path": "/shared/notes.md"}, "ok", {ENV_READS: str(work / "reads.jsonl")})
    (work / "outbox").mkdir()
    (work / "outbox" / "probe-p1.json").write_text(json.dumps({"probe": "p1",
                                                                "answers": {"q1": "x"}}))
    sw.round(1)
    [answer] = [m["body"] for m in sw.plane.boxes["gate.gate1"]
                if m["body"]["kind"] == "probe_answer"]
    doc = host_doc(TRUST, answer["signed"], spec)
    [hashed] = doc["reads"]
    assert "notes" not in json.dumps(answer)                  # the plane sees a hash
    ask = {"type": "reveal", "trace": "t1", "host": "h1", "agent": agent, "hashes": [hashed]}
    sw.plane.post("host.h1", {"kind": "reveal_request", "signed": sign(EVIL, GATE_TAG, ask,
                                                                       EVIL_PUB)})
    sw.plane.post("host.h1", {"kind": "reveal_request", "signed": sign(GATE, GATE_TAG, ask,
                                                                       GATE_PUB)})
    sw.round(2)
    reveals = [host_doc(TRUST, m["body"]["signed"], spec) for m in sw.plane.boxes["gate.gate1"]
               if m["body"]["kind"] == "reveal"]
    assert [r["resources"] for r in reveals] == [{hashed: "file:/shared/notes.md"}]
