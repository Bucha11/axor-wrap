"""Plan phase 4 at the adapter: a subtree level floor (G7) that only rises,
and the stop phase a heartbeat carries (L3)."""
from __future__ import annotations

import asyncio

from axor_wrap.plane.admission import PlaneAdmission
from axor_wrap.plane.session import PlaneSession


def test_a_floor_is_scoped_to_its_subtree_root_and_only_rises() -> None:
    s = PlaneSession(node_id="lead")
    assert s.apply_snapshot(1, {"level_floor": {"scope": "lead", "level": 2}}).kind == "applied"
    adm = PlaneAdmission(s)
    assert adm.level_floor(("root", "lead", "worker")) == 2
    assert adm.level_floor(("root", "other")) == 0
    effect = s.apply_snapshot(2, {"level_floor": {"scope": "lead", "level": 1}})
    assert effect.kind == "rejected_widening" and adm.level_floor(("lead",)) == 2
    assert s.apply_snapshot(3, {"level_floor": {"scope": "lead", "level": 3}}).kind == "applied"
    assert adm.level_floor(("lead",)) == 3


def test_a_floor_without_a_scope_is_the_nodes_own() -> None:
    s = PlaneSession(node_id="n7")
    s.apply_snapshot(1, {"level_floor": {"level": 2}})
    assert PlaneAdmission(s).level_floor(("root", "n7")) == 2


def test_the_heartbeat_says_how_far_the_stop_has_gone() -> None:
    s = PlaneSession(node_id="n0")
    adm = PlaneAdmission(s)

    async def boundary() -> bool:
        return await adm.await_admission("n0")

    assert s.heartbeat("NORMAL", None)["payload"]["stop_phase"] == "running"
    assert asyncio.run(boundary()) is True          # an intent is now in flight
    s.apply_snapshot(1, {"stopped": True})
    assert s.heartbeat("NORMAL", None)["payload"]["stop_phase"] == "applied"
    assert asyncio.run(boundary()) is False         # the next boundary: drained
    assert s.heartbeat("NORMAL", None)["payload"]["stop_phase"] == "drained"


def test_a_loop_that_ends_is_drained() -> None:
    s = PlaneSession(node_id="n0")
    adm = PlaneAdmission(s)
    asyncio.run(adm.await_admission("n0"))
    s.apply_snapshot(1, {"stopped": True})
    adm.finished()
    assert s.stop_phase() == "drained"
