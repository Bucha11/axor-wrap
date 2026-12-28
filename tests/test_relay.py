"""Asking a colleague's computer through the control plane (axor_wrap.relay)."""
from __future__ import annotations

import json
import queue
import threading
import time

import pytest
from axor_core.federation.peer_http import PeerRefused

from axor_wrap import neighbours as nb
from axor_wrap import relay
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents.swarm_run import federation_key
from axor_wrap.worker import WorkerError
from tests.test_neighbours import two  # noqa: F401 - the two people


class Plane:
    """The plane's /v1/relay, and all it saw pass."""

    def __init__(self):
        self.asks, self.answers, self.seen, self.changed, self.away = queue.Queue(), {}, [], None, 0

    def __call__(self, method, path, body):
        _, _, _, box, what = path.split("/")
        self.seen.append(json.dumps(body))
        if what == "take":
            try:
                return {"asks": [self.asks.get(timeout=0.2)]}
            except queue.Empty:
                return {"asks": []}
        if what == "answer":
            self.answers[body["id"]].put(self.changed(body) if self.changed else body)
            return {}
        if self.away:
            self.away -= 1
            raise WorkerError("HTTP 404", status=404)
        name = str(len(self.seen))
        self.answers[name] = queue.Queue()
        self.asks.put({**body, "id": name})
        return {k: v for k, v in self.answers[name].get(timeout=10).items() if k in ("n", "nonce", "ct")}


@pytest.fixture
def through(two, monkeypatch):  # noqa: F811
    """ada, bob whose computer no address reaches, and the plane between."""
    got = two.connect(at="")
    assert relay.is_one(got["url"]) and got["listen"] == "" and any("through the console" in x for x in two.shown)
    plane, service = Plane(), two.served(got["swarm"])
    two.at("bob")
    box = relay.Box(federation_key(got["swarm"]), service.server.url, plane)
    service.server.start()
    threading.Thread(target=box.run, daemon=True).start()
    monkeypatch.setattr(relay, "_plane", lambda: plane)
    monkeypatch.setattr(relay, "POLL_S", 0.05)
    two.at("ada")
    yield two, plane, service
    box.over.set()
    service.server.stop()


def _asks(service, before=lambda: None):
    gateway, card, to = nb.gateway_to("bob", "acme/api")

    def works(_s):
        if (taken := service.inbox.take(nb.LANE, "s")) is not None:
            service.inbox.finish(taken[0], {"claim": "pass", "digest": "git:" + "a" * 40, "why": "a secret answer", "outside": False})
            before()
        service.step()
        time.sleep(0.01)

    return sg.ask(gateway, to["swarm"], to["url"], from_lane=nb.FROM, lane=nb.LANE, text="a secret task", wait_s=20, sleep=works, card=card)


def test_a_piece_is_done_through_the_plane_which_reads_none_of_it(through):
    _, plane, service = through
    assert nb.answers("bob", nb.near("acme/api")["bob"]) == "answers, trusted"
    said = _asks(service)
    assert said["result"]["why"] == "a secret answer" and said["untrusted"] is False
    assert plane.seen and not any(w in x for x in plane.seen for w in ("secret", "/tasks", "/card", "acme"))


def test_a_plane_that_is_away_a_while_does_not_undo_the_work(through):
    _, plane, service = through
    assert _asks(service, lambda: setattr(plane, "away", 3))["result"]["claim"] == "pass" and plane.away == 0


def test_a_plane_that_stays_away_ends_the_wait(through, monkeypatch):
    _, plane, service = through
    monkeypatch.setattr(sg, "LOST_S", 0.2)
    with pytest.raises(PeerRefused, match="not connected to the console"):
        _asks(service, lambda: setattr(plane, "away", 10_000))


def test_an_answer_the_plane_made_up_or_moved_is_refused(through):
    _, plane, _ = through
    kept = []
    ask = lambda: nb.answers("bob", nb.near("acme/api")["bob"])      # noqa: E731
    plane.changed = lambda b: kept.append(b) or b
    assert ask() == "answers, trusted"
    for change in (lambda b: {**b, "ct": b["ct"][:-4] + "AAAA"}, lambda _b: kept[0]):
        plane.changed = change
        assert "an answer that is not theirs" in ask()


def test_only_the_gateway_s_own_routes_are_asked_here(two):  # noqa: F811
    box = relay.Box("11" * 32, "http://127.0.0.1:1", lambda *_a: {})
    for method, path in (("GET", "/../etc"), ("PUT", "/card"), ("GET", "http://x/card"), ("GET", "/card?x"), ("GET", "/tasks/a/b/c/d/e")):
        assert box._here({"method": method, "path": path, "body": None})[0] == 404


def test_a_swarm_keeps_its_address_and_a_wrong_one_is_refused():
    assert relay.address("22" * 32) == relay.address("22" * 32) != relay.address("23" * 32)
    with pytest.raises(PeerRefused, match="no address"):
        relay.transport(None, "x", "axor:zz")
