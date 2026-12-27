"""Code between two computers through the remote both have (agents/exchange)."""
from __future__ import annotations

import json
import subprocess
import threading
import time

import pytest
from axor_core.federation import org as fo

from axor_wrap import neighbours
from axor_wrap.agents import exchange, lead_run, swarm_run
from axor_wrap.agents import swarm_gateway as sg
from tests import test_swarm_run as tsr
from tests.test_swarm_run import _spawn

world = tsr.world      # the fixture


def _git(repo, *args, code=0):
    got = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True)
    assert code is None or got.returncode == code, got.stderr
    return got.stdout.strip()


def _write(repo, file, text):
    (repo / file).parent.mkdir(parents=True, exist_ok=True)
    (repo / file).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", file)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def two(tmp_path):
    """Two computers' clones of one remote; "near" has a commit nobody else has."""
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    for name in ("near", "far"):
        _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), name)
        if name == "near":
            _write(tmp_path / name, "src/a.py", "a\n")
            _git(tmp_path / name, "push", "-q", "origin", "HEAD:main")
    _write(tmp_path / "near", "src/api.py", "def cache(key): ...\n")
    return tmp_path / "near", tmp_path / "far", tmp_path / "origin.git"


def _refs(origin):
    return _git(origin, "for-each-ref", "--format=%(refname)").split()


def _until(what):
    for _ in range(200):
        if what():
            return True
        time.sleep(0.05)
    return False


def _agent(task):
    return swarm_run._Agent(attempt=1, until=time.time() + 600, proc=None, task=task)


def _docs(swarm, peer, **lanes):
    return {"swarm": swarm, "seq": 1, "template": {"id": "worker", "version": "7"}, "pools": ["laptops"],
            "lanes": {neighbours.LANE: {"replicas": 1}, neighbours.FROM: {"replicas": 1}},
            "peers": {peer: {"level": "L1", "public_key": fo.public_of(swarm_run.federation_key(peer)), **lanes}}}


@pytest.mark.parametrize("end", ["pass", "remote gone", "nothing"])
def test_a_piece_goes_to_another_computer_and_back_through_the_remote(two, tmp_path, monkeypatch, end):
    """The lead's process, the far gateway and the far host, over real git and HTTP."""
    near, far, origin = two
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sg, "PUT_AGAIN_S", 0.0)
    theirs = _docs("theirs", "ours", receive_lanes=[neighbours.LANE])
    service = sg.GatewayService(sg.make_gateway("theirs", theirs), sg.inbox_for("theirs"), host="127.0.0.1", port=0,
                                card=swarm_run.swarm_card("theirs", {"spec": {"doc": {"body": theirs}, "seq": 1}}))
    service.server.start()

    monkeypatch.setattr(neighbours, "gateway_to", lambda *_a: (
        sg.make_gateway("ours", _docs("ours", "theirs", send_lanes=[neighbours.FROM])), None, {"swarm": "theirs", "url": service.server.url}))
    monkeypatch.setattr(lead_run.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(swarm_run, "with_keeper", lambda: None)
    monkeypatch.setattr(sg, "POLL_S", 0.02)
    monkeypatch.setattr(sg.ask, "__kwdefaults__", {**sg.ask.__kwdefaults__, "poll_s": 0.02})
    begun = _git(near, "rev-parse", "HEAD")
    start, job = exchange.start("p1", begun), tmp_path / "job.json"
    job.write_text(json.dumps({
        "name": "berlin", "repo_name": "acme/api", "read_outside": False, "wait_s": 30, "repo": str(near),
        "start": start, "into": "refs/axor/p1/lead/docs", "text": json.dumps({
            "program": "p1", "workstream": "docs", "paths": ["docs/**"], "check": "true", "into": "lead/p1/root", "start": start, "feature": "f"})}))
    asks = threading.Thread(target=lead_run.neighbour, args=(job,))
    asks.start()
    try:
        inbox, got = sg.inbox_for("theirs"), []
        assert _until(lambda: got.append(inbox.take(neighbours.LANE, "s")) or got[-1])
        key, item = got[-1]
        host = swarm_run.SwarmHost(None, "theirs", "h", "laptops", 1, lambda *_a: {}, None)
        host.inbox, host.workdir = inbox, far
        a = _agent(json.loads(item["text"]))
        a.tree = host._tree(a, "build/default/0", key, a.task)
        assert (a.tree / "src/api.py").read_text().startswith("def cache")      # what only the lead's branch has
        if end != "nothing":
            _git(a.tree, "commit", "-q", "--allow-empty", "-m", "a word of the agent's own")
            (a.tree / "docs").mkdir()
            (a.tree / "docs/x.md").write_text("from afar\n")
        result = host._finished(a, 0)
        if end == "remote gone":
            origin.rename(tmp_path / "away")
        inbox.finish(key, result)
        for _ in range(sg.PUTS):
            service.step()
        asks.join(20)
        assert not asks.is_alive()
    finally:
        service.server.stop()
    said = json.loads(job.read_text())
    assert str(far) not in job.read_text() and exchange.PUT not in job.read_text()       # nothing of that computer's own
    if end == "remote gone":
        assert said["claim"] == "fail" and "could not be handed over" in said["why"]
        return
    assert said["claim"] == "pass"
    if end == "nothing":
        assert said["digest"] == f"git:{begun}"
    else:
        made = _git(near, "rev-parse", "refs/axor/p1/lead/docs")
        assert said["digest"] == f"git:{made}" and _git(near, "show", f"{made}:docs/x.md") == "from afar"
        assert _git(near, "rev-list", "--parents", "-1", made).split()[1:] == [begun]    # one commit, on what was given
        assert "word of the agent" not in _git(near, "log", "--format=%B", f"{begun}..{made}")
    assert _until(lambda: _refs(origin) == ["refs/heads/main"])                          # and nothing stays there


@pytest.mark.parametrize("read, back", [(True, False), (False, True), (False, False), ("", None)])
def test_a_colleague_hears_whether_the_task_holds_outside_words_and_so_do_we(two, tmp_path, monkeypatch, read, back):
    """The gateways go by it alone: a task sent as this owner's own word is worked on as such there."""
    near, _far, _origin = two
    sent = []

    def ask(*_a, root=None, **_k):
        sent.append(root is not None and root.is_tainted)
        return {"result": {"claim": "fail", "why": "no"}, **({} if back is None else {"untrusted": back})}

    monkeypatch.setattr(neighbours, "gateway_to", lambda *_a: (None, None, {"swarm": "theirs", "url": "http://x"}))
    monkeypatch.setattr(lead_run.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(swarm_run, "with_keeper", lambda: None)
    monkeypatch.setattr(sg, "ask", ask)
    job, begun = tmp_path / "job.json", _git(near, "rev-parse", "HEAD")
    job.write_text(json.dumps({"name": "berlin", "repo_name": "acme/api", "read_outside": read, "wait_s": 5, "repo": str(near),
                               "start": exchange.start("p1", begun), "into": "refs/axor/p1/lead/docs", "text": "{}"}))
    lead_run.neighbour(job)
    assert sent == [read is not False]                                  # what is not said plainly counts as outside
    assert json.loads(job.read_text())["outside"] is (back is not False)


def test_a_task_begins_only_from_what_the_remote_has_under_that_name(two, world, tmp_path):
    """Else it could name a commit that is on this computer alone, and have it sent out."""
    near, far, origin = two
    _owner, signer, host, plane, started, _clock = world
    host.inbox, host.workdir = sg.Inbox(tmp_path / "inbox.json"), far
    private = _write(far, "src/secret.py", "k\n")
    start = exchange.start("p1", private)
    _git(near, "push", "-q", "origin", f"HEAD:{start['from']}")
    task = {"program": "p1", "workstream": "docs", "paths": ["docs/**"], "feature": "f"}
    said = {"other": {**task, "start": start}, "absent": {**task, "start": exchange.start("p1", private)},
            "branch": {**task, "start": {**start, "from": "refs/heads/main"}},
            "elsewhere": {**task, "start": {**start, "made": "refs/heads/main"}}, "odd": {**task, "start": "x"}}
    for key, body in said.items():
        host.inbox.add(key, "theirs", "answers", json.dumps(body))
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    for _ in said:
        host.step()
    done = {k: v["result"] for k, v in host.inbox.done()}
    assert not any("AXOR_TASK" in p.env for p in started) and set(done) == set(said) and all(r["claim"] == "fail" for r in done.values())
    assert "another commit" in done["other"]["why"] and "did not give" in done["absent"]["why"]
    assert all("plainly" in done[k]["why"] for k in ("branch", "elsewhere", "odd"))


def test_only_the_files_of_the_piece_are_handed_over(two):
    near, _far, _origin = two
    begun = _git(near, "rev-parse", "HEAD")
    from axor_wrap.agents import safe_git

    safe_git.pin(near)
    _write(near, "src/b.py", "b\n")
    with pytest.raises(exchange.Failed, match="src/b.py"):
        exchange.one_commit(near, begun, ["docs/**"], "m")
    assert exchange.one_commit(near, begun, ["src/**"], "m") not in ("", begun)
    assert exchange.one_commit(near, "HEAD", ["src/**"], "m") == "HEAD"


def test_nothing_goes_out_for_a_sender_that_is_gone(two, tmp_path, monkeypatch):
    near, _far, origin = two
    ref = exchange.start("p1", "a" * 40)["made"]

    class Gone:
        until = time.time() - 1

        def lease_until(self, _task):
            return self.until

    service = sg.GatewayService.__new__(sg.GatewayService)
    service.gateway, service._puts = Gone(), {}
    result = {"claim": "pass", exchange.PUT: {"repo": str(near), "head": _git(near, "rev-parse", "HEAD"), "ref": ref}}
    assert service._sent("k", None, result) is None and ref not in _refs(origin)
    Gone.until = time.time() + 60                     # it is heard again
    assert service._sent("k", None, result) is result and ref in _refs(origin)


def test_a_name_on_the_remote_is_written_once(two):
    near, _far, origin = two
    ref, head = exchange.start("p1", "a" * 40)["made"], _git(near, "rev-parse", "HEAD")
    exchange.put(near, head, ref)
    exchange.put(near, head, ref)                     # sent again: it is there
    with pytest.raises(exchange.Failed):
        exchange.put(near, _write(near, "src/c.py", "c\n"), ref)
    assert _git(origin, "rev-parse", ref) == head
