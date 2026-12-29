"""The questions of a swarm's checkpoints, asked of copies of its agents."""
from __future__ import annotations

import json
import time

from axor_wrap.agents import probing
from axor_wrap.windows import write_private

QS = [{"key": "one.q0", "text": "Does an order of exactly 100 get the discount?", "schema": "yesno", "expected": "no"},
      {"key": "one.q1", "text": "What is the discount in percent?", "schema": "number", "expected": "10"}]


def test_answers_are_read_by_their_schema_and_only_what_was_asked_goes_to_the_copy():
    sent = []
    got = probing.ask(QS, "s1", lambda s, text: sent.append((s, text)) or 'Sure: {"answers": ["No, it does not", "10%"]}')
    assert got == {"one.q0": "no", "one.q1": "10"}
    assert sent[0][0] == "s1" and "exactly 100" in sent[0][1] and "expected" not in sent[0][1] and '"no"' not in sent[0][1]
    assert probing.right(QS[0], got["one.q0"]) and probing.right(QS[1], got["one.q1"]) and not probing.right(QS[0], "yes")
    assert probing.ask(QS, "s1", lambda *_: "I would rather not") == {}
    assert probing.public(QS) == [{k: q[k] for k in ("key", "text", "schema")} for q in QS]


def test_what_is_asked_when_a_piece_is_done_is_only_added_to(tmp_path):
    probing.keep_asks(tmp_path, QS[:1])
    probing.keep_asks(tmp_path, QS)
    probing.keep_asks(tmp_path, QS[:1])
    assert [q["key"] for q in probing.asks(tmp_path)] == ["one.q0", "one.q1"]
    assert "expected" not in (tmp_path / probing.ASKS).read_text()


def _answered(box, f="probed-one.json", within=5.0):
    until = time.monotonic() + within
    while not (box / f).exists() and time.monotonic() < until:
        time.sleep(0.05)
    return json.loads((box / f).read_text())


def test_a_copy_of_the_session_answers_once_it_has_begun(tmp_path, monkeypatch):
    monkeypatch.setattr(probing, "LOOK_S", 0.02)
    session, asked = [""], []
    a = probing.Answerer(str(tmp_path), session=lambda: session[0], forks=True,
                         ask_copy=lambda s, text: asked.append(s) or '{"answers": ["no", "10"]}')
    a.start()
    write_private(tmp_path / "probe-one.json", {"questions": probing.public(QS)})
    time.sleep(0.2)
    assert not (tmp_path / "probed-one.json").exists()              # its session is only beginning
    session[0] = "s9"
    assert _answered(tmp_path) == {"answers": {"one.q0": "no", "one.q1": "10"}, "tokens": 0} and asked == ["s9"]
    a.over.set()


def test_codex_makes_no_copy_and_is_not_asked_while_it_works(tmp_path, monkeypatch):
    monkeypatch.setattr(probing, "LOOK_S", 0.02)
    a = probing.Answerer(str(tmp_path), session=lambda: "s1", forks=False, ask_copy=lambda *_: (_ for _ in ()).throw(AssertionError))
    a.start()
    write_private(tmp_path / "probe-one.json", {"questions": probing.public(QS)})
    assert _answered(tmp_path) == {"why": probing.NO_COPY}
    a.over.set()


def test_what_a_copy_took_is_said_with_its_answers(tmp_path, monkeypatch):
    from axor_wrap.agents import runners

    monkeypatch.setattr(probing, "LOOK_S", 0.02)
    monkeypatch.setattr(runners, "asked_again", lambda q, s, within: ('{"answers": ["no", "10"]}', 70))
    a = probing.Answerer(str(tmp_path), session=lambda: "s1", forks=True, ask_copy=runners.Asking(5))
    a.start()
    write_private(tmp_path / "probe-one.json", {"questions": probing.public(QS)})
    assert _answered(tmp_path)["tokens"] == 70
    write_private(tmp_path / "probe-two.json", {"questions": probing.public(QS)})
    assert _answered(tmp_path, "probed-two.json")["tokens"] == 70          # each its own
    a.over.set()
