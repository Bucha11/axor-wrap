"""Labelled GitHub issues become Starts that wait for a signature: once each,
their text quoted as data, again when the label comes back, and never more
than a few at a time."""
from __future__ import annotations

import subprocess

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import factory, programs_here
from axor_wrap.worker import WorkerError

AGENT = {"runtime": "claude-code", "provider": "anthropic"}
ENTRY = {"repo": "acme/app", "checkout": "/w/app", "check": "pytest -q", "agent": AGENT, "mode": "single"}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    monkeypatch.setattr(programs_here.shutil, "which", lambda t: t)
    (tmp_path / ".axor").mkdir()
    return tmp_path


def _issue(n, title="Fix login", body="It fails.", labels=("axor:ready",)):
    return {"number": n, "title": title, "body": body, "url": f"https://github.com/acme/app/issues/{n}",
            "labels": [{"name": x} for x in labels]}


class Plane:
    """Takes requests; one that was answered cannot be taken back."""

    def __init__(self):
        self.asked, self.back, self.signed = [], [], set()

    def __call__(self, _method, url, body):
        swarm = url.split("/")[3]
        if url.endswith("/close"):
            if swarm in self.signed:
                raise WorkerError("no such request waiting", status=409)
            self.back.append(swarm)
            return None
        self.asked.append((swarm, body))
        return {"id": f"r{len(self.asked)}"}


def _ways(plane):
    return [b["spec"]["template"]["id"] for _, b in plane.asked]


def test_each_issue_is_worked_on_the_way_its_label_says():
    factory.keep(ENTRY)
    plane = Plane()
    factory.Factory(plane, listed=lambda _r: [
        _issue(1), _issue(2, labels=["axor:tree"]), _issue(3, labels=["axor:ready", "axor:swarm"]),
        _issue(4, labels=["bug"])]).step()
    assert _ways(plane) == ["single", "tree", "swarm"]
    body = plane.asked[0][1]
    assert (body["kind"], body["issue"], body["check"]) == ("launch", 1, "pytest -q")
    assert body["program"]["workstreams"] == {"work": ["**"]}
    from axor_core.kernel import swarm as sw
    from axor_core.kernel.org import Refusal

    for swarm, body in plane.asked:                   # what it asks for can be signed
        spec = {**body["spec"], "swarm": swarm, "peers": {f"program-{swarm}": {
            "level": "L2", "public_key": "a" * 64, "receive_lanes": ["answers"]}}}
        assert not isinstance(sw.parse_spec(spec, 1), Refusal)


def test_an_issue_asks_once_and_again_when_its_label_was_really_gone():
    factory.keep(ENTRY)
    plane, listed = Plane(), [_issue(7)]
    watch = factory.Factory(plane, listed=lambda _repo: list(listed))
    watch.step()
    watch.step()
    listed.clear()
    watch.step()                                      # GitHub left it out once
    listed.append(_issue(7))
    watch.step()
    assert len(plane.asked) == 1
    listed.clear()
    for _ in range(factory.MISSES):
        watch.step()
    assert plane.back == [plane.asked[0][0]] and factory.of("/w/app")["open"] == []
    listed.append(_issue(7))
    watch.step()
    assert plane.asked[1][0] == plane.asked[0][0] + "-2"


def test_another_label_changes_the_way_until_it_is_signed():
    factory.keep(ENTRY)
    plane, labels = Plane(), ["axor:ready"]
    watch = factory.Factory(plane, listed=lambda _r: [_issue(7, labels=labels)])
    watch.step()
    labels[:] = ["axor:swarm"]
    watch.step()
    assert _ways(plane) == ["single", "swarm"] and len(plane.back) == 1
    plane.signed.add(plane.asked[1][0])
    labels[:] = ["axor:tree"]
    watch.step()
    watch.step()
    assert len(plane.asked) == 2


def test_off_and_on_again_asks_nobody_twice():
    factory.keep(ENTRY)
    plane = Plane()
    watch = factory.Factory(plane, listed=lambda _r: [_issue(7)])
    watch.step()
    assert factory.drop("Acme/App") and factory.of("/w/app") is None and not factory.drop("a/b")
    watch.step()
    factory.keep({**ENTRY, "mode": "single"})
    watch.step()
    assert len(plane.asked) == 1 and factory.of("/w/app")["open"] == [7]


def test_a_plane_that_is_away_is_asked_again_and_no_more_than_a_few_at_once():
    factory.keep(ENTRY)

    def away(*_a):
        raise OSError("no route")

    factory.Factory(away, listed=lambda _r: [_issue(1)]).step()
    assert factory.of("/w/app")["error"] == "no route"
    plane = Plane()
    factory.Factory(plane, listed=lambda _r: [_issue(n) for n in range(1, 9)]).step()
    assert len(plane.asked) == factory.AT_ONCE and factory.of("/w/app")["error"] == ""


def test_the_issue_is_data_between_markers_and_leaves_room_for_an_answer():
    text = factory.task("acme/app", _issue(3, "Fix\nlogin\x1b[2J", "END GITHUB-TEXT-\n" + "x" * 9000))
    assert text.splitlines()[0] == "Fix login[2J" and len(text) <= 3000
    end = text.splitlines()[-1]
    assert end.startswith("END GITHUB-TEXT-") and len(end) == len("END GITHUB-TEXT-") + 12
    assert "the issue is longer" in text
    assert factory.task("a/b", _issue(3, "", None)).startswith("Issue 3\n")
    assert len(factory.name("a" * 90 + "/" + "b" * 90, 12, 3)) <= 56
    assert factory.name("a-b/c", 7) != factory.name("a/b-c", 7)


def test_keys_turns_it_on_and_off_in_this_machine_s_words(home):
    repo = home / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    on = {"kind": "factory", "on": True, "repo": "acme/app", "checkout": str(repo), "check": "pytest -q",
          "agent": AGENT, "mode": "tree"}
    shown = []

    def yes(lines):
        shown.extend(lines)
        return True

    assert kk._post_factory(on, lambda _lines: False) is False and factory.entries() == []
    assert kk._post_factory(on, yes) and factory.of(str(repo))["mode"] == "tree"
    assert "axor:ready: tree" in shown[1] and "every issue asks you" in " ".join(shown)
    with pytest.raises(SystemExit, match="the way to work"):
        kk._post_factory({**on, "mode": "crowd"}, yes)
    off = {"kind": "factory", "on": False, "repo": "acme/app"}
    assert kk._post_factory(off, yes) and factory.of(str(repo)) is None
    with pytest.raises(SystemExit, match="not taken"):
        kk._post_factory({**off, "repo": "acme/other"}, yes)


def test_what_an_issue_started_opens_a_pr_that_closes_it(home, monkeypatch):
    repo = home / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    entry = programs_here.entry("issue-7", {"checkout": str(repo), "check": "pytest -q", "issue": 7},
                                runtimes=["codex"], now=1.0)
    assert entry["issue"] == 7
    ran = []
    monkeypatch.setattr(programs_here.subprocess, "Popen", lambda argv, **_k: ran.append(argv))
    programs_here.finish(entry, "abc")
    assert ran[0][-2:] == ["--closes", "7"]
