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
