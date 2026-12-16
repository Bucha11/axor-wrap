"""The client's side of the hosted swarm controller (plan M13): it carries
the plane's pending orders to the local signer and the answers back.

The orders are taken in the plane's order. A ``fence`` goes to the signer's
``fenced()``, so a respawn after it is signed. Every other order goes to its
``sign()``. A pass that reached the plane counts as the plane's word for
``offline_grace``.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from axor_wrap.agents.swarm_signer import SwarmSigner

Get = Callable[[str], Any]
Post = Callable[[str, dict], Any]


def pump(signer: SwarmSigner, get: Get, post: Post) -> int:
    """One pass. Returns how many orders it answered. ``get`` and ``post``
    raise on a failure; a pass that fails part-way is safe to repeat (a
    spawn asked again gets the same signature)."""
    base = f"/v1/swarms/{signer.swarm}"
    orders = get(f"{base}/orders")["orders"]
    signer.plane_seen()
    for item in orders:
        order = item["order"]
        if order.get("kind") == "fence":
            signer.fenced(str(order.get("slot")), int(order.get("attempt", 0)))
            answer: dict = {"seen": True}
        else:
            answer = signer.sign(order)
        post(f"{base}/orders/{item['n']}/answer", answer)
    return len(orders)
