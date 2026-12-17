"""A colleague joins the owner's org (PG11 step 3): request, invite, accept."""
from __future__ import annotations

import json

import pytest

from axor_wrap import keys as kk


def test_a_colleague_s_keys_are_whole_after_the_admin_s_invite(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "ada"))
    ada = kk.init("acme", "ada")
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    req = kk.request("acme", "bob")
    with pytest.raises(SystemExit):
        kk.load()                                    # waits for the invite
    monkeypatch.setenv("HOME", str(tmp_path / "ada"))
    inv = json.loads(json.dumps(kk.invite(ada, req)))
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    with pytest.raises(SystemExit):
        kk.accept(inv, "sha256:not-the-root")        # a root nobody told them
    bob = kk.accept(inv, ada["pinned"])
    assert bob["certs"]["operator"]["body"]["serial"].startswith("op-bob-")
    # bob signs his own spec, with the org's word, under ada's root
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko

    signed = kk.sign_spec(bob, "bob-swarm", {"lanes": {"w": {"replicas": 1}}}, 1)
    root = ko.root_state([ada["genesis"]], ada["pinned"], signed["doc"]["body"]["issued_at"],
                         fo.verify, {})
    auth = ko.chain_valid(root, signed["chain"], signed["doc"],
                          signed["doc"]["body"]["issued_at"], None, fo.verify)
    assert isinstance(auth, ko.Authority) and auth.namespace == "operator/bob"


def test_an_invite_for_other_keys_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "ada"))
    ada = kk.init("acme", "ada")
    monkeypatch.setenv("HOME", str(tmp_path / "eve"))
    other = kk.request("acme", "bob")
    monkeypatch.setenv("HOME", str(tmp_path / "ada"))
    inv = kk.invite(ada, other)
    monkeypatch.setenv("HOME", str(tmp_path / "bob"))
    kk.request("acme", "bob")
    with pytest.raises(SystemExit, match="not for the keys made here"):
        kk.accept(inv, ada["pinned"])
    monkeypatch.setenv("HOME", str(tmp_path / "bob2"))
    with pytest.raises(SystemExit):
        kk.invite({**ada, "sk": {}}, other)          # not the admin
