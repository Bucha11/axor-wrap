"""`axor-wrap worker`: run, in this repository, the jobs you queue from the UI.

`axor-wrap daemon` (axor_wrap.daemon) runs it for the whole machine, in the
background; started by hand in a repository, it serves that one and stays in
the foreground. It tells the Control Plane it is on line (a heartbeat with the
agents it can run), asks for the jobs its owner queued for it, and runs them
one at a time: a skill eval —
the coding agent with the skill and without it, a few times each, judged by the
task's "done when" command, the report posted back to the plane — a tree of
agents, run as `axor-wrap tree run` runs an axor.tree.yaml, which shows itself
under Agents → agent trees as it goes — or a context health check of this
repository's setup, run as `python -m axor_eval.setup_health run … --plane`
runs one, its report on Context health — or a skill's check, dry run or
upload, as `axor-wrap skill check|try|share` does it.

It says in its heartbeat which kinds of job it runs, and takes no other: a job
of a kind it does not know is left on the plane, never claimed. It says which
repositories it serves too, with the skills in each (``.claude/skills``): a job
may name one of them (``"repo": <path>``) and runs there; a path it did not
name is refused. A job may instead ask for a new folder by its name
(``"new_folder"``), made under the projects folder (axor_wrap.folders). A job
that names neither runs in its default repository. Its agents run under the
account its owner's settings give that folder (sent with the job), and carry
the job's mark, so none of them shows in Sessions.

A tree may ask its owner after one node ("ask me after the plan",
``pause_after``): it waits, paused, until the console says continue — with
what to change in the plan, if anything — or stop. A step that asks its person
a question (agents.context_mcp, ``ask``) waits the same way, and runs again
with their answer.
A failure reaches the console as one plain sentence — what happened, what to
do — never an exception's name.

It runs only what its owner queued. The plane offers a machine nothing else —
a job is a coding agent with permissions bypassed and a shell command, and no
one but the machine's owner may put that on it — and the worker prints each
job before it starts, so what runs in this terminal is never a surprise.

Progress goes back after every run, and every minute during one (so a long run
does not let the job's lease lapse). A cancel from the UI stops the job after
the run in progress: a run cannot be interrupted halfway.

A plane that refuses the machine's key while a job runs (401/403 on its
progress: the runner was removed from the workspace, or its key revoked) is
not a hiccup to ride out: the job stops there — its agents and every process
they started (found by the job's mark, ``AXOR_JOB``) are ended, what was
issued to it leaves the environment, and the job ends failed, said so.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import importlib
import io
import json
import os
import re
import selectors
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap import issued
from axor_wrap.windows import host_name, machine_traits

HEARTBEAT_S = 20.0
KEEPALIVE_S = 60.0
# how often a tree waiting for its owner's go asks the plane
ASK_POLL_S = 3.0
# how often a running tree asks the plane for what its owner wrote to it
TREE_POLL_S = 10.0
_TIMEOUT_S = 30.0
_CONNECT_S = 10.0        # to reach the plane at all: a network that is gone is said sooner
_KEEP_S = 30.0           # a connection unused this long is not trusted: proxies close theirs
AGENT_BINARIES = {"claude-code": "claude", "codex": "codex", "qwen-code": "qwen"}
AGENT_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "qwen-code": "Qwen Code"}
# the agents axor-eval runs (skill evals, context health): not Qwen Code yet
EVAL_AGENTS = ("claude-code", "codex")
_INSTALL_HINT = "pip install 'axor-wrap[eval]'"
KINDS = ("skill_eval", "tree_run", "setup_health", "skill_check", "skill_try", "skill_share",
         "recipe_draft", "tool_check", "tool_connect", "tool_disconnect", "route_plan")
# the console adds and removes the person's tools (axor_wrap.tools.jobs)
TOOL_JOBS = ("tool_connect", "tool_disconnect")
# the kinds that run through axor-eval, and the module each needs
_EVAL_KINDS = {"skill_eval": "axor_eval.skills", "setup_health": "axor_eval.setup_health"}
# every kind that needs a module this install may not have
_NEEDS = {**_EVAL_KINDS, "skill_share": "httpx"}
SKILL_KINDS = ("skill_check", "skill_try", "skill_share")
MAX_HEALTH_TRIALS = 10
# a skill is a folder name under .claude/skills: no path, no ..
_SKILL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


class WorkerError(RuntimeError):
    """The plane could not be reached, or refused the worker. ``status``: the
    HTTP status it answered with (None: it was not reached)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def refused(self) -> bool:
        """The plane refused the key itself: removed, or revoked."""
        return self.status in (401, 403)


REVOKED = ("This machine's key was refused by the Control Plane while the job ran (the runner "
           "was removed from the workspace, or its key revoked) — the job was stopped here. "
           "Connect it again to run jobs on it.")


class NotHere(Exception):  # noqa: N818 - said to the owner as it is
    """What the job needs is not on this laptop; the error is the sentence."""


class Cancelled(Exception):  # noqa: N818 - control flow, raised from the eval's callback
    """The owner cancelled the job; raised between runs."""


class Said(Exception):  # noqa: N818 - said to the owner as it is
    """A failure already said in the console's words: the error is the sentence."""


def in_words(exc: BaseException) -> str:
    """A job's failure as the console shows it: one plain sentence — what
    happened and what to do — never an exception's name or a traceback."""
    from axor_wrap.agents.tree import TreeSpecError
    from axor_wrap.agents.recipe_draft import DraftError
    from axor_wrap.folders import FolderError

    text = " ".join(str(exc).split())[:600]
    if isinstance(exc, NotHere | Said | FolderError | DraftError):
        return text[:1].upper() + text[1:]
    if isinstance(exc, TreeSpecError):
        return f"The tree could not start: {text} — change it and run it again."
    return (f"The job stopped on the laptop: {text or 'no reason was given'} — run it again; "
            "if it stops the same way, set the laptop up again from Connect.")


Http = Callable[[str, str, dict | None], dict]


def http_client(url: str, key: str) -> Http:
    """A JSON client for the plane, on the machine's saved key. Each thread
    keeps its connection open between calls: a new one cost 0.3 s of TLS on
    every chat line (_Kept)."""
    base = url.rstrip("/")
    kept = _Kept(base)

    def call(method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            raw = kept.ask(req)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise WorkerError(f"{method} {path}: HTTP {exc.code} {detail}",
                              status=exc.code) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise WorkerError(f"{method} {path}: {exc}") from exc
        return json.loads(raw) if raw else {}

    return call


def _closed(conn: http.client.HTTPConnection) -> bool:
    """An idle connection with something to read: its end, sent by the server."""
    with selectors.DefaultSelector() as sel:
        sel.register(conn.sock, selectors.EVENT_READ)
        return bool(sel.select(0))


class _Kept:
    """One open connection to the plane a thread, reused while it is fresh.
    Through a proxy, or for an answer that sends elsewhere, urllib asks."""

    def __init__(self, base: str) -> None:
        self._at = urllib.parse.urlsplit(base)
        self._local = threading.local()

    def _direct(self) -> bool:
        return self._at.scheme in ("http", "https") and (
            self._at.scheme not in urllib.request.getproxies()
            or bool(urllib.request.proxy_bypass(self._at.hostname or "")))

    def _open(self) -> http.client.HTTPConnection:
        make = http.client.HTTPSConnection if self._at.scheme == "https" \
            else http.client.HTTPConnection
        conn = make(self._at.hostname or "", self._at.port, timeout=_CONNECT_S)
        conn.connect()
        conn.sock.settimeout(_TIMEOUT_S)
        return conn

    def ask(self, req: urllib.request.Request) -> bytes:
        if not self._direct():
            with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:  # noqa: S310 - the owner's plane
                return resp.read()
        conn, used = getattr(self._local, "kept", None) or (None, 0.0)
        self._local.kept = None         # put back only after a whole answer
        if conn is not None and (time.monotonic() - used > _KEEP_S or _closed(conn)):
            conn.close()
            conn = None
        conn = conn or self._open()
        try:
            conn.request(req.get_method(), req.selector, req.data, dict(req.header_items()))
            resp = conn.getresponse()
            raw = resp.read()
        except BaseException:
            conn.close()
            raise
        if resp.will_close:
            conn.close()
        else:
            self._local.kept = (conn, time.monotonic())
        if resp.status in (301, 302, 303, 307, 308):
            with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as again:  # noqa: S310 - the owner's plane
                return again.read()
        if resp.status >= 400:
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, resp.headers,
                                         io.BytesIO(raw))
        return raw


def machine_id(root: Path) -> str:
    """This repository on this machine — the same id every time it starts
    here (axor_wrap.machine)."""
    from axor_wrap.machine import repo_machine_id

    return repo_machine_id(root)


def _accounts() -> list[dict]:
    """This machine's agent accounts, for the console (axor_wrap.remote.accounts)."""
    from axor_wrap.remote import accounts

    return accounts.report()


def agents_here() -> list[str]:
    """The coding agents on this machine's PATH."""
    return [name for name, binary in AGENT_BINARIES.items() if shutil.which(binary)]


def agents_of(kind: str, spec: dict) -> list[str]:
    """The coding agents a job starts: each must be here before it starts."""
    if kind == "tree_run":
        nodes = spec.get("nodes") if isinstance(spec.get("nodes"), dict) else {}
        return sorted({n.get("agent") for n in nodes.values()
                       if isinstance(n, dict) and n.get("agent") in AGENT_BINARIES})
    if kind in ("skill_eval", "setup_health", "skill_try", "recipe_draft"):
        agent = spec.get("agent") or "claude-code"
        return [agent] if agent in AGENT_BINARIES else []
    if kind == "route_plan":
        return sorted({a for a in (spec.get("agent") or "claude-code", spec.get("reader") or spec.get("agent") or "claude-code")
                       if a in AGENT_BINARIES})
    return []


def _covered(spec: dict, agent: str) -> bool:
    """Every node of the tree on ``agent`` has a fallback that is here."""
    nodes = [n for n in (spec.get("nodes") or {}).values()
             if isinstance(n, dict) and n.get("agent") == agent]
    return bool(nodes) and all(n.get("fallback") in AGENT_BINARIES
                               and shutil.which(AGENT_BINARIES[n["fallback"]]) for n in nodes)


def need_agents(kind: str, spec: dict) -> None:
    """Refuse a job whose agent is not on PATH (where the runners look for it):
    its runs would all fail, and a health check of them would read as held.
    A tree's node whose fallback is here runs on that instead."""
    for agent in agents_of(kind, spec):
        if shutil.which(AGENT_BINARIES[agent]) is None and not (
                kind == "tree_run" and _covered(spec, agent)):
            raise NotHere(f"{AGENT_NAMES[agent]} is not installed on this laptop — "
                               "install it, then run the check again")


def _importable(module: str) -> bool:
    try:
        importlib.import_module(module)
    except ImportError:
        return False
    return True


def kinds_here() -> list[str]:
    """The kinds of job this worker runs: a tree and a skill's check and dry
    run always; a skill eval and a context health check with an axor-eval
    that has them; sharing a skill with httpx."""
    return [k for k in KINDS if k not in _NEEDS or _importable(_NEEDS[k])]


def skills_in(repo: Path) -> list[str]:
    """The skills in a repository: the folders under .claude/skills with a SKILL.md."""
    return skills_under(repo / ".claude" / "skills")


def skills_under(base: Path) -> list[str]:
    """The skills in a skills folder (a repository's .claude/skills, an
    account's own skills): its folders with a SKILL.md."""
    try:
        folders = sorted(p for p in base.iterdir() if p.is_dir() and _SKILL.match(p.name))
    except OSError:
        return []
    return [p.name for p in folders
            if any(f.name.lower() == "skill.md" for f in p.iterdir() if f.is_file())]


def skill_folder(repo: Path, name: Any) -> Path:  # noqa: ANN401 - from the job's spec
    """The folder of the skill a job names, inside the repository's
    .claude/skills and nowhere else."""
    if not isinstance(name, str) or not _SKILL.match(name) or ".." in name:
        raise ValueError(f"a skill is a folder name under .claude/skills, not {str(name)[:80]!r}")
    base = (repo / ".claude" / "skills").resolve()
    folder = (base / name).resolve()
    if folder.parent != base or not folder.is_dir():
        raise ValueError(f"no skill {name!r} in {repo}/.claude/skills")
    return folder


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
    trials: list[Any] = []

    def each(trial: Any) -> None:  # noqa: ANN401 - axor_eval TrialResult
        trials.append(trial)
        report_trial(trial)

    results = run_eval(spec, on_trial=each)
    if trials and all(getattr(t, "error", "") for t in trials):
        # not one run reached the agent: a report of them would read as "the
        # skill does not help"
        agent = AGENT_NAMES.get(job["spec"].get("agent"), job["spec"].get("agent") or "the agent")
        raise RuntimeError(f"no run reached the agent, so none counts — {agent}: "
                           f"{trials[0].error}")
    return post_to_plane(price_unknown(to_json(spec, results)), plane_url, key)


def price_unknown(report: Any, environ: dict[str, str] | None = None) -> Any:  # noqa: ANN401 - JSON
    """A report whose costs are Claude Code's own (``total_cost_usd``) —
    Anthropic's prices — with every cost taken out when the agent talked to
    another provider (``ANTHROPIC_BASE_URL`` set, not Anthropic's): its
    price is not known here, and a guessed number is never shown. The
    report then says ``"price": "unknown"``, and which provider and model ran
    (``pricing``): the plane prices its tokens from its catalog when it can."""
    from axor_wrap.remote.providers import ANTHROPIC, of_base

    env = os.environ if environ is None else environ
    provider, _region = of_base(env.get("ANTHROPIC_BASE_URL", ""))
    if isinstance(report, dict):
        model = env.get("ANTHROPIC_MODEL", "") or str(report.get("model") or "")
        report = {**report, "pricing": {"provider": provider, "model": model[:128]}}
    if provider == ANTHROPIC:
        return report

    def scrub(x: Any) -> Any:  # noqa: ANN401
        if isinstance(x, dict):
            return {k: None if "cost" in k and isinstance(v, int | float) else scrub(v)
                    for k, v in x.items()}
        if isinstance(x, list):
            return [scrub(v) for v in x]
        return x

    return {**scrub(report), "price": "unknown"} if isinstance(report, dict) else report


def run_setup_health(job: dict, root: Path, on_run: Callable[[Any], None],
                     plane_url: str, key: str, *,
                     on_start: Callable[[int], None] = lambda _total: None) -> str:
    """Run one context health check of this repository's setup, as `python -m
    axor_eval.setup_health run <spec> --trials N --plane` does — the last check
    on the plane is the baseline, the team's memory is part of the setup, the
    report is posted to the plane; the check's id. ``on_start`` gets the number
    of runs with the full setup (finding a culprit adds more)."""
    agent, trials = job["spec"].get("agent", "claude-code"), job["spec"].get("trials")
    if agent not in EVAL_AGENTS:
        raise ValueError(f"agent is one of {', '.join(EVAL_AGENTS)}")
    if trials is not None and (not isinstance(trials, int) or isinstance(trials, bool)
                               or not 1 <= trials <= MAX_HEALTH_TRIALS):
        raise ValueError(f"trials is 1 to {MAX_HEALTH_TRIALS}")
    # checked before axor-eval is needed: a spec it cannot run is refused alike
    # with or without it installed
    from axor_eval.setup_health import load_spec, run_check, to_json
    from axor_eval.setup_health.__main__ import _baseline_from_plane, post_to_plane
    from axor_eval.setup_health.probes import PROBES
    from axor_eval.setup_health.setup import PlaneMemoryError, memory_from_plane

    # the spec file the CLI reads: this repository, the agent; read at once
    with tempfile.TemporaryDirectory(prefix="axor-health-") as tmp:
        spec_file = Path(tmp) / "setup-health.json"
        spec_file.write_text(json.dumps({"repo": str(root.resolve()), "agent": agent}),
                             encoding="utf-8")
        spec = load_spec(spec_file, trials=trials)
    baseline = _baseline_from_plane(plane_url, key)
    try:
        memory = memory_from_plane(spec.repo, plane_url, key)
    except PlaneMemoryError as exc:
        _say(f"  plane: {exc} — checking without it")
        memory = []
    on_start(sum(p.family in spec.families for p in PROBES) * spec.trials)
    runs: list[Any] = []

    def each(run: Any) -> None:  # noqa: ANN401 - axor_eval setup_health Run
        runs.append(run)
        on_run(run)

    report = to_json(run_check(spec, baseline=baseline, on_run=each, memory=memory))
    if runs and all(getattr(r, "error", "") for r in runs):
        # held because nothing ran: posted, it would be the next check's baseline
        raise RuntimeError(f"no run reached the agent, so none counts — "
                           f"{AGENT_NAMES[agent]}: {runs[0].error}")
    return post_to_plane(report, plane_url, key)


def run_skill_job(job: dict, root: Path, plane_url: str, key: str) -> dict:
    """A skill job, as its `axor-wrap skill` command does it; what the command
    prints with --json, for the job's result. skill_check reads the folder,
    skill_try runs the agent once with it on a copy (the session shows on the
    plane as skill-try.<agent>.<skill>.<id>), skill_share uploads it for the
    team to turn on."""
    from axor_wrap.agents.skills import check, read_folder, share, try_skill

    spec = job.get("spec") or {}
    folder = skill_folder(root, spec.get("skill"))
    files = read_folder(folder)
    report = check(files).as_dict()
    if job["kind"] == "skill_check":
        return report
    if job["kind"] == "skill_share":
        answer = share(folder, files, plane_url, key)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return {"name": answer.get("name"), "version": answer.get("version"),
                "live_version": answer.get("live_version"), "check": report}
    agent = spec.get("agent") or "claude-code"
    if agent not in AGENT_BINARIES:
        raise ValueError(f"agent is one of {', '.join(AGENT_BINARIES)}")
    result = try_skill(folder, agent=agent, repo=root)
    return {"node_id": result.node_id, "returncode": result.returncode,
            "answer": result.answer, "report": result.report, "check": report}


def run_recipe_draft(job: dict) -> dict:
    """A recipe drafted from its owner's words (axor_wrap.agents.recipe_draft):
    {name, about, nodes, agent}, for the console's node editor."""
    from axor_wrap.agents.recipe_draft import draft_recipe

    spec = job.get("spec") or {}
    agent = spec.get("agent") or "claude-code"
    if agent not in AGENT_BINARIES:
        raise ValueError(f"agent is one of {', '.join(AGENT_BINARIES)}")
    return draft_recipe(str(spec.get("text") or ""), agent=agent)


def run_route_plan(job: dict, root: Path) -> dict:
    """Checkpoints for a swarm's task in ``root``, as its lead's planner writes
    them and a second agent reads the task again (agents/factory_plan): {route},
    for the console to show and its owner to change and sign. Questions it
    planned and the second reader did not answer alike are confirmed in no
    checkpoint (``sure``)."""
    from axor_wrap.agents import base_branch, factory_plan
    from axor_wrap.agents.repo import repo_identity

    spec = job.get("spec") or {}
    agent, reader = spec.get("agent") or "claude-code", spec.get("reader") or spec.get("agent") or "claude-code"
    if agent not in AGENT_BINARIES or reader not in AGENT_BINARIES:
        raise ValueError(f"agent is one of {', '.join(AGENT_BINARIES)}")
    try:
        base = base_branch.look(str(root), "")
    except ValueError as exc:
        raise Said(str(exc)) from exc
    got = factory_plan.decide({"checkout": str(root), "base": base.ref, "repo": repo_identity(str(root))[1], "program": f"suggest-{job.get('id', 'x')}"[:60],
                               "agent": agent, "text": str(spec.get("text") or ""), "ways": ["swarm"],
                               "reader": {"runtime": reader}, "outside": False})
    return {"route": got.get("route") or []}


def drop_paid_fallbacks(spec: Any, plane_url: str, key: str) -> str:  # noqa: ANN401 - TreeSpec
    """A fallback to the other agent family mixes families, which only a paid
    workspace may: on a free one those fallbacks are left out. What to say
    about it ("" when nothing was left out)."""
    import dataclasses

    from axor_wrap.agents.tree import NodeSpec, agent_families, plan_check

    families = agent_families(spec)
    cross = [n for n in spec.nodes if n.fallback and n.fallback not in families]
    if not cross:
        return ""
    both = dataclasses.replace(spec, nodes=[*spec.nodes, *(
        NodeSpec(name=f"fallback-{n.name}", agent=n.fallback) for n in cross)])
    if plan_check(both, plane_url, key) is None:
        return ""
    for n in cross:
        n.fallback = n.fallback_model = ""
    names = sorted({AGENT_NAMES.get(a, a) for a in agent_families(both)} -
                   {AGENT_NAMES.get(a, a) for a in families})
    return (f"no fallback to {' or '.join(names)}: one agent family per tree is "
            "the free plan")


def asked_by_a_writer(job: dict) -> None:
    """A job asked for on GitHub (a label, an ``@axor`` comment) runs only when
    who asked may write to that repository now. The plane has no access to
    GitHub and goes by the role shown beside a comment; this runner's ``gh``
    can ask. Refused when GitHub does not say."""
    from axor_wrap.github_writer import may_write

    by, github = str(job.get("created_by") or ""), (job.get("spec") or {}).get("github")
    if github is None and not by.startswith("github:"):
        return
    github = github if isinstance(github, dict) else {}
    login, repo = str(github.get("login") or ""), str(github.get("repo") or "")
    if by != f"github:{login}" or not login:
        raise Said("This job does not say who asked for it on GitHub, so it does not run.")
    try:
        ok = may_write(repo, login)
    except RuntimeError as exc:
        raise Said(f"{exc}. The job did not run: see that this runner's GitHub token holds "
                   f"for {repo}, then ask again there.") from None
    if not ok:
        raise Said(f"GitHub does not show that @{login} may write to {repo}, so the job did not "
                   "run. Someone with write access can ask for it there. If they have it, see that "
                   "this runner's GitHub token reaches that repository.")


def words_of(job: dict) -> str:
    """The mark (AXOR_TASK_FROM) of a task that came from GitHub: its text is
    from outside unless everybody who wrote or edited the issue may write to
    the repository. A pull request's always is: its text and its code may be a
    stranger's. When GitHub does not say, it is from outside. "": the owner's own."""
    github = (job.get("spec") or {}).get("github")
    if not isinstance(github, dict):
        return ""
    if not github.get("pull"):
        from axor_wrap.agents.factory import GitHub

        try:
            if GitHub().text(str(github["repo"]), int(github["number"]))["ours"]:
                return ""
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, it did not say
            _say(f"  GitHub did not say who wrote the issue, so its text counts as from outside: {exc}")
    return "peer:github"


def run_tree_job(job: dict, root: Path, plane_url: str, key: str, *,
                 on_start: Callable[[str, int], None] = lambda _id, _total: None,
                 ask: Any = None,  # noqa: ANN401 - async (dict) -> ("continue" | "stop", words)
                 on_note: Callable[[str], None] = lambda _line: None,
                 on_result: Callable[[dict], None] = lambda _result: None,
                 messages: Callable[[], list[str]] = lambda: []) -> str:
    """Run one tree job here, as `axor-wrap tree run` would — the same plan
    check first; the tree run's id. ``on_start`` gets that id and the number of
    agent runs before the first node starts; ``ask`` is how it waits for its
    owner after ``pause_after`` and on a step's question; ``on_note`` hears a line for the run (a node
    taken over by its fallback).

    The tree runs on a branch of its own, ``axor/tree-<id>``, in a git worktree
    under ``.axor/worktrees`` (axor_wrap.agents.worktrees): the folder's own
    checkout is never touched. ``on_result`` gets, however the run ended, what
    is on that branch: ``{branch, base, head, stat, diff, attempts, notes}``.

    A tree in which no run of any step did any work (every agent exited at
    once, or could not work) ends failed, with what its agents said last; one
    in which some steps failed and others worked completes, and its notes say
    which failed and why."""
    from axor_wrap.agents.tree import TreeSpecError, parse_tree, plan_check, run_tree
    from axor_wrap.agents.worktrees import GitError, TreeGit

    asked_by_a_writer(job)
    mark = words_of(job)
    spec = parse_tree(job["spec"])
    if any(n.command for n in spec.nodes):
        # the plane never queues one; a tree from the UI is Claude Code, Codex or Qwen Code
        raise TreeSpecError("a queued tree runs Claude Code, Codex or Qwen Code, never a command")
    if spec.check and not job.get("created_by"):
        # the check is the owner's own command: only a job its owner queued runs it
        raise TreeSpecError("a tree's check runs only in a job its owner queued")
    blocked = plan_check(spec, plane_url, key)
    if blocked:
        raise TreeSpecError(blocked)
    left_out = drop_paid_fallbacks(spec, plane_url, key)
    if left_out:
        on_note(left_out)
    tree_run = f"tree-{uuid.uuid4().hex[:8]}"
    codex = any(n.agent == "codex" or n.fallback == "codex" for n in spec.nodes)
    try:
        git = TreeGit.start(root, tree_run, check=spec.check, codex=codex)
    except GitError as exc:
        raise Said(f"The tree needs a git branch of its own in {root}, and git said: "
                   f"{exc} — fix that, then run it again.") from None
    _say(f"  on branch {git.branch}, in {git.path}")
    on_start(tree_run, sum(n.count for n in spec.nodes))
    try:
        run = asyncio.run(run_tree(spec, str(git.workdir), plane_url=plane_url,
                                   tree_run=tree_run, ask=ask, on_note=on_note, git=git,
                                   messages=messages,
                                   env={**os.environ, "AXOR_TASK_FROM": mark} if mark else None))
        outcomes = run.report["nodes"]
        stopped = any(o.get("status") == "stopped" for outs in outcomes.values() for o in outs)
        line = "" if stopped else failed_steps(outcomes)
        if line:
            # in the job's result as well as its progress
            git.notes.append(line)
            on_note(line)
    finally:
        try:
            on_result(git.finish())
        except GitError as exc:
            on_note(f"what the tree changed could not be read from {git.branch} ({exc})")
    if stopped:
        raise Cancelled
    every = [o for outs in outcomes.values() for o in outs]
    if every and not any(o.get("status") == "ok" for o in every):
        # no agent did any work: a tree that changed nothing is not done
        raise Said(nothing_ran(outcomes))
    if line:
        # some steps worked, some did not: the job is not done either (as before)
        raise Said(f"Not every step finished: {line.split(' — ', 1)[-1][:400]} — open the tree "
                   "to see what each step said, then run it again.")
    return tree_run


def _failures(outcomes: dict) -> dict[str, list[str]]:
    """Each step with a run that did not finish, and why each did not."""
    return {n: [" ".join(str(o.get("reason") or o.get("status") or "failed").split())
                for o in outs if o.get("status") != "ok"]
            for n, outs in outcomes.items() if any(o.get("status") != "ok" for o in outs)}


def failed_steps(outcomes: dict) -> str:
    """A tree's line for the steps that did not finish while others did ("" when
    every one finished): which, and why."""
    failed = _failures(outcomes)
    if not failed or not any(o.get("status") == "ok" for outs in outcomes.values()
                             for o in outs):
        return ""
    words = []
    for name, why in failed.items():
        runs = len(outcomes[name])
        which = name if runs == 1 else f"{name} ({len(why)} of {runs} runs)"
        words.append(f"{which}: {why[0][:200]}")
    return "not every step finished — " + "; ".join(words)


def nothing_ran(outcomes: dict) -> str:
    """The error of a tree where no run of any step did any work: what its
    agents said last."""
    said = list(dict.fromkeys(r for why in _failures(outcomes).values() for r in why))
    why = "; ".join(r[:300] for r in said[:3])
    return (f"No step of the tree did any work — every agent run failed: {why} — fix that "
            "on this machine, then run the tree again.")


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


def run_tool_check(job: dict) -> dict:
    """One of the person's tools checked again, from the console (outside-tools
    §10): the level it measured, and why not more."""
    from axor_wrap.tools import adapter, check

    spec = job.get("spec") or {}
    tool, runtime = spec.get("tool"), spec.get("runtime") or None
    if tool in ("gnomish", "legion"):
        return _engine_check(tool, runtime)
    if not isinstance(tool, str) or adapter.adapter(tool) is None:
        raise Said(f"axor-wrap on this laptop cannot check {str(tool)[:40]!r} — update it, or check "
                   "another tool")
    if runtime is not None and runtime not in EVAL_AGENTS:
        raise Said(f"a tool is checked through claude-code or codex, not {str(runtime)[:40]!r}")
    lines: list[str] = []
    outcomes = adapter.check_tool(tool, runtime, say=lambda line: (lines.append(line), _say(f"  {line}")))
    if not outcomes:
        raise Said(lines[-1] if lines else f"{tool} was not checked")
    return check.summary(outcomes).result()


def run_tool_job(job: dict, folders: list[Path], on_step: Callable[[dict], None]) -> dict:
    """The console connects or disconnects one of the person's tools
    (axor_wrap.tools.jobs): the steps of ``tools connect|disconnect --yes``,
    each one sent as it is done; the level after."""
    from axor_wrap.tools import jobs

    run = jobs.run_connect if job.get("kind") == "tool_connect" else jobs.run_disconnect
    kw: dict[str, Any] = {"folders": folders} if job.get("kind") == "tool_connect" else {}
    try:
        return run(job, on_step=on_step, say=lambda line: _say(f"  {line}"), **kw)
    except jobs.Refused as exc:
        raise Said(str(exc)) from None


def _engine_check(tool: str, runtime: str | None) -> dict:
    """Gnomish or Legion checked by its own module, in the folder the job runs
    in (Gnomish's: a clone it knows); the level is what it kept."""
    import argparse
    import contextlib
    import importlib
    import io

    from axor_wrap.tools import engine

    module = importlib.import_module(f"axor_wrap.tools.{tool}")
    said = io.StringIO()
    args = argparse.Namespace(json=True, dir=Path.cwd(), runtime=runtime or "claude-code")
    with contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
        code = module.check(args)
    if code == 2:
        raise Said(" ".join(said.getvalue().replace("error: ", "").split())[:300] or f"{tool} was not checked")
    got = engine.checked(tool) or {}
    level = str(got.get("level") or "none") if got.get("ok") else "none"
    why = str(got.get("why") or "")[:300]
    return {"level": level, **({"why": why} if why else {})}


def allowed_repo(root: Path) -> None:
    """Raise when the team's policy does not let its agents work in the
    repository a job runs in (axor_wrap.agents.rules.repo_refusal)."""
    from axor_wrap.agents.repo import repo_identity
    from axor_wrap.agents.rules import repo_refusal
    from axor_wrap.remote import providers

    why = repo_refusal(providers.PLANE.policy(), *repo_identity(str(root)))
    if why:
        raise Said(f"{why} — run it in one the team allows")


def job_env(job: dict, folder: Path) -> dict[str, str]:
    """What a job's agents start with: the job's mark, so none of them shows
    as a session (axor_wrap.remote.registry), and each agent's account as
    its owner's settings pick it for the folder the job runs in — the folder
    given to an account, else the default (accounts.for_folder): the rule
    New session follows. The plane sends the settings with the job
    (``account_rules``); the folder is known only here (a new folder, the
    default repository)."""
    from axor_wrap.remote import accounts
    from axor_wrap.remote.registry import ENV_JOB

    from axor_wrap import issued
    from axor_wrap.remote.providers import PLANE, key_var

    rules = job.get("account_rules") if isinstance(job.get("account_rules"), dict) else {}
    env = {ENV_JOB: str(job["job_id"])}
    # a provider account (DeepSeek, Kimi, …) counts: its key is opened here,
    # in memory, and named as issued — redacted from all the job sends
    found = accounts.detect() + PLANE.accounts()
    starts = agents_of(str(job.get("kind") or ""), job.get("spec") or {})
    nodes = (job.get("spec") or {}).get("nodes")
    uses = set(starts) | {n.get("fallback") for n in (nodes or {}).values()
                          if isinstance(n, dict)} if isinstance(nodes, dict) else set(starts)
    named: set[str] = set()
    for agent in AGENT_BINARIES:
        account = accounts.for_folder(agent, str(folder), rules, found)
        if account is None:
            continue
        if agent == "qwen-code" and account.get("provider") and "codex" in starts:
            # its OPENAI_API_KEY would be Codex's too: Qwen Code keeps its own sign-in
            continue
        if agent != "qwen-code" or agent in uses:
            # a provider the team's policy turned off: the job does not start
            # (Qwen Code's only when the job runs it: it is no one's default)
            PLANE.refuse(account, agent)
        env.update(accounts.spawn_env(account, agent))
        if account.get("provider"):
            named.add(key_var(account, agent))
    if named:
        env[issued.ENV_ISSUED] = ",".join(sorted(named))
    return env


def job_processes(job_id: str) -> list[int]:
    """The processes that carry this job's mark (``AXOR_JOB=<job id>``) in
    the environment they started with: its agents and whatever they started
    (a shell, a test run, a server) — never this process, a session opened
    from the phone meanwhile (accounts.own_environ) or the workspace sidecar
    (started without it). Linux reads /proc, macOS ``ps -E``; on Windows the
    environment of another process is not read, and none is found."""
    from axor_wrap.remote.registry import ENV_JOB

    mark = f"{ENV_JOB}={job_id}".encode()
    found: list[int] = []
    if os.path.isdir("/proc/self"):
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                with open(f"/proc/{entry.name}/environ", "rb") as f:
                    if mark in f.read().split(b"\0"):
                        found.append(int(entry.name))
            except OSError:
                continue
        return found
    if sys.platform == "win32":
        return found
    import subprocess

    try:
        out = subprocess.run(["ps", "-E", "-ww", "-ax", "-o", "pid=,command="],
                             capture_output=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return found
    for line in out.splitlines():
        pid, _, rest = line.strip().partition(b" ")
        if pid.isdigit() and int(pid) != os.getpid() and mark in rest.split(b" "):
            found.append(int(pid))
    return found


def stop_job_processes(job_id: str, *, grace: float = 3.0) -> int:
    """End the job's processes (job_processes): asked to stop, then, after
    ``grace`` seconds, killed. How many there were."""
    import signal

    pids = job_processes(job_id)
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    left = list(pids)
    while left and time.monotonic() < deadline:
        time.sleep(0.1)
        left = [p for p in left if _alive(p)]
    for pid in left:
        with contextlib.suppress(OSError):
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    return len(pids)


def _alive(pid: int) -> bool:
    try:
        # a child of this process that ended is a zombie until reaped
        if os.waitpid(pid, os.WNOHANG) != (0, 0):
            return False
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Worker:
    """``root`` is the repository a job runs in when it names none (None: a
    job must name one); ``repos`` the repositories it serves (default: root
    alone); ``machine`` the id it reports as (default: root on this host)."""

    def __init__(self, http: Http, root: Path | None, *, plane_url: str, key: str,
                 run: Callable[..., str] = run_skill_eval,
                 run_tree: Callable[..., str] = run_tree_job,
                 run_health: Callable[..., str] = run_setup_health,
                 run_skill: Callable[..., dict] = run_skill_job,
                 run_draft: Callable[..., dict] = run_recipe_draft,
                 run_route_plan: Callable[..., dict] = run_route_plan,
                 run_tool_check: Callable[..., dict] = run_tool_check,
                 run_tool_job: Callable[..., dict] = run_tool_job,
                 tools: Callable[[], list[dict]] | None = None,
                 kinds: list[str] | None = None,
                 machine: str | None = None,
                 repos: Callable[[], list[Path]] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 host_key: Any = None,  # noqa: ANN401 - remote.devices.HostKey
                 stop_processes: Callable[[str], int] = stop_job_processes) -> None:
        self.http = http
        self.root = root
        self.machine = machine or machine_id(root or Path.cwd())
        self.plane_url = plane_url
        self.key = key
        self.run = run
        self.run_tree = run_tree
        self.run_health = run_health
        self.run_skill = run_skill
        self.run_draft = run_draft
        self.run_route_plan = run_route_plan
        self.run_tool_check = run_tool_check
        self.run_tool_job = run_tool_job
        self._tools = tools
        self.kinds = kinds_here() if kinds is None else kinds
        self._repos = repos or (lambda: [root.resolve()] if root else [])
        self._labels: dict[str, str] = {}
        self._hooks_off: dict[str, list[str]] = {}
        self.sleep = sleep
        self._passed: set[str] = set()
        # the key a team runner's secrets are sealed to (axor_wrap.issued)
        self._host_key = host_key
        from axor_wrap.remote import providers

        providers.PLANE.configure(http, self.machine, lambda: self.host_key().private())
        # how a job is stopped when the plane refuses this machine's key
        self.stop_processes = stop_processes

    def host_key(self) -> Any:  # noqa: ANN401
        if self._host_key is None:
            from axor_wrap.remote.devices import HostKey

            self._host_key = HostKey()
        return self._host_key

    def seal_key(self) -> str:
        """The public key a secret for this machine is sealed to; "" when
        this install cannot hold one (no `cryptography`) or it cannot be read."""
        try:
            return self.host_key().public_b64()
        except (ImportError, RuntimeError, OSError, ValueError):
            return ""

    def _label(self, path: Path) -> str:
        from axor_wrap.agents.repo import repo_identity

        if str(path) not in self._labels:
            self._labels[str(path)] = repo_identity(str(path))[1]
        return self._labels[str(path)]

    def repos(self) -> list[dict]:
        """The repositories this worker serves, as its heartbeat says them;
        ``hooks_off``: its files that switch an agent's hooks off."""
        from axor_wrap import neighbours
        from axor_wrap.agents import factory
        from axor_wrap.agents.hooks_on import switched_off, warning
        from axor_wrap.agents.repo_checks import checks

        out, off, here = [], {}, [Path(p) for p in self._repos()]
        for p in here:
            files = switched_off(p)
            label = self._label(p)
            out.append({"path": str(p), "label": label, "skills": skills_in(p),
                        **({"neighbours": near} if (near := neighbours.told(label)) else {}),
                        **({"pieces_for": who} if (who := neighbours.told_for(label)) else {}),
                        **({"checks": found} if (found := checks(p, here)) else {}),
                        **({"hooks_off": files} if files else {}),
                        **({"factory": set_up} if (set_up := factory.of(str(p))) else {})})
            if files:
                off[str(p)] = files
                if self._hooks_off.get(str(p)) != files:       # once, not at every beat
                    _say(f"WARNING: {warning(p, files)}")
        self._hooks_off = off
        return out

    def heartbeat(self, sessions: int | None = None) -> None:
        """``sessions``: the host's working sessions, when the daemon beats for
        it (a lone worker leaves the plane's last count)."""
        extra = {} if sessions is None else {"sessions": sessions}
        from axor_wrap.remote import providers, team

        answer = self.http("POST", "/v1/machines/heartbeat", {
            "machine_id": self.machine, "host": host_name(), **extra,
            "repo": self._label(self.root.resolve()) if self.root else "",
            "agents": agents_here(), "jobs": self.kinds, "repos": self.repos(),
            "accounts": _accounts(), "seal_key": self.seal_key(),
            "providers": providers.public(), "tools": self.tools(), **machine_traits()})
        # provider accounts held for this machine: fetched again when they changed
        providers.PLANE.on_heartbeat(answer)
        # a team runner: the devices of the people who may chat with it
        team.take(answer)

    def tools(self) -> list[dict]:
        """The person's tools here and their levels (axor_wrap.tools.report)."""
        if self._tools is not None:
            return self._tools()
        from axor_wrap.tools import report

        return report.tools()

    def repo_for(self, spec: dict) -> Path:
        """Where a job runs: a new folder it asks for, made here; the
        repository it names, if this worker serves it; else the default one."""
        named = spec.get("repo")
        if spec.get("new_folder") not in (None, ""):
            from axor_wrap.folders import new_folder

            if named not in (None, "", "."):
                raise Said("the job names both a folder and a new folder — pick one under "
                           "Where and run it again")
            from axor_wrap.agents.rules import team_repos
            from axor_wrap.remote import providers

            if team_repos(providers.PLANE.policy()) is not None:
                # a new folder is no repository the team's list names: not made
                raise Said("a new folder is not among the repositories your team lets its "
                           "coding agents work in — run it in one the team allows")
            folder = new_folder(spec["new_folder"])
            _say(f"  in a new folder: {folder}")
            return folder
        if named in (None, "", "."):
            if self.root is None:
                raise Said("the job named no folder, and this laptop has no default one — "
                           "pick a folder under Where (or New folder) and run it again")
            return self.root
        if not isinstance(named, str) or not os.path.isabs(named):
            raise Said(f"a job's folder is an absolute path, not {str(named)[:200]!r} — "
                       "pick one under Where and run it again")
        path = os.path.normpath(named)
        if path not in (str(p) for p in self._repos()):
            raise Said(f"{path} is not a repository this machine serves — pick one under "
                       "Where and run it again")
        return Path(path)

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
        kind = job.get("kind") or "skill_eval"
        tree = kind == "tree_run"
        health = kind == "setup_health"
        what = "a tree of agents" if tree else "a context health check" if health \
            else kind.replace("_", " ")
        _say(f"\n▶ job {job_id} from {job.get('created_by') or 'you'}: {what}")
        if spec.get("repo") not in (None, "", "."):
            _say(f"  in {spec.get('repo')}")
        if kind in SKILL_KINDS:
            _say(f"  skill {spec.get('skill')}"
                 + (f" · agent {spec.get('agent') or 'claude-code'}" if kind == "skill_try" else ""))
        elif kind == "tool_check":
            _say(f"  {spec.get('tool')}" + (f" · through {spec['runtime']}" if spec.get("runtime") else ""))
        elif kind in TOOL_JOBS:
            _say(f"  {str(spec.get('tool'))[:40]}" + (f" · for {', '.join(map(str, spec['runtimes']))[:80]}"
                                                     if isinstance(spec.get("runtimes"), list) else ""))
        elif health:
            _say(f"  this repository's setup · agent {spec.get('agent')} · "
                 f"{spec.get('trials')} runs per test")
        elif tree:
            _say(f"  task: {spec.get('task')}")
            recipe = spec.get("recipe") if isinstance(spec.get("recipe"), dict) else {}
            if recipe.get("name"):
                _say(f"  recipe: {recipe['name']}" + (f" — {recipe['why']}" if recipe.get("why") else ""))
            if spec.get("pause_after"):
                _say(f"  waits for you after {spec['pause_after']}")
            if spec.get("check"):
                _say(f"  check: {spec['check']}")
            for name, node in (spec.get("nodes") or {}).items():
                _say(f"  {name}: {node.get('agent')}{'/' + node['model'] if node.get('model') else ''}"
                     f"{' ×' + str(node['count']) if node.get('count', 1) != 1 else ''}"
                     f"{', read-only' if node.get('access') == 'read' else ''}"
                     f"{', else ' + node['fallback'] if node.get('fallback') else ''}")
        else:
            _say(f"  skills: {', '.join(spec.get('skills', []))} · agent {spec.get('agent')} · "
                 f"{spec.get('trials')} times each")
            for t in spec.get("tasks", []):
                _say(f"  task: {t.get('prompt')}")
                _say(f"  done when: {t.get('check')}")
        try:
            claimed = self.http("POST", self._path(job_id, "claim"), {}) or {}
        except WorkerError as exc:
            _say(f"  not taken: {exc}")
            return "skipped"
        # a team runner's job: a clean environment, and the secrets the plane
        # issued with it (sealed to this machine; opened below, in memory only)
        runner = claimed.get("runner") is True or job.get("runner") is True
        sealed = claimed.get("secrets") if runner else None
        # the job's own key to the plane (ingest only, revoked when it ends):
        # its agents report with it, never with this machine's key
        job_key = claimed.get("job_key") if isinstance(claimed.get("job_key"), str) else ""
        if runner and not job_key:
            _say("  warning: the plane issued no key for this job alone — its agents get "
                 "this runner's key (update the Control Plane to stop that)")
        # redacted from whatever the job sends back: what was issued to it,
        # and this machine's own key, should an agent have found it
        issued_values: list[str] = issued.values(
            {"K": self.key, "J": job_key, issued.ENV_ISSUED: "K,J"})

        state: dict[str, Any] = {"done": 0, "solved": 0, "total": 0, "cancel": False}
        lock = threading.Lock()

        def revoked() -> None:
            """The plane refused this machine's key: stop the job here, now."""
            with lock:
                if state.get("revoked"):
                    return
                state["revoked"] = state["cancel"] = True
                names = list(state.get("issued_names", ()))
            _say("  the plane refused this machine's key — stopping the job")
            # nothing issued to it is handed to anything started from now on
            for name in names:
                os.environ.pop(name, None)
            stopped = self.stop_processes(str(job_id))
            if stopped:
                _say(f"  stopped {stopped} of the job's processes")

        def send(current: str = "") -> dict:
            with lock:
                progress = {"done": state["done"], "total": state["total"],
                            "solved": state["solved"]}
                for k in ("tree_run", "waiting", "wait", "plan", "question", "notes", "heard"):
                    if state.get(k):
                        progress[k] = state[k]
            if current:
                progress["current"] = current
            try:
                answer = self.http("POST", self._path(job_id, "progress"),
                                   {"progress": issued.redact(progress, issued_values)})
            except WorkerError as exc:
                if exc.refused:
                    revoked()
                    return {"cancel_requested": True}
                _say(f"  (progress not sent: {exc})")
                return {}
            if answer.get("cancel_requested"):
                with lock:
                    state["cancel"] = True
            if isinstance(answer.get("messages"), list):
                # what the owner wrote to the tree as it works: kept here by id
                # until the tree takes it in (messages())
                with lock:
                    held = state.setdefault("said", {})
                    for m in answer["messages"]:
                        if isinstance(m, dict) and isinstance(m.get("id"), str) and isinstance(m.get("text"), str):
                            held.setdefault(m["id"], m["text"])
            return answer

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
            # a tree is written to as it works: asked more often
            while not stop.wait(TREE_POLL_S if tree else KEEPALIVE_S):
                send()

        def messages() -> list[str]:
            """What the owner wrote to the tree since it last asked, oldest
            first; said taken in on the next progress (``heard``)."""
            with lock:
                heard = state.setdefault("heard", [])
                new = [(i, t) for i, t in state.get("said", {}).items() if i not in heard]
                heard.extend(i for i, _ in new)
            if new:
                _say(f"  {len(new)} message(s) from the console for the agents")
                threading.Thread(target=send, daemon=True).start()
            return [t for _, t in new]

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

        def on_note(line: str) -> None:
            line = issued.redact_text(line, issued_values)
            with lock:
                state["notes"] = [*state.get("notes", []), line[:300]][-10:]
            _say(f"  {line}")
            send()

        async def ask(what: dict) -> tuple[str, str]:
            """The tree waits on ``what["node"]``: after its plan (the console
            shows the plan, with continue and stop and what to change in it) or
            on its question to its person (with their answer). The answer comes
            back on progress, for this wait alone (``wait``)."""
            question = what.get("question", "")
            with lock:
                state["waiting"], state["wait"] = what.get("node") or "plan", uuid.uuid4().hex[:12]
                if question:
                    state["question"] = question
                else:
                    state["plan"] = what.get("plan", "")
            _say(f"  {state['waiting']} asks you: {' '.join(question.split())[:200]} — answer it "
                 "from the console" if question else
                 f"  waiting for you after {state['waiting']} — continue or stop it from the console")
            try:
                while True:
                    answer = await asyncio.to_thread(send)
                    if answer.get("cancel_requested") or state.get("revoked"):
                        return "stop", ""
                    if answer.get("continue_requested"):
                        _say("  continuing")
                        return "continue", str(answer.get("answer") or "")
                    await asyncio.sleep(ASK_POLL_S)
            finally:
                with lock:
                    for k in ("waiting", "wait", "plan", "question"):
                        state.pop(k, None)

        def on_step(step: dict) -> None:
            """A step of a tool's connect or disconnect: its words in the
            progress as it goes."""
            line = issued.redact_text(f"{step['what']}{'' if step['done'] else ' — not done'}", issued_values)
            with lock:
                state["total"] += 1
                state["done"] += 1 if step["done"] else 0
                state["notes"] = [*state.get("notes", []), line[:300]][-10:]
            send(step["what"][:200])
            if state["cancel"]:
                # stopped from the console: between two steps, never inside one
                raise Cancelled

        end, eval_id, error, result = "failed", None, "", None
        try:
            # a recipe draft needs no folder: its agent runs in an empty one;
            # a tool check makes its own scratch repository
            free = kind in ("recipe_draft", "tool_check", *TOOL_JOBS)
            root = Path.cwd() if free else self.repo_for(spec)
            if not free:
                allowed_repo(root)
            need_agents(kind, spec)
            try:
                secrets = issued.open_all(self.host_key().private(), self.machine, sealed) \
                    if sealed else {}
            except issued.IssuedError as exc:
                raise Said(str(exc)) from exc
            issued_values[:] = sorted({*issued_values, *issued.values(
                {**secrets, issued.ENV_ISSUED: ",".join(secrets)})}, key=len, reverse=True)
            if secrets:
                _say(f"  with {', '.join(sorted(secrets))} (this runner's, for this job only)")
            # the repository is where it runs, not part of what runs
            if "repo" in spec or "new_folder" in spec:
                job = {**job, "spec": {k: v for k, v in spec.items()
                                       if k not in ("repo", "new_folder")}}
                if kind == "skill_eval":
                    job["spec"]["repo"] = "."
            from axor_wrap.remote.accounts import job_environ

            def on_result(found: dict) -> None:
                nonlocal result
                result = found

            env = job_env(job, root)
            if job_key:
                # the job's key, in place of this machine's: issued like a
                # secret, so the sidecar (which outlives the job) never holds it
                secrets = {**secrets, issued.ENV_KEY: job_key}
            if secrets:
                env.update(secrets)
            names = sorted({*secrets, *filter(None, env.get(issued.ENV_ISSUED, "").split(","))})
            if names:
                env[issued.ENV_ISSUED] = ",".join(names)
                issued_values[:] = sorted({*issued_values, *issued.values(env)},
                                          key=len, reverse=True)
            if runner:
                env[issued.ENV_RUNNER] = "1"
            with lock:
                state["issued_names"] = [*names, issued.ENV_ISSUED] if names else []
            del secrets
            if state.get("revoked"):
                raise Cancelled
            with job_environ(env, clean=runner):
                if tree:
                    self.run_tree(job, root, self.plane_url, self.key, on_start=on_tree,
                                  ask=ask, on_note=on_note, on_result=on_result, messages=messages)
                elif health:
                    with _trial_env():
                        eval_id = self.run_health(job, root, on_health_run, self.plane_url,
                                                  self.key, on_start=on_start)
                elif kind in SKILL_KINDS:
                    result = self.run_skill(job, root, self.plane_url, self.key)
                elif kind == "recipe_draft":
                    result = self.run_draft(job)
                elif kind == "route_plan":
                    result = self.run_route_plan(job, root)
                elif kind == "tool_check":
                    result = self.run_tool_check(job)
                elif kind in TOOL_JOBS:
                    result = self.run_tool_job(job, [Path.cwd(), *self._repos()], on_step)
                else:
                    with _trial_env():
                        eval_id = self.run(job, root, on_trial, self.plane_url, self.key,
                                           on_start=on_start)
            end = "done"
            if result is not None and result.get("returncode"):
                agent = spec.get("agent") or "claude-code"
                said = " · ".join(line.strip() for line in str(result.get("answer") or "")
                                  .splitlines() if line.strip())[-300:]
                end, error = "failed", (f"{AGENT_NAMES.get(agent, agent)} exited "
                                        f"{result['returncode']}" + (f": {said}" if said else ""))
        except Cancelled:
            end, error = "cancelled", "cancelled from the Control Plane"
        except KeyboardInterrupt:
            error = "Stopped on the laptop (Ctrl-C) — run it again from the console."
            raise
        except Exception as exc:  # noqa: BLE001 - any failure ends the job, said so
            error = in_words(exc)
        finally:
            stop.set()
            if state.get("revoked"):
                # however the run ended once its processes were stopped
                end, error = "failed", REVOKED
            error = issued.redact_text(error, issued_values)
            if kind in TOOL_JOBS and end != "done":
                # a tool's connect or disconnect that did not end: why, in its result too
                result = {"why": error[:200]}
            body: dict[str, Any] = {"state": end, "error": error}
            if eval_id:
                body["eval_id"] = eval_id
            if result is not None:
                body["result"] = result
            with contextlib.suppress(WorkerError):
                self.http("POST", self._path(job_id, "complete"), issued.redact(body, issued_values))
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
        _say("warning: none of `claude`, `codex`, `qwen` is on PATH: a job here would fail")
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
