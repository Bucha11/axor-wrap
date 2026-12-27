"""The operator-key posture: what this machine believes of the plane while its
organization signs with operators' keys (``connect --operator-key``, or those
the plane listed at the first connect), and no org root is pinned
(axor_wrap.agents.signed is that one, and it wins).

* **what narrows is taken unsigned**: a skill turned off, the brake;
* **what widens needs an operator's signature**: the team's rules and skills
  come only from the last policy an operator signed, never an older one, or
  one a paired device approved on this machine;
* commands (pause, stop, a cap) are checked end to end against the same keys.

Keys come only from LOCAL config, never over the channel.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.agents.signed import _both_off, _canonical, verify

ENV_KEYS = "AXOR_OPERATOR_KEYS"


def operator_keys() -> dict[str, str]:
    """``{operator: ed25519 public key hex}`` — the environment, else the
    saved connection."""
    raw = os.environ.get(ENV_KEYS)
    if raw:
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        if isinstance(value, dict) and value:       # an empty one opens nothing
            return {str(k): str(v) for k, v in value.items()}
        # unreadable: never a silent fall to the open posture — the saved keys
        import logging

        logging.getLogger("axor.wrap.agents.operator_keys").warning(
            "%s is not a JSON object of operator keys — using the saved ones", ENV_KEYS)
    from axor_wrap import connection

    saved = connection.load().get("operator_keys")
    return {str(k): str(v) for k, v in saved.items()} if isinstance(saved, dict) else {}


def approved_path() -> Path:
    """The team's policy as a paired device approved it on this machine."""
    from axor_wrap import connection

    return connection.path().parent / "approved-policy.json"


def approve_policy(payload: Any) -> int:  # noqa: ANN401
    """Keep ``payload`` (GET /v1/coding/policy/document's) as this machine's
    approved policy; its seq. A paired device with control rights is trusted
    on this machine the way an operator's signature is everywhere."""
    if not isinstance(payload, dict) or payload.get("kind") != "coding_policy" \
            or not isinstance(payload.get("seq"), int):
        raise ValueError("not the team's policy document")
    _canonical(payload)          # one JCS refuses is not taken
    path = approved_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"payload": payload}), encoding="utf-8")
    os.replace(tmp, path)
    return payload["seq"]


def approved_policy() -> dict | None:
    try:
        doc = json.loads(approved_path().read_text(encoding="utf-8")).get("payload")
    except (OSError, ValueError, AttributeError):
        return None
    ok = isinstance(doc, dict) and doc.get("kind") == "coding_policy" \
        and isinstance(doc.get("seq"), int)
    return doc if ok else None


def trusted_policy(keys: dict[str, str], policy: dict | None,
                   min_seq: int) -> tuple[dict | None, int, bool]:
    """``(policy to apply, newest signed seq, whether its widening part was
    signed)``. What narrows passes through; rules and team skills come only
    from a signed document at least as new as ``min_seq`` — or from one a
    paired device approved on this machine, when it is newer."""
    if not isinstance(policy, dict):
        return policy, min_seq, False
    out: dict = {k: policy[k] for k in ("skills_off", "brake") if k in policy}
    # providers turned off narrow: taken as the plane says; one turned back on
    # widens, so what the signed policy turned off stays off until it is signed
    if isinstance(policy.get("providers"), dict):
        out["providers"] = policy["providers"]
    # the repositories it lists narrow too: kept beside what was signed, and
    # where both name some only those both name (rules.team_repos) — an
    # unsigned empty list widens nothing
    plane_rules = policy.get("rules") if isinstance(policy.get("rules"), dict) else {}
    if isinstance(plane_rules.get("repos"), list) and plane_rules["repos"]:
        out["repos"] = [str(x) for x in plane_rules["repos"] if isinstance(x, str)]
    doc = verify(keys, policy.get("signed"))
    if doc is not None and (doc.get("kind") != "coding_policy" or not isinstance(doc.get("seq"), int)):
        doc = None
    mine = approved_policy()
    if mine is not None and (doc is None or mine["seq"] > doc["seq"]):
        doc = mine
    if doc is not None and doc["seq"] >= min_seq:
        if isinstance(doc.get("rules"), dict):
            out["rules"] = doc["rules"]
        out["skills_team"] = [s for s in doc.get("skills_team") or [] if isinstance(s, dict)]
        if isinstance(doc.get("providers"), dict):
            out["providers"] = _both_off(out.get("providers"), doc["providers"])
        return out, doc["seq"], True
    # nothing signed (or older than what was seen): no rule relaxed, no
    # team skill installed — and any installed one removed
    out["skills_team"] = []
    return out, min_seq, False


class MachinePolicy:
    """The plane's coding policy as this machine takes it outside a sidecar, in
    the posture it was connected in: under a pinned org root, or with operator
    keys, what widens only as it was signed; with neither, as the plane says."""

    def __init__(self) -> None:
        self._seq = 0
        self._revoked: set[str] = set()

    def take(self, answer: dict) -> dict:
        from axor_wrap.agents import signed

        if pinned := signed.org_root():
            trust = signed.OrgTrust(pinned, policy_namespace=signed.policy_namespace())
            return signed.trusted_policy(trust, answer)[0] or {}
        roots = operator_keys()
        if not roots:
            return answer
        # every key revoked trusts nobody, never the plane
        keys = apply_operators(roots, answer.get("operators"), self._revoked)
        policy, self._seq, _ = trusted_policy(keys, answer, self._seq)
        return policy or {}


def fingerprint(keys: dict[str, str]) -> str:
    """A short digest of a keyset to compare by eye — the same the plane's
    Connect page shows (axor_backend.signing.fingerprint)."""
    if not keys:
        return ""
    line = "\n".join(sorted(f"{op}={str(k).lower()}" for op, k in keys.items()))
    digest = hashlib.sha256(line.encode()).hexdigest()[:16]
    return " ".join(digest[i:i + 4] for i in range(0, 16, 4))


def apply_operators(roots: dict[str, str], operators: Any,  # noqa: ANN401
                    revoked: set[str]) -> dict[str, str]:
    """The keys to trust now: the ROOTS (this machine's own config) and every
    key the plane lists that a trusted key vouched for, worked out from the
    roots each time — so revoking a key also drops every key trusted only
    through it. Revoked keys (the plane's word; it only narrows) accumulate in
    ``revoked`` and are never trusted again, roots included."""
    if isinstance(operators, dict):
        revoked.update(str(r) for r in operators.get("revoked") or [])
        listed = [e for e in operators.get("endorsed") or [] if isinstance(e, dict)]
    else:
        listed = []
    out = {k: v for k, v in roots.items() if k not in revoked}
    grew = True
    while grew:
        grew = False
        for e in listed:
            op, pubkey = str(e.get("operator", "")), str(e.get("pubkey", "")).lower()
            if op in out or op in revoked:
                continue
            endorsement = e.get("endorsement")
            payload = verify(out, endorsement)
            if payload and payload.get("kind") == "operator_key" \
                    and payload.get("operator") == op and payload.get("pubkey") == pubkey:
                out[op] = pubkey
                grew = True
    return out


def command_verifier(keys: dict[str, str], node_id: str) -> Callable[[Any, int, dict, bool], str | None]:
    """Checks a command for ``node_id`` against ``keys`` as they are when it
    comes (the caller's own dict: a vouched key added, a revoked one dropped)."""
    def check(command: Any, version: int, delta: dict, _replay: bool = False) -> str | None:  # noqa: ANN401
        from axor_wrap.plane.session import _verify_ed25519

        if not isinstance(command, dict):
            return "the command is not signed"
        operator, stamp, sig = (command.get(k) for k in ("operator", "timestamp", "sig"))
        pubkey = keys.get(operator) if isinstance(operator, str) else None
        if pubkey is None or not isinstance(stamp, str) or not isinstance(sig, str) or \
                not _verify_ed25519(pubkey, _canonical({"node_id": node_id, "version": version,
                                                        "body": delta, "timestamp": stamp}), sig):
            return f"operator={operator!r}"
        return None
    return check
