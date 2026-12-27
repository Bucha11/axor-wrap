"""The client's side of the hosted swarm controller (plan M13): it carries
the plane's pending orders to the local signer and the answers back.

The orders are taken in the plane's order. A ``fence`` goes to the signer's
``fenced()``, so a respawn after it is signed. Every other order goes to its
``sign()``. A pass that reached the plane counts as the plane's word for
``offline_grace``.

Before the orders, the signer takes what the operator signed since its last
pass (axor Keys posts it): a newer spec version, with the org's word that it
is current, and the narrowing commands it has not applied yet.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from axor_wrap.agents.swarm_signer import SwarmSigner

Get = Callable[[str], Any]
Post = Callable[[str, dict], Any]

log = logging.getLogger(__name__)


def take_documents(signer: SwarmSigner, docs: dict) -> None:
    """The spec and commands as signed, from the plane. What does not hold is
    refused by the signer and logged; nothing here widens on its own."""
    if isinstance(docs.get("org"), dict):
        try:
            signer.trust.ingest(docs["org"])
        except Exception:  # noqa: BLE001 - the plane's input never stops a pass
            log.exception("the org's word from the plane could not be taken")
    signer.stand_again()
    ceiling = docs.get("ceiling")
    if isinstance(ceiling, dict):
        seq = ceiling.get("doc", {}).get("body", {}).get("seq") \
            if isinstance(ceiling.get("doc"), dict) else None
        if isinstance(seq, int) and seq > signer.ceiling_seq:
            why = signer.take_ceiling(ceiling)
            if why:
                log.warning("org ceiling %s not taken: %s", seq, why)
    if signer.locked:                  # nothing is put in force without the ceiling it had
        return
    spec = docs.get("spec")
    try:
        seq = spec["doc"]["body"]["seq"]
    except (TypeError, KeyError):
        seq = None
    if isinstance(seq, int) and (signer.effective is None or seq > signer.effective.spec.seq):
        why = signer.take_spec(spec)
        if why:
            log.warning("spec %s not taken: %s", seq, why)
    for env in docs.get("commands") or []:
        if signer.effective is None:
            break
        try:
            doc_id = env["doc"]["body"]["doc_id"]
        except (TypeError, KeyError):
            continue
        if doc_id not in signer.effective.applied:
            why = signer.take_command(env)
            if why:
                log.warning("command %s not taken: %s", doc_id, why)


def pump(signer: SwarmSigner, get: Get, post: Post) -> int:
    """One pass. Returns how many orders it answered: one that waits for an
    agent's lease to end is left pending, and asked again on the next pass.
    ``get`` and ``post`` raise on a failure; a pass that fails part-way is safe
    to repeat (a spawn asked again gets the same signature)."""
    base = f"/v1/swarms/{signer.swarm}"
    take_documents(signer, get(f"{base}/documents"))
    got = get(f"{base}/orders")
    orders, signer.spent = got["orders"], got.get("spent")
    signer.plane_seen()
    answered = 0
    for item in orders:
        order = item["order"]
        if order.get("kind") == "fence":
            signer.fenced(str(order.get("slot")), int(order.get("attempt", 0)))
            answer: dict = {"seen": True}
        else:
            answer = signer.sign(order)
            if "wait" in answer:
                continue
        post(f"{base}/orders/{item['n']}/answer", answer)
        answered += 1
    return answered
