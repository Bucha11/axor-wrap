"""A session's changes on the phone: the diff, a commit, a pull request — with
real git in temporary folders, through the same sealed channel as the rest."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.agents.events import parse_event  # noqa: E402
from axor_wrap.remote import changes, registry  # noqa: E402
from axor_wrap.remote.devices import Device, Devices  # noqa: E402
from axor_wrap.remote.host import Host  # noqa: E402
from tests.test_remote_e2e import MACHINE, Phone, Plane, Runner, Wez  # noqa: E402

SID = "claude-code:s1"


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv("AXOR_PROFILES", str(tmp_path / "profiles.json"))
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "Tester")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.com")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout


def repo(tmp_path: Path, name: str = "repo") -> Path:
    r = tmp_path / name
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.txt").write_bytes(("one\ntwo\nthree\n").encode("utf-8"))
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "first")
    return r


# ── what the diff is ─────────────────────────────────────────────────────────
def test_a_branch_shows_what_it_changed_since_the_default_branch(tmp_path: Path) -> None:
    r = repo(tmp_path)
    git(r, "checkout", "-q", "-b", "feat")
    (r / "a.txt").write_bytes(("one\nTWO\nthree\nfour\n").encode("utf-8"))
    git(r, "commit", "-qam", "on the branch")
    (r / "b.txt").write_bytes(("привет\n").encode("utf-8"))        # uncommitted, untracked
    (r / "a.txt").write_bytes(("one\nTWO\nthree\nfour\nfive\n").encode("utf-8"))
    got = changes.collect(str(r / ""))
    assert got["repo"] and got["branch"] == "feat" and got["base"] == "main"
    files = {f["path"]: f for f in got["files"]}
    # the branch's commit and the work on top of it, against where it left main
    assert (files["a.txt"]["added"], files["a.txt"]["removed"]) == (3, 1)
    assert files["a.txt"]["status"] == "modified"
    assert "-two\n+TWO\n" in files["a.txt"]["diff"] and "+five\n" in files["a.txt"]["diff"]
    assert files["b.txt"]["status"] == "untracked" and files["b.txt"]["added"] == 1
    assert "+привет\n" in files["b.txt"]["diff"] and not got["truncated"]


def test_on_the_default_branch_only_the_work_not_committed_shows(tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "a.txt").write_bytes(("one\nthree\n").encode("utf-8"))
    (r / "new.bin").write_bytes(b"\x00\x01\x02")
    (r / "bad.txt").write_bytes("строка\n".encode("cp1251"))       # not UTF-8
    got = changes.collect(str(r))
    assert got["branch"] == "main" and got["base"] == "HEAD"
    files = {f["path"]: f for f in got["files"]}
    assert (files["a.txt"]["added"], files["a.txt"]["removed"]) == (0, 1)
    assert files["new.bin"]["binary"] and files["new.bin"]["status"] == "untracked"
    assert "�" in files["bad.txt"]["diff"]                    # read, replaced, not fatal
    # nothing changed: an empty list
    git(r, "add", "-A")
    git(r, "commit", "-qm", "all of it")
    assert changes.collect(str(r))["files"] == []


def test_the_default_branch_is_origins_head_when_there_is_one(tmp_path: Path) -> None:
    origin = repo(tmp_path, "origin")
    git(origin, "branch", "-q", "-m", "main", "trunk")
    git(tmp_path, "clone", "-q", str(origin), "clone")
    c = tmp_path / "clone"
    git(c, "checkout", "-q", "-b", "feat")
    (c / "c.txt").write_bytes(("x\n").encode("utf-8"))
    git(c, "add", "-A")
    git(c, "commit", "-qm", "c")
    got = changes.collect(str(c))
    assert got["base"] == "origin/trunk" and [f["path"] for f in got["files"]] == ["c.txt"]


def test_a_big_diff_is_cut_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(changes, "CAP_BYTES", 2000)
    r = repo(tmp_path)
    (r / "big.txt").write_bytes(("x" * 50 + "\n" * 1).encode("utf-8"))
    (r / "huge.txt").write_bytes(("y\n" * 5000).encode("utf-8"))
    got = changes.collect(str(r))
    files = {f["path"]: f for f in got["files"]}
    assert files["big.txt"]["diff"] and files["huge.txt"]["diff"] == "" and files["huge.txt"]["cut"]
    assert files["huge.txt"]["added"] == 5000          # counted, only not shown
    assert got["truncated"] and "cut at 2 KB: 1 file not shown" in got["note"]


def test_a_folder_that_is_not_a_repository_says_so(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    got = changes.collect(str(tmp_path / "plain"))
    assert got == {"repo": False, "message": f"{tmp_path / 'plain'} is not a git repository — "
                                             "there are no changes to show"}


# ── commit and PR, on their own ──────────────────────────────────────────────
def test_commit_takes_the_paths_given_or_everything(tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "a.txt").write_bytes(("changed\n").encode("utf-8"))
    (r / "n.txt").write_bytes(("new\n").encode("utf-8"))
    done = changes.commit(str(r), "only the new file", ["n.txt"])
    assert done["branch"] == "main" and done["text"].startswith(f"Committed {done['sha']} on main")
    assert git(r, "show", "--name-only", "--format=%s", "HEAD").split() == \
        ["only", "the", "new", "file", "n.txt"]
    assert "a.txt" in git(r, "status", "--porcelain")            # left as it was
    changes.commit(str(r), "the rest")
    assert git(r, "status", "--porcelain") == ""
    with pytest.raises(changes.GitError, match="nothing to commit"):
        changes.commit(str(r), "again")
    with pytest.raises(changes.GitError, match="paths are"):
        changes.commit(str(r), "out", ["../elsewhere"])


def test_pr_is_refused_on_the_default_branch_and_without_gh(tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    r = repo(tmp_path)
    with pytest.raises(changes.GitError, match=r"default branch \(main\) — make a branch first"):
        changes.pr(str(r), "t")
    git(r, "checkout", "-q", "-b", "feat")
    monkeypatch.setattr(changes.shutil, "which", lambda name: None)
    with pytest.raises(changes.GitError, match="gh .* is not installed on the laptop"):
        changes.pr(str(r), "t")


def _fake_gh(where: Path, logged_in: bool = True) -> Path:
    bin_dir = where / "bin"
    bin_dir.mkdir(parents=True)
    log = where / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(f"""#!{sys.executable}
import sys
open({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["auth", "status"]:
    sys.exit(0 if {logged_in!r} else 1)
if sys.argv[1:3] == ["pr", "create"]:
    print("https://github.com/acme/app/pull/42")
""")
    gh.chmod(0o755)
    return bin_dir


@pytest.mark.skipif(os.name == "nt", reason="the fake gh is a script with a shebang")
def test_pr_pushes_the_branch_and_opens_one_with_gh(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    r = repo(tmp_path)
    git(r, "remote", "add", "origin", str(origin))
    git(r, "push", "-q", "origin", "main")
    git(r, "checkout", "-q", "-b", "feat")
    (r / "a.txt").write_bytes(("new\n").encode("utf-8"))
    git(r, "commit", "-qam", "change")
    path = os.environ["PATH"]
    monkeypatch.setenv("PATH", str(_fake_gh(tmp_path / "out", logged_in=False)) + os.pathsep + path)
    with pytest.raises(changes.GitError, match="gh is not logged in on the laptop"):
        changes.pr(str(r), "Title")
    assert git(origin, "branch", "--list", "feat") == ""          # nothing pushed
    monkeypatch.setenv("PATH", str(_fake_gh(tmp_path / "in")) + os.pathsep + path)
    done = changes.pr(str(r), "Title", "Body")
    assert done["url"] == "https://github.com/acme/app/pull/42" and done["branch"] == "feat"
    # pushed, with its upstream set; gh got argv, not a shell line
    assert git(origin, "rev-parse", "feat") == git(r, "rev-parse", "HEAD")
    assert git(r, "config", "branch.feat.remote").strip() == "origin"
    log = (tmp_path / "in" / "gh.log").read_text().splitlines()
    assert log == ["auth status", "pr create --head feat --title Title --body Body"]


# ── through the host, sealed ─────────────────────────────────────────────────
def _host(tmp_path: Path, cwd: Path, rights: str = "control") -> tuple[Host, Phone, Plane]:
    t = tmp_path / "s.jsonl"
    t.write_text(json.dumps({"type": "user", "uuid": "u1", "message": {
        "role": "user", "content": "hi"}}) + "\n")
    registry.record(parse_event("claude-code", {
        "hook_event_name": "Stop", "session_id": "s1", "cwd": str(cwd),
        "transcript_path": str(t)}), {"HOME": "/h"})
    plane = Plane()
    host = Host(plane, machine=MACHINE, backends=[], load_profiles=lambda: None, plaintext=False)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="Pixel", pub=phone.pub, rights=rights))
    host.snapshot()
    return host, phone, plane


def _workers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("axor-git-")]


def _ask(host: Host, phone: Phone, plane: Plane, command: dict, seq: int = 1) -> list[dict]:
    plane.posted.clear()
    plane.commands = [phone.send({"session": SID, "id": f"c{seq}", **command}, seq)]
    host.poll_inbox()
    for t in _workers():          # git runs on a worker thread; its answer comes after
        t.join(30)
    return phone.read(plane.posted)


def test_the_phone_reads_the_changes_the_plane_cannot(tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "secret.txt").write_bytes(("the secret plan\n").encode("utf-8"))
    host, phone, plane = _host(tmp_path, r, rights="view")       # view is enough to read
    (got,) = _ask(host, phone, plane, {"type": "changes"})
    assert got["type"] == "changes" and got["id"] == "c1" and got["ok"] and got["repo"]
    assert got["files"][0]["path"] == "secret.txt"
    assert "secret" not in json.dumps(plane.posted)
    # not a repository: a sentence, not an error
    (tmp_path / "plain").mkdir()
    host2, phone2, plane2 = _host(tmp_path / "plain", tmp_path / "plain")
    (got,) = _ask(host2, phone2, plane2, {"type": "changes"})
    assert got["ok"] and not got["repo"] and "is not a git repository" in got["message"]


def test_a_commit_from_the_phone_shows_in_the_chat_and_the_plane_logs_only_the_act(
        tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "a.txt").write_bytes(("the secret plan\n").encode("utf-8"))
    host, phone, plane = _host(tmp_path, r)
    frames = _ask(host, phone, plane, {"type": "commit", "message": "Secret fix"})
    act, chat = frames
    assert act["type"] == "act" and act["act"] == "commit" and act["ok"] and act["id"] == "c1"
    assert act["text"].startswith(f"Committed {act['sha']} on main: Secret fix")
    assert git(r, "log", "-1", "--format=%s").strip() == "Secret fix"
    assert chat["type"] == "chat" and chat["session"] == SID
    assert chat["events"][0]["text"].startswith("Commit from Pixel: Committed")
    audit = [f for f in plane.posted if f["type"] == "audit"]
    assert audit == [{"type": "audit", "act": "commit", "ok": True, "device": phone.id}]
    clear = json.dumps([f for f in plane.posted if f["type"] != "sealed"])
    assert "Secret" not in clear and "secret" not in clear
    # again: nothing to commit, said, logged as not done
    act, chat = _ask(host, phone, plane, {"type": "commit", "message": "again"}, 2)
    assert not act["ok"] and act["text"].startswith("nothing to commit")
    assert chat["events"][0]["is_error"]
    assert [f for f in plane.posted if f["type"] == "audit"][0]["ok"] is False
    # a PR from the default branch: refused
    act, _ = _ask(host, phone, plane, {"type": "pr", "title": "x"}, 3)
    assert not act["ok"] and "make a branch first" in act["text"]


def test_a_view_only_device_may_read_the_changes_but_not_commit_or_open_a_pr(
        tmp_path: Path) -> None:
    r = repo(tmp_path)
    (r / "a.txt").write_bytes(("changed\n").encode("utf-8"))
    host, phone, plane = _host(tmp_path, r, rights="view")
    for seq, command in enumerate([{"type": "commit", "message": "m"}, {"type": "pr"}], 1):
        (got,) = _ask(host, phone, plane, command, seq)
        assert got["type"] == "result" and not got["ok"]
        assert f"this device may not {command['type']} here" in got["error"]
        assert not [f for f in plane.posted if f["type"] == "audit"]
    assert git(r, "log", "--format=%s").split() == ["first"]


@pytest.mark.skipif(os.name == "nt", reason="the fake gh is a script with a shebang")
def test_a_slow_pr_never_holds_up_typing_into_another_session(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r = repo(tmp_path)
    git(r, "checkout", "-q", "-b", "feat")
    release = tmp_path / "release"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"""#!{sys.executable}
import os, sys, time
while not os.path.exists({str(release)!r}):
    time.sleep(0.05)
sys.exit(1)
""")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    # a second session, in a terminal this host types into
    t = tmp_path / "s2.jsonl"
    t.write_text("")
    registry.record(parse_event("claude-code", {
        "hook_event_name": "Stop", "session_id": "s2", "cwd": str(r),
        "transcript_path": str(t)}), {"HOME": "/h", "WEZTERM_PANE": "7"})
    host, phone, plane = _host(tmp_path, r)
    run = Runner()
    host.backends = [Wez(run)]
    host.snapshot()
    try:
        plane.commands = [phone.send({"type": "pr", "session": SID, "id": "c1"}, 1)]
        started = time.monotonic()
        host.poll_inbox()
        assert time.monotonic() - started < 2 and _workers()       # gh still runs
        plane.commands = [phone.send({"type": "text", "session": "claude-code:s2",
                                      "text": "go on", "id": "c2"}, 2)]
        host.poll_inbox()
        assert ["wezterm", "cli", "send-text", "--pane-id", "7", "--", "go on"] in run.calls
        plane.posted.clear()
        plane.commands = [phone.send({"type": "pr", "session": SID, "id": "c3"}, 3)]
        host.poll_inbox()
        (busy,) = phone.read(plane.posted)
        assert busy["id"] == "c3" and not busy["ok"] and busy["text"].startswith("still working")
    finally:
        release.write_text("")
    plane.posted.clear()
    for w in _workers():
        w.join(30)
    act = next(f for f in phone.read(plane.posted) if f["type"] == "act")
    assert act["id"] == "c1" and not act["ok"] and "gh is not logged in" in act["text"]
