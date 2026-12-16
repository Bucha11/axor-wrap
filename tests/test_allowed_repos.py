"""The repositories a team lets its coding agents work in (plane: Governance →
Policy → Allowed repositories).

The team's policy may name repositories, by the opaque id sessions report
(axor_wrap.agents.repo): none named, any. A session in another one is an
incident on the plane, once, and — enforcing — each of its calls is held; a
session from the phone or a job is not started there at all, and a new folder
(no repository the list names) is not made. With operator keys the plane's
list narrows what was signed and an unsigned empty list widens nothing."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from axor_wrap import folders
from axor_wrap import worker as w
from axor_wrap.agents import parse_event, rules, signed
from axor_wrap.agents.repo import repo_identity
from axor_wrap.agents.sidecar import Sidecar
from axor_wrap.remote import accounts, providers, terminal
from axor_wrap.remote.devices import HostKey
from axor_wrap.remote.host import Host
from tests.test_providers import MACHINE, _Plane, _Spawner, host_key  # noqa: F401 - fixture
from tests.test_recipes import repos_file  # noqa: F401 - fixture
from tests.test_refusal_workaround import Link
from tests.test_worker import PRESET, TREE_JOB, FakePlane


def _repo(path: Path, remote: str | None = "git@github.com:acme/api.git") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def _policy(repos: list[str], mode: str = "enforce") -> dict:
    return {"rules": {"allow": [], "mode": mode, "repos": repos}}


# ── which repositories ──────────────────────────────────────────────────────
def test_any_repository_until_an_admin_names_some(tmp_path: Path) -> None:
    api = repo_identity(str(_repo(tmp_path / "api")))
    # the same repository over HTTPS is the same id
    again = repo_identity(str(_repo(tmp_path / "api2", "https://github.com/Acme/API")))
    assert api == again and api[1] == "acme/api"
    for policy in (None, {"skills_off": []}, {"rules": {"allow": []}}, _policy([])):
        assert rules.team_repos(policy) is None
        assert rules.repo_refusal(policy, *api) is None
    assert rules.repo_refusal(_policy([api[0], "r-other"]), *api) is None
    assert rules.repo_refusal(_policy(["r-other"]), *api) == (
        "acme/api is not among the repositories your team lets its coding agents work in")
    # a folder with no remote is its own repository: not on the list, refused
    local = repo_identity(str(_repo(tmp_path / "scratch", None)))
    assert local[0].startswith("p-")
    assert "scratch is not among" in rules.repo_refusal(_policy([api[0]]), *local)


def test_with_operator_keys_the_plane_narrows_the_signed_list_and_never_widens_it() -> None:
    from axor_core.kernel.jcs import canonicalize
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(b"\x09" * 32)
    keys = {"op": key.public_key().public_bytes(serialization.Encoding.Raw,
                                                serialization.PublicFormat.Raw).hex()}
    doc = {"kind": "coding_policy", "org": "o", "seq": 3, "skills_team": [],
           "rules": {"allow": [], "mode": "enforce", "repos": ["r-a", "r-b"]}}
    statement = {"payload": doc, "operator": "op", "sig": key.sign(canonicalize(doc)).hex()}
    # the plane lists one of them, unsigned: only that one
    out, _, ok = signed.trusted_policy(keys, {**_policy(["r-a"]), "signed": statement}, 0)
    assert ok and rules.team_repos(out) == {"r-a"}
    # the plane emptied the list, unsigned: the signed one stands
    out, _, ok = signed.trusted_policy(keys, {**_policy([]), "signed": statement}, 0)
    assert ok and rules.team_repos(out) == {"r-a", "r-b"}
    # nothing signed: the plane's list narrows as it is
    out, _, ok = signed.trusted_policy(keys, _policy(["r-c"]), 0)
    assert not ok and rules.team_repos(out) == {"r-c"}


# ── a session there: an incident, its calls held ────────────────────────────
def _ev(root: Path, name: str, **fields: object):
    return parse_event("claude-code", {"session_id": "s1", "cwd": str(root),
                                       "hook_event_name": name, **fields}, {})


def _repo_lines(link: Link) -> list[dict]:
    return [ln["payload"] for ln in link.lines
            if ln.get("kind") == "intent" and ln["payload"].get("role") == "repo"]


def _read(root: Path, car: Sidecar, n: int = 1) -> dict:
    return car.handle(_ev(root, "PreToolUse", tool_name="Read",
                          tool_input={"file_path": str(root / "a.py")}, tool_use_id=f"t{n}"))


def test_a_session_in_a_repository_the_team_does_not_allow_is_held_and_said_once(
        tmp_path: Path) -> None:
    root = _repo(tmp_path / "api")
    link = Link(_policy(["r-other"]))
    car = Sidecar(str(root), enforce=True, link_factory=lambda n: link)
    car.handle(_ev(root, "UserPromptSubmit", prompt="fix the bug"))
    first, second = _read(root, car, 1), _read(root, car, 2)
    for out in (first, second):
        assert out["allow"] is False
        assert "acme/api is not among the repositories" in out["reason"]
        assert "Allowed repositories" in out["reason"]
    car.handle(_ev(root, "Stop"))
    repo_id, label = repo_identity(str(root))
    assert _repo_lines(link) == [{                                       # once, not per call
        "role": "repo", "repo": repo_id, "label": label,
        "reason": "acme/api is not among the repositories your team lets its coding agents "
                  "work in"}]


def test_observing_it_records_the_incident_and_holds_nothing(tmp_path: Path) -> None:
    root = _repo(tmp_path / "api")
    link = Link(_policy(["r-other"], mode="observe"))
    car = Sidecar(str(root), enforce=True, link_factory=lambda n: link)
    assert _read(root, car)["allow"] is True
    assert [p["label"] for p in _repo_lines(link)] == ["acme/api"]


def test_a_repository_on_the_list_is_no_incident(tmp_path: Path) -> None:
    root = _repo(tmp_path / "api")
    link = Link(_policy([repo_identity(str(root))[0]]))
    car = Sidecar(str(root), enforce=True, link_factory=lambda n: link)
    assert _read(root, car)["allow"] is True
    assert _repo_lines(link) == []


# ── nothing starts there: the phone, a job ──────────────────────────────────
def _host(plane: _Plane, spawner: _Spawner, key: HostKey) -> Host:
    return Host(plane, machine=MACHINE, backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: [], isdir=lambda p: True, spawner=spawner, host_key=key)


def test_a_session_from_the_phone_is_not_started_in_a_repository_the_team_does_not_allow(
        host_key: HostKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(terminal, "backends", lambda: [])
    monkeypatch.setattr(accounts, "trust_folder", lambda *a: None)
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: True)
    monkeypatch.setattr(folders, "new_folder", lambda name: pytest.fail("made a new folder"))
    root = _repo(tmp_path / "api")
    policy = _policy(["r-other"])
    monkeypatch.setattr(providers.PLANE, "policy", lambda: policy)
    spawn = {"type": "spawn", "agent": "claude-code", "prompt": ""}
    plane = _Plane([{"seq": 1, **spawn, "cwd": str(root)}, {"seq": 2, **spawn, "new_folder": "new-app"}], [])
    spawner = _Spawner()
    host = _host(plane, spawner, host_key)
    host.heartbeat()
    in_repo, new = host.poll_inbox()
    assert in_repo["ok"] is False and "acme/api is not among" in in_repo["error"]
    assert new["ok"] is False and "a new folder is not among" in new["error"]
    assert spawner.spawned == []
    # on the list: it starts
    policy["rules"]["repos"] = [repo_identity(str(root))[0]]
    plane.commands = [{"seq": 3, **spawn, "cwd": str(root)}]
    assert [r["ok"] for r in host.poll_inbox()] == [True]
    assert len(spawner.spawned) == 1


def test_a_job_does_not_start_in_a_repository_the_team_does_not_allow(
        tmp_path: Path, repos_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    root = _repo(tmp_path / "api")
    monkeypatch.setattr(providers.PLANE, "policy", lambda: _policy(["r-other"]))
    monkeypatch.setattr(folders, "new_folder", lambda name: pytest.fail("made a new folder"))
    plane = FakePlane([{**TREE_JOB, "spec": {**PRESET, "repo": str(root)}},
                       {**TREE_JOB, "spec": {**PRESET, "new_folder": "new-app"}}])
    worker = w.Worker(plane, None, plane_url="https://plane.test", key="k", kinds=list(w.KINDS),
                      machine="h-1", repos=lambda: [root], sleep=lambda _s: None)
    worker.heartbeat = lambda: None
    worker.run_tree = lambda *a, **k: pytest.fail("ran")
    worker.loop(once=True)
    in_repo, new = plane.completed
    assert in_repo["state"] == "failed" and "acme/api is not among" in in_repo["error"].lower()
    assert new["state"] == "failed" and "a new folder is not among" in new["error"].lower()
