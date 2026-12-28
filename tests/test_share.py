"""Shares of a lead's tree: each narrows the one above, and is refused when
anything of it does not hold (agents/share)."""
from __future__ import annotations

import copy
import dataclasses

import pytest
from axor_core.federation import org as fo
from axor_core.kernel import composition as comp
from axor_core.kernel import org as ko

from axor_wrap import keys as kk
from axor_wrap.agents import share

NOW = 1_800_000_000
CLAUDE, CODEX = {"runtime": "claude-code", "provider": "anthropic"}, {"runtime": "codex", "provider": "openai"}
LANES = {"agents": 6, "spawns_total": 20, "run_tokens": 1_000_000, "lead": "lead@1", "templates": {"lead@1": CLAUDE, "coder@1": CLAUDE, "codex@1": CODEX},
         "lanes": {"work": {"template": "coder@1", "share": 100, "tokens": 40, "paths": ["src/**", "tests/**"]},
                   "far": {"template": "codex@1", "share": 50, "tokens": 20, "paths": ["src/**"], "hosts": ["bob"]},
                   "parts": {"template": "lead@1", "share": 50, "tokens": 10, "spawn_into": ["work"], "max_depth": 1}}}
C = comp.parse(LANES)
HOSTS = {"self": comp.Host(9), "bob": comp.Host(4, ("codex",))}


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """(the operator's grant, the root's key, who checks the operator)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ada = kk.init("acme", "ada", now=NOW - 100)
    key, public = fo.new_key()
    grant = share.root(ada, "p1", to=public, paths=["src/**", "tests/**"], composition=LANES, lasts_s=3600, now=NOW)
    state = ko.root_state([ada["genesis"]], ada["pinned"], NOW, fo.verify, {})
    return grant, key, share.by_operator(state, None, kk.namespace(ada, "p1"))


def _hold(chain, cuts, now=NOW + 1, program="p1", c=None):
    grant, _, operator = chain
    return share.holds(grant, cuts, program=program, now=now, operator=operator, composition=c)


def _cut(chain, above=None, key="", *, lane="work", node="api", paths=("src/api/**",), live=(), c=C, to="", **over):
    above = above or _hold(chain, [])
    req = comp.SpawnRequest(above.node, above.lane, lane, tuple(paths), node)
    return share.cut(above, key or chain[1], **{"req": req, "state": comp.CompositionState(live=tuple(live), hosts=HOSTS), "composition": c, "to": to,
                                                "lasts_s": 600, "now": NOW, **over})


def _parent(chain):
    key, public = fo.new_key()
    doc = _cut(chain, lane="parts", to=public)
    return key, doc, _hold(chain, [doc])


def test_a_grant_and_what_is_cut_from_it_hold_down_to_a_leaf(chain):
    key, parent, held = _parent(chain)
    assert (held.node, held.lane, held.host, bool(held.to)) == ("api", "parts", "self", True)
    leaf = _cut(chain, held, key, node="api--routes", paths=["src/api/routes.py"], live=[share.live(held, "root")])
    got = _hold(chain, [parent, leaf])
    assert (got.lane, got.to, got.tokens) == ("work", "", 100_000) and share.granted(chain[0]) == C


def test_the_computer_and_the_tokens_are_what_comes_of_the_lane(chain):
    got = _hold(chain, [_cut(chain, lane="far", to="ab" * 32)])
    assert (got.host, got.tokens, got.to) == ("bob", 200_000 // 3, "")


@pytest.mark.parametrize(("over", "reason"), [
    ({"lane": "gone"}, "no_lane"), ({"paths": ["docs/x.md"]}, "lane_paths"), ({"paths": ["**"]}, "lane_paths"),
    ({"live": [comp.Live("db", "root", "work", "self", ("src/**",), 1)]}, "paths_taken"),
    ({"live": [comp.Live(str(i), "root", "work", "self", (f"src/{i}",), 1) for i in range(5)]}, "agents"),
    ({"state": comp.CompositionState(spawns=20)}, "spawns_total"), ({"state": comp.CompositionState(used={"work": 395_000})}, "lane_tokens"),
    ({"lane": "far", "state": comp.CompositionState()}, "no_host")])
def test_the_signer_signs_nothing_the_lanes_do_not_admit(chain, over, reason):
    """Whoever asked it, and whatever they had checked."""
    with pytest.raises(share.Refused) as no:
        _cut(chain, **over)
    assert no.value.reason == reason


def test_who_asks_in_another_s_name_gets_nothing(chain):
    key, _, held = _parent(chain)
    live = share.live(held, "root")
    for asks in (comp.SpawnRequest("root", "", "work", ("src/x.py",), "x"), comp.SpawnRequest("api", "", "work", ("src/api/x.py",), "x"),
                 comp.SpawnRequest("api", "parts", "far", ("src/api/x.py",), "x")):
        with pytest.raises(share.Refused):
            _cut(chain, held, key, req=asks, live=[live])
    leaf = _hold(chain, [_cut(chain)])
    with pytest.raises(share.Refused, match="may not be passed on"):
        _cut(chain, leaf, key)
    with pytest.raises(share.Refused, match="your time is over"):
        _cut(chain, now=NOW + 3600)


def test_a_child_lasts_no_longer_than_the_share_above(chain):
    assert _hold(chain, [_cut(chain, lasts_s=10**6)]).not_after == NOW + 3600


def _signed(body, key):
    return fo.sign(body, key)


@pytest.mark.parametrize(("wider", "why"), [
    ({"not_after": NOW + 9999}, "more than that of root"), ({"paths": ["src/**", "docs/**"]}, "more than that of root"), ({"tokens": 0}, "more than"),
    ({"to": "ab" * 32}, "nobody of lane work starts others"), ({"host": "bob"}, "may not run on bob"), ({"lane": "gone"}, "no lane 'gone'"),
    ({"lane": "far"}, "may not run on self"), ({"lane": "", "node": "api"}, "only it has no lane")])
def test_a_link_wider_than_what_is_above_does_not_hold_though_rightly_signed(chain, wider, why):
    body = copy.deepcopy(_cut(chain)["body"])
    body["share"].update(wider)
    with pytest.raises(share.Refused, match=why):
        _hold(chain, [_signed(body, chain[1])])


def test_a_share_is_held_to_the_lanes_in_force_not_to_those_it_was_cut_under(chain):
    doc = _cut(chain)
    fewer = comp.narrow(C, "work", {"share": 10})
    assert _hold(chain, [doc], c=fewer)                           # a lower ceiling ends nobody
    with pytest.raises(share.Refused, match="not within the lanes in force") as no:
        _hold(chain, [doc], c=comp.narrow(C, "work", {"paths": ["tests/**"]}))
    assert no.value.reason == "lane_paths"
    more = dataclasses.replace(C, lanes={**C.lanes, "docs": dataclasses.replace(C.lanes["work"], name="docs")})
    assert _hold(chain, [_cut(chain, lane="docs", c=more)], c=more).lane == "docs"        # a newer version has a lane the grant had not


def test_the_same_share_with_more_tokens_keeps_what_is_below_it(chain):
    key, parent, held = _parent(chain)
    leaf = _cut(chain, held, key, node="api--routes", paths=["src/api/routes.py"], live=[share.live(held, "root")])
    more = share.again(parent, chain[1], tokens=held.tokens + 5)
    with pytest.raises(share.Refused, match="not cut from"):
        _hold(chain, [more, leaf])
    above = _hold(chain, [more])
    assert above.tokens == held.tokens + 5 and _hold(chain, [more, share.again(leaf, key, of=above.digest)]).node == "api--routes"


def test_a_chain_that_was_touched_does_not_hold(chain):
    grant, key, operator = chain
    good = _cut(chain)
    assert _hold(chain, [good])
    with pytest.raises(share.Refused, match="not signed"):       # another key
        _hold(chain, [_signed(good["body"], fo.new_key()[0])])
    with pytest.raises(share.Refused, match="not signed"):       # changed after it was signed
        _hold(chain, [{**good, "body": {**good["body"], "share": {**good["body"]["share"], "tokens": 200_000}}}])
    with pytest.raises(share.Refused, match="not cut from"):     # another tree's
        _hold(chain, [_signed({**good["body"], "share": {**good["body"]["share"], "of": "0" * 64}}, key)])
    with pytest.raises(share.Refused, match="for p1"):
        _hold(chain, [], program="p2")
    with pytest.raises(share.Refused, match="has ended"):
        _hold(chain, [good], now=NOW + 601)
    wider = copy.deepcopy(grant)
    wider["doc"]["body"]["share"]["composition"]["agents"] = 50
    with pytest.raises(share.Refused, match="does not hold"):
        share.holds(wider, [], program="p1", now=NOW + 1, operator=operator)
    with pytest.raises(share.Refused, match="only the operator's"):       # a second grant below
        _hold(chain, [grant["doc"]])


@pytest.mark.parametrize("odd", [{"v": 1}, {"sandbox": "off"}, {"tokens": True}, {"tokens": -1}, {"paths": []}, {"to": "x"},
                                 {"host": 5}, {"aside": {"work": [1, 1]}}, {"aside": {"work": 1}}, {"composition": {}}])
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
