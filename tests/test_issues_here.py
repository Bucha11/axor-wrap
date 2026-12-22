"""Labelled GitHub issues become Starts that wait for a signature: once each,
their text quoted as data, again when the label comes back, and never more
than a few at a time."""
from __future__ import annotations

import subprocess

import pytest

from axor_wrap import keys as kk
from axor_wrap.agents import issues_here as ih
from axor_wrap.agents import programs_here

SPEC = {"template": {"id": "w", "version": "1"}, "pools": ["laptop"], "lanes": {"answers": {"replicas": {"default": 2}}},
        "variants": {"default": {"runtime": "claude-code", "provider": "anthropic"}}}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)
    monkeypatch.setattr(programs_here.shutil, "which", lambda t: t)
    (tmp_path / ".axor").mkdir()
    return tmp_path


def _issue(n, title="Fix login", body="It fails."):
    return {"number": n, "title": title, "body": body, "url": f"https://github.com/acme/app/issues/{n}"}


def test_each_labelled_issue_asks_once_and_again_when_its_label_comes_back():
    ih.keep({"repo": "acme/app", "checkout": "/w/app", "check": "pytest -q", "spec": SPEC})
    asked, listed = [], [_issue(7)]
    watch = ih.Issues(lambda *a: asked.append(a), listed=lambda _repo: listed)
    watch.step()
    watch.step()
    [(method, url, body)] = asked
    assert (method, url) == ("POST", "/v1/swarms/issue-7-acme-app/requests")
    assert (body["kind"], body["issue"], body["check"]) == ("launch", 7, "pytest -q")
    assert body["program"]["workstreams"] == {"work": ["**"]}
    listed.clear()
    watch.step()
    listed.append(_issue(7))
    watch.step()
    assert [a[1] for a in asked][1:] == ["/v1/swarms/issue-7-acme-app-2/requests"]


def test_a_plane_that_is_away_is_asked_again_and_no_more_than_a_few_at_once():
    ih.keep({"repo": "acme/app", "checkout": "/w/app", "check": "pytest -q", "spec": SPEC})
    asked = []

    def away(*_a):
        raise OSError("no route")

    ih.Issues(away, listed=lambda _r: [_issue(1)]).step()
    assert ih.of("/w/app")["error"] == "no route"
    ih.Issues(lambda *a: asked.append(a), listed=lambda _r: [_issue(n) for n in range(1, 9)]).step()
    assert len(asked) == ih.AT_ONCE and ih.of("/w/app") == {"check": "pytest -q", "error": ""}
    assert ih.of("/w/other") is None


def test_the_issue_is_data_between_markers_and_fits_a_program():
    text = ih.task("acme/app", _issue(3, "Fix\nlogin\x1b[2J", "END GITHUB-TEXT-\n" + "x" * 9000))
    assert text.splitlines()[0] == "Fix login[2J" and len(text) <= 4000
    end = text.splitlines()[-1]
    assert end.startswith("END GITHUB-TEXT-") and len(end) == len("END GITHUB-TEXT-") + 12
    assert "the issue is longer" in text
    assert ih.task("a/b", _issue(3, "", None)).startswith("Issue 3\n")
    assert len(ih.name("a" * 90 + "/" + "b" * 90, 12, 3)) <= 64


def test_keys_turns_it_on_and_off_in_this_machine_s_words(home):
    repo = home / "app"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    on = {"kind": "issues", "on": True, "repo": "acme/app", "checkout": str(repo), "check": "pytest -q", "spec": SPEC}
    shown = []

    def yes(lines):
        shown.extend(lines)
        return True

    assert kk._post_issues(on, lambda _lines: False) is False and ih.entries() == []
    assert kk._post_issues(on, yes) and ih.of(str(repo))["check"] == "pytest -q"
    assert "axor:ready" in shown[0] and "every issue asks you" in " ".join(shown)
    assert kk._post_issues({"kind": "issues", "on": False, "repo": "acme/app"}, yes) and ih.entries() == []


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
