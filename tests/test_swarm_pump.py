"""Plan M13: the pump carries the plane's orders to the signer in order — a
fence before the respawn it allows."""
from __future__ import annotations

from tests.test_swarm_signer import _spawn, setup  # noqa: F401

from axor_wrap.agents.swarm_pump import pump


def test_m13_a_fence_reaches_the_signer_before_the_respawn(setup):  # noqa: F811
    _org, _trust, signer, _clock = setup
    signer.sign(_spawn("s0"))
    answers = {}
    plane = {"orders": [
        {"n": 7, "order": {"kind": "fence", "slot": "s0", "attempt": 1}},
        {"n": 8, "order": _spawn("s0", attempt=2, host="h2")}]}
    assert pump(signer, lambda _p: plane, lambda p, a: answers.__setitem__(p, a)) == 2
    assert answers["/v1/swarms/bot/orders/7/answer"] == {"seen": True}
    assert "signed" in answers["/v1/swarms/bot/orders/8/answer"]
