"""A colleague's computer that does pieces for a lead here (axor_wrap.neighbours):
two homes, one remote, and a plane that keeps what is posted."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time

import pytest
from axor_core.federation.swarm_gateway import SwarmGateway

from axor_wrap import keys as kk
from axor_wrap import neighbours as nb
from axor_wrap.agents import factory, programs_here
from axor_wrap.agents import swarm_gateway as sg
from axor_wrap.agents.signed import OrgTrust
from axor_wrap.worker import WorkerError


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True,
                          check=True).stdout.strip()


class Two:
    """ada, whose lead gives pieces, and bob, whose computer does them."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.env, self.docs, self.asks, self.shown = tmp_path, monkeypatch, {}, {}, []
        (tmp_path / "acme").mkdir()
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", "acme/api.git")
        self.clone = tmp_path / "clone"
        _git(tmp_path, "clone", "-q", (tmp_path / "acme/api.git").as_posix(), str(self.clone))
        _git(self.clone, "commit", "-q", "--allow-empty", "-m", "base")
        _git(self.clone, "push", "-q", "origin", "HEAD:main")
        monkeypatch.setattr(programs_here, "cannot_run_here", lambda _r: "")
        self.at("ada")
        self.ada = kk.init("acme", "ada")

    def at(self, who):
        self.env.setenv("HOME", str(self.tmp / who))
        self.env.setenv("USERPROFILE", str(self.tmp / who))
        self.env.setenv("AXOR_HOST_DIR", str(self.tmp / who / "host"))

    def call(self, method, path, body):
        swarm = path.split("/")[3]
        if path.startswith("/v1/neighbours/"):
            return self.console(method, swarm, path.split("/")[4:], body)
        if method == "GET":
            if swarm not in self.docs:
                raise WorkerError("HTTP 404", status=404)
            return self.docs[swarm]
        if path.endswith("/spec"):
            self.docs[swarm] = {"spec": {k: body[k] for k in ("doc", "chain")}, "org": body["org"], "commands": []}
        elif path.endswith("/commands"):
            self.docs[swarm]["commands"].append(body)
        return {}

    def console(self, method, rid, what, body):
        """A request about a neighbour as the plane carries it."""
        r = self.asks.get(rid)
        if r is None:
            raise WorkerError("HTTP 404", status=404)
        if method == "POST":
            r.update({"offer": {"offer": body.get("code"), "state": "offered"}, "answer": {"answer": body.get("code"), "state": "answered"},
                      "again": {"state": "again", "why": body.get("why")}, "joined": {"state": "joined"}, "close": {"state": "closed"}}[what[0]])
        return r

    def asked(self):
        """ada, in the console, asks for bob's computer."""
        self.env.setattr("axor_wrap.machine.machine_id", lambda: f"h-{os.environ['HOME'].rsplit(os.sep, 1)[1]}")
        self.at("ada")
        self.env.setattr("axor_wrap.daemon.known_repos", lambda: [self.clone])
        self.env.setattr(nb, "_runtime", lambda said: said or "claude-code")
        self.asks["r1"] = {"id": "r1", "state": "asked", "machine_id": "h-bob", "host": "bobs-mac", "repo": "Acme/api", "who": "ada@acme.dev",
                           "name": "bob"}

    def yes(self, lines):
        self.shown = lines
        return True

    def offer(self, **over):
        self.at("bob")
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        return nb.offer(self.clone, **{"name": "bob", "at": f"127.0.0.1:{port}", "runtime": "claude-code", **over})

    def connect(self, **over):
        code = nb.pack(self.offer(**over))
        self.at("ada")
        _, answer = nb.add(code, ask=self.yes)
        self.at("bob")
        return nb.join(nb.pack(answer), self.call, ask=self.yes)

    def served(self, swarm):
        """bob's gateway as ``serve`` makes it."""
        self.at("bob")
        keys, docs = kk.load(), self.docs[swarm]
        trust = OrgTrust(keys["pinned"])
        trust.ingest({"root": [keys["genesis"]]})
        body = trust.spec(swarm, docs, owner="bob")
        e, home = nb._kept()["mine"][swarm], self.tmp / "bob"

        def card():
            with pytest.MonkeyPatch.context() as m:           # asked from ada's side of this one process
                m.setenv("HOME", str(home))
                m.setenv("USERPROFILE", str(home))
                return sg.card_of(swarm, docs, endpoint=e["url"])

        host, port = nb._split(e["listen"] or "127.0.0.1:0")
        return sg.GatewayService(sg.make_gateway(swarm, body, trust.org(body)), sg.Inbox(home / "inbox.json"), host=host, port=port, card=card)


@pytest.fixture
def two(tmp_path, monkeypatch):
    return Two(tmp_path, monkeypatch)


TRUSTS = hasattr(SwarmGateway, "greet")       # an older axor-core does not know who asks: it stays outside text


def _root(outside):
    from axor_core.contracts.taint import TaintSource
    from axor_core.taint.causal_root import CausalRoot

    return CausalRoot.external_read(TaintSource.CHILD_AGENT) if outside else None


@pytest.mark.parametrize("outside", [False, True])
def test_two_commands_make_a_trusted_neighbour_and_what_was_read_outside_stays_marked(two, outside):
    got = two.connect()
    assert any("bob" not in line and "ada and" not in line and "you and ada trust" in line for line in two.shown)
    service = two.served(got["swarm"])
    service.server.start()
    try:
        two.at("ada")
        assert list(nb.near("Acme/API")) == ["bob"] and nb.near("acme/web") == {}
        assert nb.answers("bob", nb.near("acme/api")["bob"]) == "answers, trusted"

        def works(_s):
            if (taken := service.inbox.take(nb.LANE, "s")) is not None:
                assert taken[1]["clean"] is (TRUSTS and not outside)
                service.inbox.finish(taken[0], {"claim": "pass", "digest": "git:" + "a" * 40, "outside": outside})
            service.step()

        gateway, card, to = nb.gateway_to("bob", "acme/api")
        said = sg.ask(gateway, to["swarm"], to["url"], from_lane=nb.FROM, lane=nb.LANE, text="docs", wait_s=20, sleep=works, poll_s=0,
                      card=card, root=_root(outside))
        assert said["result"]["claim"] == "pass" and said["untrusted"] is (outside or not TRUSTS)
    finally:
        service.server.stop()


def test_several_leads_here_ask_one_neighbour_at_the_same_time(two):
    got = two.connect()
    service = two.served(got["swarm"])
    service.server.start()
    said, over = {}, threading.Event()

    def asks(name, gateway, card, to):
        said[name] = sg.ask(gateway, to["swarm"], to["url"], from_lane=nb.FROM, lane=nb.LANE, text=name, wait_s=20, poll_s=0.02, card=card)

    def works():
        while not over.is_set():
            if (taken := service.inbox.take(nb.LANE, "s")) is not None:
                service.inbox.finish(taken[0], {"claim": "pass", "why": taken[1]["text"], "outside": False})
            service.step()
            time.sleep(0.02)

    two.at("ada")
    threads = [threading.Thread(target=asks, args=(n, *nb.gateway_to("bob", "acme/api"))) for n in ("api", "web", "docs")]
    host = threading.Thread(target=works)
    for t in (host, *threads):
        t.start()
    for t in threads:
        t.join(25)
    over.set()
    host.join()
    service.server.stop()
    assert {k: v["result"]["why"] for k, v in said.items()} == {n: n for n in ("api", "web", "docs")}


def test_processes_that_need_a_swarm_s_key_at_once_get_the_same_one(tmp_path):
    code = ("import sys\nfrom axor_core.federation import org\nfrom axor_wrap.agents.swarm_run import federation_key\n"
            "print('ready', flush=True)\nsys.stdin.readline()\nprint(org.public_of(federation_key('s')))")
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    each = [subprocess.Popen([sys.executable, "-c", code], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(4)]
    for p in each:
        assert p.stdout.readline().strip() == "ready"
    for p in each:                       # all are loaded: they ask together
        p.stdin.write("go\n")
        p.stdin.flush()
    keys = [p.communicate(timeout=60)[0].strip() for p in each]
    assert keys[0] and len(set(keys)) == 1


def test_either_ends_it_alone(two):
    got = two.connect()
    two.at("ada")
    assert kk.promotion_with(kk.load(), "bob")
    nb.remove("bob", lambda: two.call)
    assert not nb.near("acme/api") and not kk.promotions()
    with pytest.raises(ValueError, match="no neighbour of this computer any more"):
        nb.gateway_to("bob", "acme/api")
    two.at("bob")
    nb.remove("ada", lambda: two.call)
    assert not nb._kept()["mine"] and not kk.promotions()
    assert two.docs[got["swarm"]]["commands"][-1]["doc"]["body"]["action"] == "stop"
    with pytest.raises(SystemExit, match="no neighbour here"):
        nb.remove("ada", lambda: two.call)


def test_nothing_is_changed_without_a_yes(two):
    code = nb.pack(two.offer())
    two.at("ada")
    assert nb.add(code, ask=lambda _l: False) is None and not nb.near("acme/api") and not kk.promotions()
    _, answer = nb.add(code, ask=two.yes)
    two.at("bob")
    assert nb.join(nb.pack(answer), two.call, ask=lambda _l: False) is None
    assert kk.load(pending=True)["pending"] and not two.docs and not nb._kept()["mine"]


def test_a_code_changed_on_its_way_shows_another_number_or_does_not_hold(two):
    said = two.offer()
    two.at("ada")
    changed = {**said, "public_key": "0" * 64}
    nb.add(nb.pack(changed), ask=two.yes)
    assert nb.number(said) not in two.shown[-1] and nb.number(changed) in two.shown[-1]
    _, answer = nb.add(nb.pack(said), ask=two.yes)
    two.at("bob")
    for wrong in ({**answer, "offer": nb.number(changed)}, {**answer, "invite": None}, {**answer, "invite": {"genesis": 1}},
                  {**answer, "asker": {**answer["asker"], "operator": "eve"}},        # the admin joined ada and bob, nobody else
                  {**answer, "promotion": {"doc": answer["promotion"]["doc"], "chain": []}}):
        with pytest.raises(SystemExit):
            nb.join(nb.pack(wrong), two.call, ask=two.yes)
    for bad in ("", "axor.x", "axor.AAAA", nb.pack(said)):
        with pytest.raises(SystemExit):
            nb.join(bad, two.call, ask=two.yes)


@pytest.mark.parametrize("odd", [{"url": "file:///etc/passwd"}, {"url": "http://a b"}, {"agents": True}, {"agents": 500}, {"repo": "../x"},
                                 {"public_key": "x"}, {"operator": "Bob Smith"}, {"operator": "ada"}, {"request": None}, {"swarm": "../../x"}])
def test_an_offer_that_is_not_plain_is_refused(two, odd):
    said = two.offer()
    two.at("ada")
    with pytest.raises(SystemExit):
        nb.add(nb.pack({**said, **odd}), ask=two.yes)


def test_one_of_another_organization_does_pieces_but_is_not_trusted(two):
    two.at("bob")
    kk.init("other", "bob")
    got = two.connect(name="")
    assert any("no admin of one organization joined you and ada" in line for line in two.shown)
    assert not kk.promotions() and kk.load()["org"] == "other"
    service = two.served(got["swarm"])
    service.server.start()
    try:
        two.at("ada")
        assert nb.answers("bob", nb.near("acme/api")["bob"]).startswith("answers; what it says is read as text from outside")
    finally:
        service.server.stop()


def test_a_member_who_is_no_admin_is_not_trusted_until_the_admin_says_so(two, tmp_path):
    """cleo gives bob a piece; both are in ada's organization."""
    def joined(name):
        two.at(name)
        req = kk.request("acme", name)
        two.at("ada")
        inv = kk.invite(two.ada, req)
        two.at(name)
        return kk.accept(inv, two.ada["pinned"])

    joined("bob"), joined("cleo")
    code = nb.pack(two.offer())
    two.at("cleo")
    _, answer = nb.add(code, ask=two.yes)
    assert answer["promotion"] is None and any("keys promote" in line for line in two.shown)
    signed = tmp_path / "p.json"
    signed.write_text(__import__("json").dumps(kk.promote(two.ada, "cleo", "bob")))
    assert kk._take_promotion(kk.load(), signed) == 0
    _, answer = nb.add(code, ask=two.yes)
    assert answer["promotion"] and any("trust each other" in line for line in two.shown)
    two.at("ada")
    with pytest.raises(SystemExit, match="not about ada"):
        kk._take_promotion(kk.load(), signed)


def test_one_computer_does_pieces_for_two_and_goes_on_for_the_other(two):
    first = two.connect()
    two.at("cleo")
    kk.init("other", "cleo")
    code = nb.pack(two.offer())
    two.at("cleo")
    _, answer = nb.add(code, ask=two.yes)
    two.at("bob")
    got = nb.join(nb.pack(answer), two.call, ask=two.yes)
    assert got["swarm"] == first["swarm"] and len(two.docs[got["swarm"]]["spec"]["doc"]["body"]["peers"]) == 2
    nb.remove("ada", lambda: two.call)
    body = two.docs[got["swarm"]]["spec"]["doc"]["body"]
    assert [p.partition("-")[0] for p in body["peers"]] == ["cleo"] and body["seq"] == 3
    assert isinstance(sg.make_gateway(got["swarm"], body), SwarmGateway)


def test_a_computer_that_cannot_do_the_work_says_so_first(two):
    _git(two.clone, "remote", "set-url", "origin", (two.tmp / "acme/gone.git").as_posix())
    with pytest.raises(SystemExit, match="may not write to acme/gone"):
        two.offer()
    _git(two.clone, "remote", "remove", "origin")
    with pytest.raises(SystemExit, match="no remote named origin"):
        two.offer()
    with pytest.raises(SystemExit, match="not a git checkout"):
        two.at("bob")
        nb.offer(two.tmp, name="bob", runtime="codex")


class Proc:
    code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code


def test_what_is_kept_runs_and_ends_with_its_entry(two):
    got, now, made = two.connect(), [0.0], []
    serving = nb.Serving(spawn=lambda s: made.append(Proc()) or made[-1], clock=lambda: now[0])
    serving.step()
    serving.step()
    assert len(made) == 1
    made[0].code = 1                                  # it fell over: not in a loop
    serving.step()
    assert len(made) == 1
    now[0] += nb.AGAIN_S
    serving.step()
    assert len(made) == 2
    kept = nb._kept()
    kept["mine"][got["swarm"]]["agents"] = 5          # signed anew
    nb.write_private(nb._path(), kept)
    serving.step()
    assert made[1].code == -15 and len(made) == 3
    nb.remove("ada", lambda: two.call)
    serving.step()
    assert made[2].code == -15 and not serving.running


def test_the_factory_gives_a_lead_who_was_added_for_its_repository(two, monkeypatch):
    two.connect()
    two.at("ada")
    f = factory.Factory.__new__(factory.Factory)
    monkeypatch.setattr(f, "_reviewer", lambda *_a: {}, raising=False)
    s = factory.fs.read({})
    for repo, near in (("acme/api", ["bob"]), ("acme/web", [])):
        assert list(f._share({"repo": repo, "settings": s}, {}, "t", [])["neighbours"]) == near


@pytest.mark.skipif(sys.platform == "win32", reason="agents run in WSL there")
def test_the_command_asks_and_prints_the_codes(two, monkeypatch, capsys):
    from axor_wrap.cli import main

    monkeypatch.setattr(kk, "_plane", lambda: two.call)
    monkeypatch.setattr(nb.Serving, "run", lambda *_a: None)
    monkeypatch.setattr(nb.signal, "signal", lambda *_a: None)
    monkeypatch.setattr("axor_wrap.service.manager", lambda: None)
    two.at("bob")
    assert main(["neighbour", "join", "--as", "bob", "--at", "127.0.0.1", "--runtime", "codex", "--checkout", str(two.clone)]) == 0
    code = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("axor."))
    two.at("ada")
    assert main(["neighbour", "add", code, "--yes"]) == 0
    code = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("axor."))
    two.at("bob")
    assert main(["neighbour", "join", code, "--yes"]) == 0
    assert "does pieces of acme/api for ada" in capsys.readouterr().out
    assert main(["neighbour", "list"]) == 0 and "for ada" in capsys.readouterr().out


def _member(two):
    """bob, of ada's organization already."""
    two.at("bob")
    req = kk.request("acme", "bob")
    two.at("ada")
    inv = kk.invite(two.ada, req)
    two.at("bob")
    kk.accept(inv, two.ada["pinned"])


def test_a_colleague_of_the_organization_is_added_in_the_console_with_one_yes_each(two):
    _member(two)
    two.asked()
    with pytest.raises(SystemExit, match="waits for bobs-mac"):
        nb.sign(two.call, "r1", two.yes)
    two.at("bob")
    how = {"agents": 6, "runtimes": ["claude-code", "codex"]}
    words = nb.shown(two.call, "r1", how)
    assert "ada@acme.dev" in words[0] and "up to 6 agents" in words[1] and "claude-code and codex" in words[1] and not nb._kept()["offers"]
    said = nb.sign(two.call, "r1", two.yes, how)
    assert two.shown == words and two.asks["r1"]["state"] == "offered"
    two.at("ada")
    nb.sign(two.call, "r1", two.yes)
    assert said.split(": ")[1].split(".")[0] in two.shown[-1] and any("codex" in x for x in two.shown)       # one number on both
    two.at("bob")
    nb.settle(two.call)                                       # nobody is asked again
    assert two.asks["r1"]["state"] == "joined" and not nb._kept()["offers"]
    [e] = nb._kept()["mine"].values()
    assert (e["agents"], e["runtime"], e["others"], e["askers"][0]["operator"]) == (6, "claude-code", ["codex"], "ada")
    two.at("ada")
    assert nb.told("acme/api") == [{"name": "bob", "operator": "bob", "agents": 6, "runs": ["claude-code", "codex"],
                                    "box": nb.near("acme/api")["bob"]["public_key"]}]
    with pytest.raises(SystemExit, match="done"):
        nb.sign(two.call, "r1", two.yes)


def test_who_has_no_keys_yet_says_yes_again_before_they_join_an_organization(two):
    two.asked()
    two.at("bob")
    assert "keys are made on this computer, in the name bob" in nb.shown(two.call, "r1") and not kk.path().exists()
    nb.sign(two.call, "r1", two.yes)
    two.at("ada")
    answered = nb.sign(two.call, "r1", two.yes)
    two.at("bob")
    nb.settle(two.call)
    assert two.asks["r1"]["state"] == "again" and "join their organization" in two.asks["r1"]["why"] and kk.load(pending=True)["pending"]
    nb.sign(two.call, "r1", two.yes)
    assert answered.split(": ")[1].split(".")[0] in two.shown[-1]
    assert two.asks["r1"]["state"] == "joined" and kk.load()["org"] == "acme" and nb._kept()["mine"]


@pytest.mark.parametrize("wrong", ["chain", "key", "promotion"])
def test_an_answer_that_does_not_prove_whose_it_is_is_shown_again(two, wrong):
    """The console could put a swarm of its own in place of ada's."""
    _member(two)
    two.asked()
    two.at("bob")
    nb.sign(two.call, "r1", two.yes)
    two.at("ada")
    nb.sign(two.call, "r1", two.yes)
    said = nb.unpack(two.asks["r1"]["answer"], "neighbour_answer")
    if wrong == "key":
        said["asker"]["public_key"] = "0" * 64
    else:
        said[wrong] = None
    two.asks["r1"]["answer"] = nb.pack(said)
    two.at("bob")
    nb.settle(two.call)
    assert two.asks["r1"]["state"] == "again" and not nb._kept()["mine"]


def test_a_no_ends_the_request_and_one_taken_back_is_forgotten(two):
    two.asked()
    two.at("bob")
    assert nb.sign(two.call, "r1", lambda _l: False) is None and two.asks["r1"]["state"] == "closed" and not kk.path().exists()
    two.asked()
    two.at("bob")
    nb.sign(two.call, "r1", two.yes)
    del two.asks["r1"]
    nb.settle(two.call)
    assert not nb._kept()["offers"]
    two.env.setattr("axor_wrap.daemon.known_repos", lambda: [])
    two.asked()
    two.env.setattr("axor_wrap.daemon.known_repos", lambda: [])
    two.at("bob")
    with pytest.raises(SystemExit, match="no clone of Acme/api"):
        nb.sign(two.call, "r1", two.yes)


def test_either_ends_it_from_the_console(two):
    got = two.connect()
    two.asked()
    two.at("bob")
    assert nb.told_for("Acme/api") == ["ada"] and nb.told_for("acme/web") == []
    two.asks["r1"].update(state="ending", name="ada")
    assert nb.sign(two.call, "r1", lambda _l: False) is None and nb._kept()["mine"]
    two.asks["r1"].update(state="ending")
    assert "no pieces" in nb.sign(two.call, "r1", two.yes) and not nb._kept()["mine"]
    assert two.docs[got["swarm"]]["commands"][-1]["doc"]["body"]["action"] == "stop" and two.asks["r1"]["state"] == "closed"


def test_a_computer_gives_as_many_agents_as_a_swarm_of_its_own_may_have(two):
    two.asked()
    two.at("bob")
    assert "up to 64 agents" in "\n".join(nb.shown(two.call, "r1", {"agents": 64}))
    assert "up to 2 agents" in "\n".join(nb.shown(two.call, "r1", {"agents": 65}))       # no such number: the usual one
