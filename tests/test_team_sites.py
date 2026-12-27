"""The team's list of sites (Policy → Sites agents may reach) opens the sandbox of
an agent a host starts, taken as this machine takes every rule that widens."""
from __future__ import annotations

import json

import pytest

from axor_wrap.agents import rules
from tests.test_swarm_run import SPEC, _spawn, world  # noqa: F401 - the fixture

BASE = set(rules.REGISTRIES)
OWN = pytest.mark.parametrize("world", [{**SPEC, "egress": ["api.stripe.com"]}], indirect=True)


def _rules(*reach: str) -> dict:
    return {"rules": {"allow": [], "mode": "enforce", "exceptions": [], "trusted_sources": ["docs.acme.dev"],
                      "own": [], "reach": list(reach)}}


def _started(world, answer) -> set[str]:  # noqa: F811
    """What the sandbox of an agent started now is given."""
    _owner, signer, host, plane, started, _clock = world
    call = host.call

    def asked(method, path, body):
        if path != "/v1/coding/policy":
            return call(method, path, body)
        if isinstance(answer, Exception):
            raise answer
        return answer

    host.call = asked
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    return set(filter(None, started[-1].env["AXOR_EGRESS"].split(",")))


def test_a_team_with_no_policy_has_the_registries(world):  # noqa: F811
    assert _started(world, {"skills_off": []}) == BASE


@OWN
def test_the_team_s_list_and_what_the_swarm_alone_needs(world):  # noqa: F811
    assert _started(world, _rules("npm.acme.dev")) == \
        {"npm.acme.dev", "docs.acme.dev", "api.stripe.com"}


@OWN
@pytest.mark.parametrize("answer", [OSError("down"), [], None])
def test_a_policy_that_cannot_be_read_stops_no_agent_and_opens_nothing(world, answer):  # noqa: F811
    assert _started(world, answer) == {"api.stripe.com"}


def test_under_an_org_root_only_a_signed_list_opens(world, org, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AXOR_ORG_ROOT", org.trust().pinned)
    # the plane alone says so: the list is as if nobody had named one
    assert _started(world, _rules("evil.example.com")) == BASE


def test_under_an_org_root_the_signed_list_opens(world, org, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AXOR_ORG_ROOT", org.trust().pinned)
    answer = org.plane_policy({**_rules("npm.acme.dev"), "skills_team": []}, **_rules("evil.example.com"))
    assert _started(world, answer) == {"npm.acme.dev", "docs.acme.dev"}


def _operator():
    from axor_core.kernel.jcs import canonicalize
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(b"\x07" * 32)
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()

    def sign(reach: str) -> dict:
        doc = {"kind": "coding_policy", "org": "o", "seq": 2, "skills_team": [], **_rules(reach)}
        return {"payload": doc, "operator": "op", "sig": key.sign(canonicalize(doc)).hex()}

    return {"op": pub}, sign


def test_with_operator_keys_only_a_signed_list_opens(world, monkeypatch):  # noqa: F811
    keys, _sign = _operator()
    monkeypatch.setenv("AXOR_OPERATOR_KEYS", json.dumps(keys))
    assert _started(world, _rules("evil.example.com")) == BASE


def test_with_operator_keys_the_signed_list_opens(world, monkeypatch):  # noqa: F811
    keys, sign = _operator()
    monkeypatch.setenv("AXOR_OPERATOR_KEYS", json.dumps(keys))
    answer = {**_rules("evil.example.com"), "signed": sign("npm.acme.dev")}
    assert _started(world, answer) == {"npm.acme.dev", "docs.acme.dev"}


def test_a_machine_whose_only_operator_was_revoked_trusts_nobody(world, monkeypatch):  # noqa: F811
    keys, sign = _operator()
    monkeypatch.setenv("AXOR_OPERATOR_KEYS", json.dumps(keys))
    answer = {**_rules("evil.example.com"), "signed": sign("npm.acme.dev"),
              "operators": {"endorsed": [], "revoked": ["op"]}}
    assert _started(world, answer) == BASE
