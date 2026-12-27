"""`axor-wrap daemon`: the host and the worker in one process, for the whole
machine — every repository it knows, one heartbeat naming its jobs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from axor_wrap import connection, daemon
from axor_wrap.agents.events import parse_event
from axor_wrap.remote import profiles, registry
from axor_wrap.remote.host import Host


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))
    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    monkeypatch.delenv("AXOR_INGEST_KEY", raising=False)


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path.resolve()


def _session(cwd: Path, session: str) -> None:
    registry.record(parse_event("claude-code", {"hook_event_name": "Stop", "session_id": session,
                                                "cwd": str(cwd)}), {"HOME": "/h"})


def test_the_repositories_are_connects_and_each_one_a_session_ran_in(tmp_path: Path) -> None:
    home, api, web = (_git_repo(tmp_path / n) for n in ("home", "api", "web"))
    connection.save("https://plane.test", "k", repo=str(home))
    (api / "src").mkdir()
    _session(api / "src", "s1")                  # a subfolder: its repository
    _session(web, "s2")
    _session(tmp_path / "gone", "s3")           # no folder any more
    found = daemon.known_repos()
    assert sorted(found) == [api, home, web]


def test_the_one_a_session_last_ran_in_comes_first(tmp_path: Path) -> None:
    old, new, idle = (_git_repo(tmp_path / n) for n in ("old", "new", "idle"))
    daemon.repos_path().parent.mkdir(parents=True, exist_ok=True)
    daemon.repos_path().write_text(json.dumps({"repos": [str(idle), str(old), str(new)]}))
    records = [{"cwd": str(old), "updated": 100.0}, {"cwd": str(new / "src"), "updated": 300.0},
               {"cwd": str(old), "started": 200.0}]
    assert daemon.known_repos(sessions=lambda: records) == [new, old, idle]


def test_an_agents_worktree_is_no_repository_of_its_own(tmp_path: Path) -> None:
    api = _git_repo(tmp_path / "api")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "x"], cwd=api, check=True)
    tree = tmp_path / "api-fix"
    subprocess.run(["git", "worktree", "add", "-q", str(tree)], cwd=api, check=True)
    _session(api, "s1")
    _session(tree, "s2")                        # an agent at work in its copy
    assert daemon.known_repos() == [api]
    # connect's own folder is served even when it is a worktree
    connection.save("https://plane.test", "k", repo=str(tree.resolve()))
    assert sorted(daemon.known_repos()) == sorted([api, tree.resolve()])


def test_a_repository_seen_once_stays_while_its_folder_is_there(tmp_path: Path) -> None:
    api, web = _git_repo(tmp_path / "api"), _git_repo(tmp_path / "web")
    _session(api, "s1")
    _session(web, "s2")
    assert sorted(daemon.known_repos()) == [api, web]
    # the sessions are gone from the registry (a day old); the repositories stay
    asked = []
    assert sorted(daemon.known_repos(sessions=list, toplevel=asked.append)) == [api, web]
    assert asked == []
    shutil.rmtree(web)
    assert daemon.known_repos(sessions=list) == [api]
    assert json.loads(daemon.repos_path().read_text()) == {"repos": [str(api)]}


def test_a_jobs_scratch_repository_in_the_temporary_folder_is_never_served(
        tmp_path: Path) -> None:
    api = _git_repo(tmp_path / "api")
    scratch = _git_repo(tmp_path / "system-temp" / "axor-setup-health-69q70w80" / "repo")
    daemon.repos_path().parent.mkdir(parents=True, exist_ok=True)
    daemon.repos_path().write_text(json.dumps({"repos": [str(api), str(scratch)]}))
    _session(scratch, "s1")                     # a health check's run, recorded before 0.5.9
    assert daemon.known_repos() == [api]
    assert json.loads(daemon.repos_path().read_text()) == {"repos": [str(api)]}


def test_a_swarm_agents_worktree_is_never_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api = _git_repo(tmp_path / "api")
    connection.save("https://plane.test", "k", repo=str(api))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tree = tmp_path / "home" / ".cache" / "axor" / "worktrees" / "big" / "build_c_0.1.abc"
    tree.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {api}/.git/worktrees/build_c_0\n")
    assert daemon.known_repos(sessions=lambda: [{"cwd": str(tree)}], toplevel=str) == [api]


def test_a_session_inside_a_known_repository_costs_no_git(tmp_path: Path) -> None:
    api = _git_repo(tmp_path / "api")
    connection.save("https://plane.test", "k", repo=str(api))
    (api / "deep").mkdir()
    asked = []
    out = daemon.known_repos(sessions=lambda: [{"cwd": str(api / "deep")}],
                             toplevel=lambda c: asked.append(c) or "")
    assert out == [api] and asked == []


class _Plane:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        self.calls.append((method, path, body))
        return {}


def test_one_heartbeat_names_the_machine_its_jobs_and_repositories(tmp_path: Path) -> None:
    api = _git_repo(tmp_path / "api")
    skill = api / ".claude" / "skills" / "changelog"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: changelog\n---\n")
    connection.save("https://plane.test", "k", repo=str(api))
    plane = _Plane()
    worker = daemon.machine_worker(plane, "https://plane.test", "k", "h-laptop")
    host = Host(plane, machine="h-laptop", backends=[], plaintext=True, beat=worker.heartbeat)
    host.heartbeat()
    ((_, path, body),) = plane.calls
    assert path == "/v1/machines/heartbeat"
    assert body["machine_id"] == "h-laptop" and body["jobs"] == worker.kinds
    assert body["repos"] == [{"path": str(api), "label": "api", "skills": ["changelog"]}]
    assert worker.root == api            # a job that names none runs where connect ran
    assert body["sessions"] == 0
    # what stops if the laptop goes quiet: the sessions working at the last tick
    host._statuses = {"a": "working", "b": "done", "c": "working", "d": "asks"}
    host.heartbeat()
    assert plane.calls[-1][2]["sessions"] == 2


def test_without_connect_the_daemon_says_how(capsys: pytest.CaptureFixture[str]) -> None:
    assert daemon.main() == 2
    assert "axor-wrap connect" in capsys.readouterr().err


def test_the_worker_starts_again_after_the_plane_failed_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from axor_wrap.worker import WorkerError

    stop = threading.Event()
    tries = []

    class Flaky:
        def loop(self) -> None:
            tries.append(1)
            if len(tries) == 3:
                stop.set()
            raise WorkerError("HTTP 502")

    monkeypatch.setattr(daemon, "RETRY_FIRST_S", 0.0)
    daemon._work(Flaky(), stop)
    assert len(tries) == 3


def test_a_session_opened_from_the_phone_during_an_eval_still_reports(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The eval's trial marker is set in this process while a job runs: a
    session the phone opens meanwhile must not inherit it."""
    from axor_wrap.agents.sidecar import ENV_EVAL_TRIAL

    spawned = []

    class Spawner:
        conf: dict = {}

        def choose(self, asked: object, recent: object) -> str:
            return "wezterm"

        def spawn(self, name: str, agent: str, cwd: str, argv: list, env: dict,
                  panes: list) -> None:
            spawned.append(env)

    host = Host(_Plane(), machine="h-laptop", backends=[], plaintext=True,
                load_profiles=lambda: None, isdir=lambda p: True, spawner=Spawner())
    monkeypatch.setenv(ENV_EVAL_TRIAL, "1")
    assert host.handle({"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": "/w",
                        "profile": None})["ok"]
    monkeypatch.delenv(ENV_EVAL_TRIAL)
    assert host.handle({"seq": 2, "type": "spawn", "agent": "claude-code", "cwd": "/w",
                        "profile": None})["ok"]
    assert spawned[0].get(ENV_EVAL_TRIAL) == "0" and ENV_EVAL_TRIAL not in spawned[1]
    assert os.environ.get(ENV_EVAL_TRIAL) is None


def test_pairing_a_phone_keeps_the_machines_jobs_on_the_console(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The plane takes a heartbeat without jobs as "runs none": the one
    `host pair` sends is the daemon's."""
    from axor_wrap.remote import host as host_mod

    connection.save("https://plane.test", "k")
    plane = _Plane()
    monkeypatch.setattr("axor_wrap.worker.http_client", lambda url, key: plane)
    monkeypatch.setattr("axor_wrap.remote.pairing.pair", lambda http, machine, url: None)
    assert host_mod.pair_main() == 1
    ((_, path, body),) = plane.calls
    assert path == "/v1/machines/heartbeat" and body["machine_id"] == host_mod.machine_id()
    assert body["jobs"] and "repos" in body


def test_host_run_alone_keeps_the_machines_jobs_on_the_console(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.remote import host as host_mod

    connection.save("https://plane.test", "k")
    plane = _Plane()
    monkeypatch.setattr("axor_wrap.worker.http_client", lambda url, key: plane)
    monkeypatch.setattr(host_mod.Host, "run", lambda self: self.heartbeat())
    assert host_mod.main() == 0
    ((_, path, body),) = plane.calls
    assert path == "/v1/machines/heartbeat" and body["machine_id"] == host_mod.machine_id()
    assert body["jobs"] and "repos" in body


def test_each_line_of_the_daemons_log_says_when() -> None:
    import io

    out = io.StringIO()
    log = daemon.Stamped(out, clock=lambda: "2026-12-08 16:56:30")
    log.write("[axor host] inbox: timed out\n[axor daemon] jobs: ")
    log.write("refused\nTraceback (most recent call last):\n  File x\n")
    assert out.getvalue() == ("2026-12-08 16:56:30 [axor host] inbox: timed out\n"
                              "2026-12-08 16:56:30 [axor daemon] jobs: refused\n"
                              "2026-12-08 16:56:30 Traceback (most recent call last):\n"
                              "2026-12-08 16:56:30   File x\n")
    log.flush()


def test_a_term_ends_the_daemon_through_its_finally(tmp_path: Path) -> None:
    """kill (TERM) runs the daemon's finally, as Ctrl+C does: its programs end with it."""
    import signal
    import sys

    done = tmp_path / "done"
    code = ("import time\nfrom axor_wrap import daemon\ndaemon._stop_on_term()\n"
            f"try:\n    print('up', flush=True)\n    time.sleep(30)\nexcept KeyboardInterrupt:\n    pass\n"
            f"finally:\n    open({str(done)!r}, 'w').close()\n")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline() == b"up\n"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(10) == 0 and done.exists()
    finally:
        proc.kill()
        proc.wait()


def test_new_session_is_offered_the_folders_its_person_started_agents_in(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.remote import folders

    monkeypatch.setattr(daemon, "_temp_root", lambda: str(tmp_path / "system-temp"))
    work = tmp_path / "work"                    # no repository: those are in it
    api, web = _git_repo(work / "api"), _git_repo(work / "web")
    scratch = tmp_path / "system-temp" / "axor-piece-1"
    scratch.mkdir(parents=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {api}/.git/worktrees/tree\n")
    started = [(str(api), 100.0), (str(work), 300.0), (str(scratch), 400.0), (str(tree), 500.0),
               (str(tmp_path), 600.0), (str(tmp_path / "gone"), 700.0), ("", 800.0), (str(web), 200.0)]
    assert folders.known(started) == [str(work), str(web), str(api)]
    # a day later no session is left: remembered, while the folder is there
    shutil.rmtree(web)
    assert folders.known([]) == [str(work), str(api)]
    assert folders.known([(str(api), 900.0)]) == [str(api), str(work)]


def test_the_phone_is_told_where_a_session_started_not_where_its_agent_went(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "_temp_root", lambda: str(tmp_path / "system-temp"))
    work = tmp_path / "work"
    (work / "api").mkdir(parents=True)
    _session(work, "s1")
    _session(work / "api", "s1")                # cd api, in the same session
    host = Host(_Plane(), machine="m", backends=[], load_profiles=lambda: None)
    assert host.snapshot()[0]["cwd"] == str(work / "api")
    assert host.start_folders == [str(work)]
