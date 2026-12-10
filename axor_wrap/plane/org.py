"""The org at the adapter (axor-core plan O1–O5, spec v2 Ch.7).

The only org key a node trusts is the root public key from LOCAL config
(``AXOR_ORG_ROOT`` or the saved connection), never one that arrived over the
plane. Certificates, revocation lists and admin signatures may arrive over the
plane because each is verified against that root here
(:class:`axor_core.federation.org.OrgTrust`).

What the org may do to a node is the closed narrowing set
(:func:`axor_core.kernel.org.org_command_refusal`): stop, pause, budget down,
revoke a capability, a ceiling policy, fence. Above the blast-radius threshold a
command needs two distinct certified admins. Ceilings are intersected with the
node's local config; a ceiling that would widen it is a no-op reported
``rejected_widening``. Every org command applied is kept in :attr:`OrgState.log`
with who signed it and why — the developer sees what the org did to their agent.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from axor_core.federation.org import OrgTrust
from axor_core.kernel.org import (
    Posture,
    intersect,
    org_command_refusal,
    quorum_refusal,
    selector_matches,
    tool_refusal,
)

ENV_ORG_ROOT = "AXOR_ORG_ROOT"
ENV_ORG_SEAT = "AXOR_ORG_SEAT"

_log = logging.getLogger("axor.wrap.plane.org")


def _verifier(pubkey_hex: str) -> Any:  # noqa: ANN401 - a core Verifier
    from axor_core.federation.signing import Ed25519Verifier

    return Ed25519Verifier(bytes.fromhex(pubkey_hex))


def pinned_root() -> str:
    """The org root public key from local config, or "" (no org)."""
    raw = os.environ.get(ENV_ORG_ROOT, "")
    if raw:
        return raw.strip()
    from axor_wrap import connection

    return str(connection.load().get("org_root") or "")


def seat_meta() -> dict:
    """What selectors match this node on: kind, team, federation (local)."""
    raw = os.environ.get(ENV_ORG_SEAT, "")
    if raw:
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except ValueError:
            _log.warning("%s is not a JSON object — no seat metadata", ENV_ORG_SEAT)
    from axor_wrap import connection

    saved = connection.load().get("org_seat")
    return dict(saved) if isinstance(saved, dict) else {}


def _posture(raw: Any) -> Posture | None:  # noqa: ANN401
    if not isinstance(raw, dict):
        return None

    def names(key: str) -> frozenset[str] | None:
        v = raw.get(key)
        return frozenset(str(x) for x in v) if isinstance(v, list) else None

    cap = raw.get("budget_cap_calls")
    hosts = raw.get("remote_spawn_hosts")
    return Posture(
        tools=names("tools"), models=names("models"),
        budget_cap_calls=cap if isinstance(cap, int) and not isinstance(cap, bool) else None,
        remote_spawn_hosts=tuple(str(h) for h in hosts) if isinstance(hosts, list) else None,
        lease_required=raw.get("lease_required") is True,
        require_attestation=raw.get("require_attestation") is True,
    )


@dataclass
class OrgState:
    """One node's org: the pinned root and what the org has narrowed."""

    trust: OrgTrust
    meta: dict
    local: Posture = field(default_factory=Posture)
    seq: int = 0
    quorum_nodes: int = 10
    ceilings: list[Posture] = field(default_factory=list)
    revoked: set[str] = field(default_factory=set)
    fences: list[dict] = field(default_factory=list)
    log: list[dict] = field(default_factory=list)

    @classmethod
    def from_config(cls, node_id: str, local: Posture | None = None) -> OrgState | None:
        root = pinned_root()
        if not root:
            return None
        try:
            trust = OrgTrust(_verifier(root), _verifier)
        except (ValueError, ImportError) as exc:
            _log.warning("axor: the pinned org root is unusable (%s) — no org", exc)
            return None
        return cls(trust, {**seat_meta(), "node_id": node_id}, local or Posture())

    def effective(self) -> tuple[Posture, tuple[str, ...]]:
        posture, widened = intersect(self.local, self.ceilings)
        if self.revoked:
            from dataclasses import replace

            posture = replace(posture, revoked=posture.revoked | frozenset(self.revoked))
        return posture, widened

    def tool_refusal(self, tool: str) -> str | None:
        return tool_refusal(self.effective()[0], tool)

    def _reach(self, payload: dict) -> tuple[int, int]:
        """How far a command reaches, as its signers stated it — never less
        than its selector implies: without a ``federation`` key a selector is
        taken to reach more than one federation."""
        selector = payload.get("selector") or {}
        feds = payload.get("reach_federations")
        feds = feds if isinstance(feds, int) and not isinstance(feds, bool) else 1
        if "federation" not in selector:
            feds = max(feds, 2)
        nodes = payload.get("reach_nodes")
        nodes = nodes if isinstance(nodes, int) and not isinstance(nodes, bool) else 1
        return feds, nodes

    def apply(self, session: Any, document: dict, now: float | None = None) -> tuple[str, str]:  # noqa: ANN401
        """Verify and apply one org document to ``session`` (a PlaneSession).
        Returns (effect kind, detail) for the ack upstream."""
        now = time.time() if now is None else now
        revocations = document.get("revocations")
        if isinstance(revocations, dict):
            self.trust.take_revocations(revocations)
        payload = document.get("payload")
        if not isinstance(payload, dict):
            return "sig_invalid", "no org payload"
        signers = self.trust.admin_signers(payload, document.get("signatures") or [],
                                           document.get("admin_certs") or [], now)
        if not signers:
            return "sig_invalid", "not signed by a certified org admin"
        seq = payload.get("seq")
        if not isinstance(seq, int) or seq <= self.seq:
            return "noop_stale", f"org seq {seq} already applied"
        if not selector_matches(payload.get("selector") or {}, self.meta):
            self.seq = seq
            return "noop_not_addressed", "the selector does not reach this node"
        delta = payload.get("delta") or {}
        if not isinstance(delta, dict):
            return "sig_invalid", "malformed org delta"
        refusal = org_command_refusal(delta)
        if refusal is not None:
            return "sig_role_insufficient", refusal
        feds, nodes = self._reach(payload)
        refusal = quorum_refusal(signers, feds, nodes, self.quorum_nodes)
        if refusal is not None:
            return "quorum_insufficient", refusal
        self.seq = seq
        entry = {"seq": seq, "delta": delta, "signers": sorted(signers),
                 "reason": str(payload.get("reason", ""))}
        # transparency: what the org did to this agent, and who signed it
        self.log.append(entry)
        _log.warning("axor: org command applied to %s by %s: %s (%s)",
                     self.meta.get("node_id"), ", ".join(sorted(signers)),
                     sorted(delta), entry["reason"])
        if session.stopped:
            return "noop_absorbed", "node is stopped"
        detail = ""
        if delta.get("stop") is True:
            session.stopped = True
        if delta.get("pause") is True:
            session.paused = True
        if "budget_cap" in delta:
            current = session.budget_cap_calls
            if current is not None and delta["budget_cap"] > current:
                return "rejected_widening", f"cap {delta['budget_cap']} > {current}"
            session.budget_cap_calls = delta["budget_cap"]
        if "revoke_capability" in delta:
            self.revoked.add(delta["revoke_capability"].lower())
        if "policy" in delta:
            ceiling = _posture(delta["policy"])
            if ceiling is None:
                return "sig_invalid", "malformed org policy"
            self.ceilings.append(ceiling)
            _, widened = intersect(self.local, [ceiling])
            if widened:
                detail = "rejected_widening: " + "; ".join(widened)
        if isinstance(delta.get("fence"), dict):
            self.fences.append(dict(delta["fence"]))
        return "applied", detail


__all__ = ["ENV_ORG_ROOT", "ENV_ORG_SEAT", "pinned_root", "seat_meta", "OrgState"]
