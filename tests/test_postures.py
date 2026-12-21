"""Which posture a machine is in, by its own config alone: a pinned org root,
else operators' keys, else open. An update never moves a machine to a weaker one."""
from __future__ import annotations

import pytest

from axor_wrap import connection
from axor_wrap.agents.sidecar import Sidecar

URL = "https://plane.test"
KEYS = {"op": "ab" * 32}


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("AXOR_CONNECTION_FILE", str(tmp_path / "connection.json"))
    for name in ("AXOR_ORG_ROOT", "AXOR_OPERATOR_KEYS"):
        monkeypatch.delenv(name, raising=False)


def _car():
    return Sidecar("/repo", plane_url="", link_factory=lambda n: None)


def test_a_machine_connected_with_operator_keys_stays_signed():
    connection.save(URL, "k", operator_keys=KEYS)
    car = _car()
    assert car.signed_posture and car.org is None and car.operator_keys == KEYS
    connection.save(URL, "k2")                       # connected again: nothing is lost
    assert _car().operator_keys == KEYS


def test_a_pinned_root_wins_and_nothing_pinned_is_open():
    assert not _car().signed_posture
    connection.save(URL, "k", operator_keys=KEYS)
    connection.save(URL, "k", org_root="sha256:" + "0" * 64)
    car = _car()
    assert car.signed_posture and car.org is not None and car.operator_keys == {}


def test_an_empty_environment_opens_nothing(monkeypatch):
    connection.save(URL, "k", operator_keys=KEYS)
    monkeypatch.setenv("AXOR_OPERATOR_KEYS", "{}")
    assert _car().operator_keys == KEYS


def test_a_stop_beside_a_number_that_widens_still_stops():
    from axor_wrap.plane.session import PlaneSession

    s = PlaneSession(node_id="n", local_budget_cap=10)
    assert s.apply_delta(1, {"stopped": True, "budget_cap_calls": 20}).kind == "rejected_widening"
    assert s.stopped and s.budget_cap_calls == 10


def test_a_root_of_another_plane_does_not_leave_this_one_open(monkeypatch):
    from axor_wrap.cli import main

    connection.save("https://a.test", "k", org_root="sha256:" + "0" * 64)
    monkeypatch.setattr(connection, "check", lambda *_a, **_k: None)
    monkeypatch.setattr(connection, "is_runner", lambda *_a, **_k: False)
    monkeypatch.setattr(connection, "fetch_operator_keys", lambda *_a, **_k: KEYS)
    monkeypatch.setattr("axor_wrap.cli._install_hooks", lambda: None)
    monkeypatch.setattr("axor_wrap.cli._offer_pairing", lambda: None)
    assert main(["connect", URL, "--key", "k", "--no-service"]) == 0
    assert connection.load()["operator_keys"] == KEYS
