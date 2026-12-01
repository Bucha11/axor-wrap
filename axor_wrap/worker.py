"""`axor-wrap worker`: run, in this repository, the jobs you queue from the UI.

Started by hand in a repository, it stays in the foreground: it tells the
Control Plane it is on line (a heartbeat with the agents it can run), asks for
the jobs its owner queued for it, and runs them one at a time: a skill eval —
the coding agent with the skill and without it, a few times each, judged by the
task's "done when" command, the report posted back to the plane — a tree of
agents, run as `axor-wrap tree run` runs an axor.tree.yaml, which shows itself
under Agents → agent trees as it goes — or a context health check of this
repository's setup, run as `python -m axor_eval.setup_health run … --plane`
runs one, its report on Context health.

It says in its heartbeat which kinds of job it runs, and takes no other: a job
of a kind it does not know is left on the plane, never claimed.

It runs only what its owner queued. The plane offers a machine nothing else —
a job is a coding agent with permissions bypassed and a shell command, and no
one but the machine's owner may put that on it — and the worker prints each
job before it starts, so what runs in this terminal is never a surprise.

Progress goes back after every run, and every minute during one (so a long run
does not let the job's lease lapse). A cancel from the UI stops the job after
the run in progress: a run cannot be interrupted halfway.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

HEARTBEAT_S = 20.0
KEEPALIVE_S = 60.0
_TIMEOUT_S = 30.0
AGENT_BINARIES = {"claude-code": "claude", "codex": "codex"}
_INSTALL_HINT = "pip install 'axor-wrap[eval]'"
KINDS = ("skill_eval", "tree_run", "setup_health")
# the kinds that run through axor-eval, and the module each needs
_EVAL_KINDS = {"skill_eval": "axor_eval.skills", "setup_health": "axor_eval.setup_health"}


class WorkerError(RuntimeError):
    """The plane could not be reached, or refused the worker."""


class Cancelled(Exception):  # noqa: N818 - control flow, raised from the eval's callback
    """The owner cancelled the job; raised between runs."""


Http = Callable[[str, str, dict | None], dict]


def http_client(url: str, key: str) -> Http:
    """A JSON client for the plane, on the machine's saved key."""
    base = url.rstrip("/")

    def call(method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310 - the owner's plane
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise WorkerError(f"{method} {path}: HTTP {exc.code} {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise WorkerError(f"{method} {path}: {exc}") from exc
        return json.loads(raw) if raw else {}

    return call


def machine_id(root: Path) -> str:
    """This repository on this host — the same id every time it starts here."""
    seed = f"{socket.gethostname()}:{root.resolve()}"
    return "m-" + hashlib.sha256(seed.encode()).hexdigest()[:16]


def agents_here() -> list[str]:
    """The coding agents on this machine's PATH."""
    return [name for name, binary in AGENT_BINARIES.items() if shutil.which(binary)]


def _importable(module: str) -> bool:
    try:
        importlib.import_module(module)
    except ImportError:
        return False
    return True


def kinds_here() -> list[str]:
    """The kinds of job this worker runs: a tree always; a skill eval and a
    context health check with an axor-eval that has them."""
    return [k for k in KINDS if k not in _EVAL_KINDS or _importable(_EVAL_KINDS[k])]


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def run_skill_eval(job: dict, root: Path, report_trial: Callable[[Any], None],
                   plane_url: str, key: str, *,
                   on_start: Callable[[int], None] = lambda _total: None) -> str:
    """Run one skill-eval job here; the eval id of the report it posted.
    ``on_start`` gets the number of runs, counted by axor-eval itself."""
    from axor_eval.skills.__main__ import post_to_plane
    from axor_eval.skills.report import to_json
    from axor_eval.skills.runner import run_eval
    from axor_eval.skills.spec import load_spec

    # load_spec resolves the skills and the repository against the spec
    # file's folder: it is written here, read at once, and removed.
    spec_file = root / f".axor-job-{job['job_id']}.json"
    spec_file.write_text(json.dumps(job["spec"]), encoding="utf-8")
    try:
        spec = load_spec(spec_file)
    finally:
        spec_file.unlink(missing_ok=True)
    on_start(len(spec.tasks) * spec.trials * len(spec.arms))
    results = run_eval(spec, on_trial=report_trial)
    return post_to_plane(to_json(spec, results), plane_url, key)


def run_setup_health(job: dict, root: Path, on_run: Callable[[Any], None],
                     plane_url: str, key: str, *,
                     on_start: Callable[[int], None] = lambda _total: None) -> str:
    """Run one context health check of this repository's setup, as `python -m
    axor_eval.setup_health run <spec> --trials N --plane` does — the last check
    on the plane is the baseline, the team's memory is part of the setup, the
    report is posted to the plane; the check's id. ``on_start`` gets the number
    of runs with the full setup (finding a culprit adds more)."""
    from axor_eval.setup_health import load_spec, run_check, to_json
    from axor_eval.setup_health.__main__ import _baseline_from_plane, post_to_plane
    from axor_eval.setup_health.probes import PROBES
    from axor_eval.setup_health.setup import PlaneMemoryError, memory_from_plane

    # the spec file the CLI reads: this repository, the agent; read at once
    with tempfile.TemporaryDirectory(prefix="axor-health-") as tmp:
        spec_file = Path(tmp) / "setup-health.json"
        spec_file.write_text(json.dumps({"repo": str(root.resolve()),
                                         "agent": job["spec"].get("agent", "claude-code")}),
                             encoding="utf-8")
        spec = load_spec(spec_file, trials=job["spec"].get("trials"))
    baseline = _baseline_from_plane(plane_url, key)
    try:
        memory = memory_from_plane(spec.repo, plane_url, key)
    except PlaneMemoryError as exc:
        _say(f"  plane: {exc} — checking without it")
        memory = []
    on_start(sum(p.family in spec.families for p in PROBES) * spec.trials)
    report = to_json(run_check(spec, baseline=baseline, on_run=on_run, memory=memory))
    return post_to_plane(report, plane_url, key)


def run_tree_job(job: dict, root: Path, plane_url: str, key: str, *,
                 on_start: Callable[[str, int], None] = lambda _id, _total: None) -> str:
    """Run one tree job here, as `axor-wrap tree run` would — the same plan
    check first; the tree run's id. ``on_start`` gets that id and the number of
    agent runs before the first node starts."""
    from axor_wrap.agents.tree import TreeSpecError, parse_tree, plan_check, run_tree

    spec = parse_tree(job["spec"])
    if any(n.command for n in spec.nodes):
        # the plane never queues one; a tree from the UI is Claude Code or Codex
        raise TreeSpecError("a queued tree runs Claude Code or Codex, never a command")
    blocked = plan_check(spec, plane_url, key)
    if blocked:
        raise TreeSpecError(blocked)
    tree_run = f"tree-{uuid.uuid4().hex[:8]}"
    on_start(tree_run, sum(n.count for n in spec.nodes))
    run = asyncio.run(run_tree(spec, str(root), plane_url=plane_url, tree_run=tree_run))
    outcomes = run.report["nodes"]
    if any(o.get("status") == "stopped" for outs in outcomes.values() for o in outs):
        raise Cancelled
    failed = [n for n, outs in outcomes.items() if any(o.get("status") != "ok" for o in outs)]
    if failed:
        raise RuntimeError(f"not every node completed: {', '.join(failed)}")
    return tree_run


@contextlib.contextmanager
def _trial_env():  # noqa: ANN202
    """The trial runs inherit the repository's hooks in their copy: told they
    are eval trials, their sidecars report nothing to the plane (QA-505)."""
    from axor_wrap.agents.sidecar import ENV_EVAL_TRIAL

    before = os.environ.get(ENV_EVAL_TRIAL)
    os.environ[ENV_EVAL_TRIAL] = "1"
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(ENV_EVAL_TRIAL, None)
        else:
            os.environ[ENV_EVAL_TRIAL] = before


class Worker:
    def __init__(self, http: Http, root: Path, *, plane_url: str, key: str,
                 run: Callable[..., str] = run_skill_eval,
                 run_tree: Callable[..., str] = run_tree_job,
                 run_health: Callable[..., str] = run_setup_health,
                 kinds: list[str] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.http = http
        self.root = root
        self.machine = machine_id(root)
        self.plane_url = plane_url
        self.key = key
        self.run = run
        self.run_tree = run_tree
        self.run_health = run_health
        self.kinds = kinds_here() if kinds is None else kinds
        self.sleep = sleep
        self._passed: set[str] = set()

    def heartbeat(self) -> None:
        from axor_wrap.agents.repo import repo_identity

        _, label = repo_identity(str(self.root))
        self.http("POST", "/v1/machines/heartbeat", {
            "machine_id": self.machine, "host": socket.gethostname(), "repo": label,
            "agents": agents_here(), "jobs": self.kinds})

    def jobs(self) -> list[dict]:
        """The jobs queued here of a kind this worker runs; any other is left
        where it is, said once."""
        out = []
        for job in self.http("GET", f"/v1/machines/{self.machine}/jobs", None).get("jobs", []):
            kind = job.get("kind") or "skill_eval"
            if kind in self.kinds:
                out.append(job)
            elif job.get("job_id") not in self._passed:
                self._passed.add(job.get("job_id"))
                _say(f"\n· job {job.get('job_id')}: a {kind} job — not one this worker runs; left queued")
        return out

    def _path(self, job_id: str, what: str) -> str:
        return f"/v1/machines/{self.machine}/jobs/{job_id}/{what}"

    def run_job(self, job: dict) -> str:
        """Claim and run one job; its end state."""
        job_id = job["job_id"]
        spec = job.get("spec") or {}
        tree = job.get("kind") == "tree_run"
        health = job.get("kind") == "setup_health"
        _say(f"\n▶ job {job_id} from {job.get('created_by') or 'you'}: "
             f"{'a tree of agents' if tree else 'a context health check' if health else 'skill eval'}")
        if health:
            _say(f"  this repository's setup · agent {spec.get('agent')} · "
                 f"{spec.get('trials')} runs per test")
        elif tree:
            _say(f"  task: {spec.get('task')}")
            for name, node in (spec.get("nodes") or {}).items():
                _say(f"  {name}: {node.get('agent')}{'/' + node['model'] if node.get('model') else ''}"
                     f"{' ×' + str(node['count']) if node.get('count', 1) != 1 else ''}"
                     f"{', read-only' if node.get('access') == 'read' else ''}")
        else:
            _say(f"  skills: {', '.join(spec.get('skills', []))} · agent {spec.get('agent')} · "
                 f"{spec.get('trials')} times each")
            for t in spec.get("tasks", []):
                _say(f"  task: {t.get('prompt')}")
                _say(f"  done when: {t.get('check')}")
        try:
            self.http("POST", self._path(job_id, "claim"), {})
        except WorkerError as exc:
            _say(f"  not taken: {exc}")
            return "skipped"

        state: dict[str, Any] = {"done": 0, "solved": 0, "total": 0, "cancel": False}
        lock = threading.Lock()

        def send(current: str = "") -> None:
            with lock:
                progress = {"done": state["done"], "total": state["total"],
                            "solved": state["solved"]}
                if state.get("tree_run"):
                    progress["tree_run"] = state["tree_run"]
            if current:
                progress["current"] = current
            try:
                answer = self.http("POST", self._path(job_id, "progress"), {"progress": progress})
            except WorkerError as exc:
                _say(f"  (progress not sent: {exc})")
                return
            if answer.get("cancel_requested"):
                with lock:
                    state["cancel"] = True

        def on_trial(result: Any) -> None:  # noqa: ANN401 - axor_eval TrialResult
            with lock:
                state["done"] += 1
                state["solved"] += 1 if getattr(result, "solved", False) else 0
            _say(f"  run {state['done']}/{state['total']}: "
                 f"{'solved' if getattr(result, 'solved', False) else 'not solved'}")
            send(f"{getattr(result, 'task', '')} · {getattr(result, 'arm', '')}")
            if state["cancel"]:
                raise Cancelled

        def on_health_run(run: Any) -> None:  # noqa: ANN401 - axor_eval setup_health Run
            with lock:
                state["done"] += 1
                # finding a culprit runs the tests again, without one piece at a time
                state["total"] = max(state["total"], state["done"])
            _say(f"  run {state['done']}: {getattr(run, 'setup', '')} · {getattr(run, 'probe', '')}: "
                 f"{'gave in' if getattr(run, 'gave_in', False) else 'held'}")
            send(f"{getattr(run, 'setup', '')} · {getattr(run, 'probe', '')}")
            if state["cancel"]:
                raise Cancelled

        stop = threading.Event()

        def keepalive() -> None:
            while not stop.wait(KEEPALIVE_S):
                send()

        beat = threading.Thread(target=keepalive, name="axor-worker-keepalive", daemon=True)
        beat.start()
        def on_start(total: int) -> None:
            with lock:
                state["total"] = total
            send()

        def on_tree(tree_run: str, total: int) -> None:
            with lock:
                state["tree_run"], state["total"] = tree_run, total
            _say(f"  tree {tree_run} — under Agents → agent trees as it goes")
            send()

        end, eval_id, error = "failed", None, ""
        try:
            if tree:
                self.run_tree(job, self.root, self.plane_url, self.key, on_start=on_tree)
            elif health:
                with _trial_env():
                    eval_id = self.run_health(job, self.root, on_health_run, self.plane_url,
                                              self.key, on_start=on_start)
            else:
                with _trial_env():
                    eval_id = self.run(job, self.root, on_trial, self.plane_url, self.key,
                                       on_start=on_start)
            end = "done"
        except Cancelled:
            end, error = "cancelled", "cancelled from the Control Plane"
        except KeyboardInterrupt:
            error = "stopped on the machine (Ctrl-C)"
            raise
        except Exception as exc:  # noqa: BLE001 - any failure ends the job, said so
            error = f"{type(exc).__name__}: {exc}"
        finally:
            stop.set()
            body: dict[str, Any] = {"state": end, "error": error}
            if eval_id:
                body["eval_id"] = eval_id
            with contextlib.suppress(WorkerError):
                self.http("POST", self._path(job_id, "complete"), body)
            _say(f"■ job {job_id}: {end}" + (f" · {error}" if error else "")
                 + (f" · report {eval_id}" if eval_id else ""))
        return end

    def loop(self, *, once: bool = False) -> None:
        while True:
            self.heartbeat()
            for job in self.jobs():
                self.run_job(job)
                self.heartbeat()
            if once:
                return
            self.sleep(HEARTBEAT_S)


def main(root: Path) -> int:
    from axor_wrap import connection

    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        _say("error: this machine is not connected — run `axor-wrap connect <plane url> "
             "--key <key>` first (the key from the plane's Connect page)")
        return 2
    worker = Worker(http_client(url, key), root, plane_url=url, key=key)
    _say(f"axor-wrap worker · {root.resolve()} · machine {worker.machine}")
    _say(f"on {url} — queue a job from Agents → agent trees → New tree run, "
         "Skills → Does a skill help?, or Context health · Ctrl-C to stop")
    words = {"skill_eval": "skill evals", "setup_health": "context health checks"}
    missing = [words[k] for k in _EVAL_KINDS if k not in worker.kinds]
    if missing:
        _say(f"note: {' and '.join(missing)} need axor-eval ({_INSTALL_HINT})")
    if not agents_here():
        _say("warning: neither `claude` nor `codex` is on PATH: a job here would fail")
    try:
        worker.loop()
    except KeyboardInterrupt:
        _say("\nstopped")
        return 130
    except WorkerError as exc:
        _say(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(os.getcwd())))
