"""Shares of a lead's tree: each narrows the one above, and is refused when
anything of it does not hold (agents/share)."""
from __future__ import annotations

import copy

import pytest
from axor_core.federation import org as fo
from axor_core.kernel import org as ko

from axor_wrap import keys as kk
from axor_wrap.agents import share
from axor_wrap.agents.pieces import inside

NOW = 1_800_000_000


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """(the operator's grant, the root's key, who checks the operator)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada", now=NOW - 100)
    key, public = fo.new_key()
    grant = share.root(ada, "p1", to=public, paths=["src/**", "tests/**"], agents=6, starts=20, tokens=1000, lasts_s=3600, now=NOW,
                       neighbours=["bob", "cleo"])
    state = ko.root_state([ada["genesis"]], ada["pinned"], NOW, fo.verify, {})
    return grant, key, share.by_operator(state, None, kk.namespace(ada, "p1"))


def _hold(chain, cuts, now=NOW + 1, program="p1"):
    grant, _, operator = chain
    return share.holds(grant, cuts, program=program, now=now, operator=operator)


def _cut(chain, above=None, key="", **over):
    grant, root_key, _ = chain
    above = above or _hold(chain, [])
    said = {"node": "api", "to": "", "paths": ["src/api/**"], "agents": 1, "starts": 0, "tokens": 100, "leads": False, "lasts_s": 600,
            "taken": share.Taken(), "living": {}, "files": ["src/api/a.py", "src/db/a.py"], "now": NOW, **over}
    return share.cut(above, key or root_key, **said)


def test_a_grant_and_what_is_cut_from_it_hold_down_to_a_leaf(chain):
    mid_key, mid_public = fo.new_key()
    parent = _cut(chain, leads=True, to=mid_public, agents=3, starts=5, tokens=500)
    held = _hold(chain, [parent])
    assert (held.node, held.agents, held.levels) == ("api", 3, 1)
    leaf = _cut(chain, held, mid_key, node="api--routes", paths=["src/api/routes.py"])
    assert _hold(chain, [parent, leaf]).levels == 0


@pytest.mark.parametrize(("over", "why"), [
    ({"paths": ["docs/x.md"]}, "not within your files"),
    ({"paths": ["**"]}, "not within your files"),
    ({"living": {"db": ["src/**"]}}, "wait for the one that works on it"),
    ({"taken": share.Taken(agents=6)}, "0 of your 6 are free"),
    ({"agents": 6, "leads": True, "to": "ab" * 32, "starts": 1}, "5 of your 6 are free"),
    ({"taken": share.Taken(starts=20)}, "0 of your 20 are left"),
    ({"starts": 20, "leads": True, "to": "ab" * 32}, "21 starts"),
    ({"tokens": 1001}, "1,000 of your 1,000"),
    ({"tokens": 0}, "tokens"),
    ({"taken": share.Taken(tokens=950)}, "50 of your 1,000"),
    ({"now": NOW + 3600}, "your time is over"),
    ({"neighbours": ["eve"]}, "eve: no neighbour that is allowed"),
])
def test_what_is_more_than_the_share_above_is_refused_with_the_reason(chain, over, why):
    with pytest.raises(share.Refused, match=why):
        _cut(chain, **over)


def test_a_parent_passes_on_the_neighbours_it_was_given_and_no_other(chain):
    mid_key, mid_public = fo.new_key()
    parent = _cut(chain, leads=True, to=mid_public, agents=3, starts=5, tokens=500, neighbours=["bob"])
    held = _hold(chain, [parent])
    assert held.neighbours == ("bob",) and _hold(chain, []).neighbours == ("bob", "cleo")
    piece = _cut(chain, held, mid_key, node="api--routes", paths=["src/api/routes.py"], neighbours=["bob"])
    assert _hold(chain, [parent, piece]).neighbours == ("bob",)
    with pytest.raises(share.Refused, match="cleo: no neighbour"):
        _cut(chain, held, mid_key, node="api--routes", paths=["src/api/routes.py"], neighbours=["cleo"])


def test_nobody_leads_below_a_parent_and_a_leaf_cuts_nothing(chain):
    mid_key, mid_public = fo.new_key()
    parent = _hold(chain, [_cut(chain, leads=True, to=mid_public, agents=3, starts=5)])
    with pytest.raises(share.Refused, match="nobody below you may lead"):
        _cut(chain, parent, mid_key, leads=True, to="ab" * 32, starts=1, agents=2)
    leaf = _hold(chain, [_cut(chain)])
    with pytest.raises(share.Refused, match="may not be passed on"):
        _cut(chain, leaf, mid_key)


def test_a_child_lasts_no_longer_than_the_share_above(chain):
    assert _hold(chain, [_cut(chain, lasts_s=10**6)]).not_after == NOW + 3600


def _signed(body, key):
    return fo.sign(body, key)


@pytest.mark.parametrize("wider", [{"agents": 6}, {"starts": 20}, {"tokens": 1001}, {"tokens": 0}, {"not_after": NOW + 9999},
                                   {"paths": ["src/**", "docs/**"]}, {"levels": 2, "to": "ab" * 32, "starts": 5},
                                   {"neighbours": ["eve"]}])
def test_a_link_wider_than_the_one_above_does_not_hold_though_rightly_signed(chain, wider):
    body = copy.deepcopy(_cut(chain)["body"])
    body["share"].update(wider)
    with pytest.raises(share.Refused, match="more than that of root"):
        _hold(chain, [_signed(body, chain[1])])


def test_a_chain_that_was_touched_does_not_hold(chain):
    grant, key, operator = chain
    good = _cut(chain)
    assert _hold(chain, [good])
    with pytest.raises(share.Refused, match="not signed"):       # another key
        _hold(chain, [_signed(good["body"], fo.new_key()[0])])
    with pytest.raises(share.Refused, match="not signed"):       # changed after it was signed
        _hold(chain, [{**good, "body": {**good["body"], "share": {**good["body"]["share"], "tokens": 200}}}])
    with pytest.raises(share.Refused, match="not cut from"):     # another tree's
        _hold(chain, [_signed({**good["body"], "share": {**good["body"]["share"], "of": "0" * 64}}, key)])
    with pytest.raises(share.Refused, match="for p1"):
        _hold(chain, [], program="p2")
    with pytest.raises(share.Refused, match="has ended"):
        _hold(chain, [good], now=NOW + 601)
    wider = copy.deepcopy(grant)
    wider["doc"]["body"]["share"]["agents"] = 50
    with pytest.raises(share.Refused, match="does not hold"):
        share.holds(wider, [], program="p1", now=NOW + 1, operator=operator)
    with pytest.raises(share.Refused, match="only the operator's"):       # a second grant below
        _hold(chain, [grant["doc"]])


@pytest.mark.parametrize("odd", [{"v": 2}, {"sandbox": "off"}, {"agents": True}, {"tokens": -1}, {"paths": []}, {"to": "x"},
                                 {"neighbours": "bob"}, {"neighbours": ["../x"]}, {"neighbours": ["bob", "cleo"]}])
def test_an_unknown_version_field_or_shape_is_refused_not_passed_over(chain, odd):
    body = copy.deepcopy(_cut(chain)["body"])
    body["share"].update(odd)
    with pytest.raises(share.Refused):
        _hold(chain, [_signed(body, chain[1])])


def test_an_axor_that_does_not_know_shares_refuses_the_grant_as_a_statement_of_work(chain):
    """Its kind is one the operator may sign and nothing before this reads: no
    older machine takes it for a program, a spec or a command."""
    assert chain[0]["doc"]["body"]["kind"] == "grant"
    assert not {"swarm", "program", "action"} & set(chain[0]["doc"]["body"])


@pytest.mark.parametrize(("path", "within", "yes"), [
    ("src/a.py", ["src/**"], True), ("src/**", ["src/a.py"], False), ("src/**", ["src/*"], False), ("**/*.py", ["src/**"], False),
    ("src/x*", ["src/x", "src/x?*"], True), ("a/b/*", ["a/*/*"], True), ("src/**", ["src/a/**", "src/b/**"], False),
    ("tests/**", ["src/**", "tests/**"], True), ("src/a?c", ["src/abc"], False)])
def test_whether_a_pattern_stays_within_others(path, within, yes):
    assert inside(path, within) is yes
