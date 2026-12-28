"""Legion does a piece: the engine (outside-tools §11.3).

Legion hosts swarms of coding harnesses on Hugging Face Jobs. axor ships none
of its code (it has no licence) and calls only its CLI. It runs on the
person's own API keys, never the subscription, and the task with the
repository's files at the base goes to the person's own private Hugging Face
dataset: so it is refused unless ``engines.legion.on`` is set.

A piece becomes a Harbor task (``tasks/<name>/``): its words, the repository
at the base as the task's environment, the check as its test. The best trial's
final files come back over the leaf's worktree; one outside the piece's paths
fails the piece. What holds while it works: ``result``, the gate's check at
the end and nothing before.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from axor_wrap.tools import engine
from axor_wrap.tools.engine import Failed, Handle, Piece, Refused, Seen

COMMIT = "0a195b7"                    # the commit of Legion's axor was tried with
HUB = "https://huggingface.co"
HARNESSES = {"claude-code": "ANTHROPIC_API_KEY", "codex": "OPENAI_API_KEY", "pi": ""}
API_URLS = {"claude-code": "https://api.anthropic.com", "codex": "https://api.openai.com/v1"}
MAX_FILES = 9 * 1024 * 1024           # the repository at the base, packed: one plain file of the Hub's
ENDED = ("done", "finished", "stopped", "removed", "failed", "error", "errored", "dead", "succeeded")
IMAGE = "python:3.12-slim"
_NAME = re.compile(r"[^a-z0-9-]+")


def binary() -> str | None:
    return shutil.which("legion")


def _run(argv: list[str], *, cwd: str | Path | None = None, timeout: float = 120,
         env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess:
    from axor_wrap.windows import cli_argv

    try:
        return subprocess.run(cli_argv(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False,
                              stdin=subprocess.DEVNULL, env=dict(env) if env is not None else None)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def commit() -> str:
    """The commit Legion was installed from, as its own interpreter's metadata says."""
    exe = binary()
    return commit_of(exe) if exe else ""


def commit_of(exe: str) -> str:
    """The commit the ``legion`` at ``exe`` was installed from."""
    try:
        first = Path(exe).read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return ""
    # a script names its interpreter; pip's launcher on Windows (legion.exe) sits beside it
    beside = Path(exe).with_name("python.exe")
    python = first[2:].strip().split()[0] if first.startswith("#!") else str(beside) if beside.is_file() else sys.executable
    got = _run([python, "-I", "-c", "import importlib.metadata as m; print(m.distribution('legion').read_text('direct_url.json') or '')"])
    try:
        return str(json.loads(got.stdout).get("vcs_info", {}).get("commit_id") or "")
    except (ValueError, AttributeError):
        return ""


def hf(method: str, path: str, body: bytes | None = None, *, kind: str = "application/json") -> Any:  # noqa: ANN401
    """The Hub's API, with the person's own HF_TOKEN; None when it said no."""
    token = os.environ.get("HF_TOKEN", "")
    req = urllib.request.Request(f"{HUB}{path}", data=body, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": kind,
                                          "User-Agent": "axor-wrap"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - the Hub, by its https URL
            return json.loads(r.read() or b"null")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def stop(swarm: str, at: Path) -> None:
    """End the swarm and its local controller (a local run ends on --delete only)."""
    if exe := binary():
        _run([exe, "stop", swarm, "--interrupt", "--final", "--delete", "--yes", "--reason", "axor stop"], cwd=at, timeout=300)


class Legion:
    name = "legion"
    paid = "api"                      # the person's own API keys
    level = "result"

    def __init__(self, conf: Mapping[str, Any], checkout: Path) -> None:
        self.conf, self.checkout = conf, Path(checkout)
        self.harness = str(conf.get("harness") or "claude-code")
        self.level = engine.measured(self.name, "result", COMMIT)

    def _key(self) -> str:
        inference = self.conf.get("inference")
        if isinstance(inference, Mapping) and inference.get("api_key_env"):
            return str(inference["api_key_env"])
        return HARNESSES.get(self.harness, "")

    def ready(self, checkout: Path) -> str | None:
        if self.conf.get("on") is not True:
            return "it is not turned on in the factory settings"
        if not binary():
            return "legion is not on PATH"
        if not commit().startswith(COMMIT) and not (engine.checked(self.name) or {}).get("ok"):
            return f"legion is not at the commit {COMMIT} axor was tried with, and no `axor-wrap tools check legion` passed"
        if self.harness not in HARNESSES:
            return f"its harness is one of {', '.join(HARNESSES)}"
        if not self.conf.get("model"):
            return "the settings name no model for it"
        if not os.environ.get("HF_TOKEN"):
            return "HF_TOKEN is not set: Legion and its dataset need the person's own"
        if (key := self._key()) and not os.environ.get(key):
            return f"{key} is not set: Legion runs {self.harness} on the person's own API key"
        dataset = str(self.conf.get("dataset") or "")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", dataset):
            return "the settings name no dataset (owner/name) for its tasks"
        info, me = hf("GET", f"/api/datasets/{dataset}"), hf("GET", "/api/whoami-v2")
        if not isinstance(info, dict):
            return f"the dataset {dataset} is not there, or HF_TOKEN may not read it"
        if info.get("private") is not True:
            return f"the dataset {dataset} is public: the repository's files would be anyone's"
        owners = {str((me or {}).get("name") or "")} | {str(o.get("name")) for o in (me or {}).get("orgs") or [] if isinstance(o, dict)}
        if dataset.split("/")[0] not in owners - {""}:
            return f"the dataset {dataset} is not the person's own (HF_TOKEN is {(me or {}).get('name') or 'nobody'}'s)"
        return None

    # ── a run ──

    def start(self, piece: Piece, worktree: Path, env: Mapping[str, str]) -> Handle:
        at = engine.home_of(piece.task)
        at.mkdir(parents=True, exist_ok=True, mode=0o700)
        swarm = _NAME.sub("-", piece.task.lower()).strip("-")[:60]
        h = Handle(self.name, piece, str(worktree), str(at), {"log": str(at / "legion.log"), "swarm": swarm, "ended": False},
                   env=dict(env))
        files = task_files(piece, worktree, image=str(self.conf.get("image") or IMAGE))
        revision = self._push(swarm, files)
        spec = self.spec(swarm, piece, revision)
        (at / "spec.yaml").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")   # JSON is YAML too
        h.proc = engine.group([binary() or "legion", "launch", str(at / "spec.yaml")], cwd=at, env=env, out=Path(h.data["log"]))
        h.save()
        return h

    def spec(self, swarm: str, piece: Piece, revision: str) -> dict[str, Any]:
        inference = self.conf.get("inference")
        if isinstance(inference, str) and inference:
            inference = {"urls": [inference], **({"api_key_env": k} if (k := self._key()) else {})}
        elif not isinstance(inference, Mapping):
            inference = {"urls": [API_URLS[self.harness]], "api_key_env": self._key()} if self.harness in API_URLS else {}
        return {"name": swarm, "model": str(self.conf.get("model")), "harness": self.harness, "inference": dict(inference),
                "task": {"repo": str(self.conf["dataset"]), "revision": revision, "selector": swarm},
                "agents": {"count": max(1, piece.agents)},
                "environment": {"backend": str(self.conf.get("backend") or "hf-sandbox")},
                "limits": {"run_timeout_seconds": 60 * max(1, piece.minutes)},
                "stop_on_success": True}

    def _push(self, swarm: str, files: dict[str, bytes]) -> str:
        """The task as one commit of the person's dataset; its sha."""
        lines = [json.dumps({"key": "header", "value": {"summary": f"axor: the task {swarm}", "description": ""}})]
        lines += [json.dumps({"key": "file", "value": {"path": f"tasks/{swarm}/{p}", "encoding": "base64",
                                                        "content": base64.b64encode(data).decode()}}) for p, data in files.items()]
        got = hf("POST", f"/api/datasets/{self.conf['dataset']}/commit/main", ("\n".join(lines) + "\n").encode(),
                 kind="application/x-ndjson")
        sha = str((got or {}).get("commitOid") or "") if isinstance(got, dict) else ""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Refused(f"the task could not be put in the dataset {self.conf['dataset']}")
        return sha

    def _status(self, h: Handle) -> dict[str, Any]:
        got = _run([binary() or "legion", "status", h.data["swarm"], "--json"], cwd=h.home, timeout=120)
        try:
            doc = json.loads(got.stdout)
        except ValueError:
            return {}
        return doc if isinstance(doc, dict) else {}

    def _run_dir(self, h: Handle) -> Path | None:
        found = sorted(Path(h.home, ".legion").glob(f"{h.data['swarm']}-*/run.json"))
        return found[-1].parent if found else None

    def poll(self, h: Handle) -> Seen:
        log = Path(h.data["log"])
        if h.proc is not None and (code := h.proc.poll()) is None:
            return Seen("working", log=engine.tail(log))
        if h.proc is not None and code and not h.data.get("launched"):
            return Seen("failed", log=engine.tail(log), why="legion launch failed: " + " ".join(engine.tail(log).split())[-500:],
                        final=True)
        h.data["launched"] = True
        if (run := self._run_dir(h)) is not None:
            return self._ended(h, run)
        if h.data.get("ended"):
            return Seen("working", log=engine.tail(log), why="its run is being written")
        status = self._status(h)
        inner = status.get("status") if isinstance(status.get("status"), dict) else {}
        states: dict[str, int] = {}
        for t in (inner.get("types") or {}).values():
            for k, v in ((t or {}).get("agents_by_state") or {}).items() if isinstance(t, dict) else ():
                states[str(k)] = states.get(str(k), 0) + (int(v) if isinstance(v, int) else 0)
        over = inner.get("success") is True or (states and not any(n for k, n in states.items() if k not in ENDED))
        if over:
            h.data["ended"] = True
            h.save()
            stop(h.data["swarm"], Path(h.home))
            if (run := self._run_dir(h)) is not None:
                return self._ended(h, run)
        return Seen("working", log=engine.tail(log))

    def _results(self, run: Path) -> dict[str, Any]:
        got = _run([binary() or "legion", "results", str(run)], cwd=run.parent.parent, timeout=300)
        try:
            doc = json.loads(got.stdout)
        except ValueError:
            return {}
        return doc if isinstance(doc, dict) else {}

    def _ended(self, h: Handle, run: Path) -> Seen:
        results = self._results(run)
        trials = [t for a in results.get("agents") or [] if isinstance(a, dict) for t in a.get("trials") or [] if isinstance(t, dict)]
        tokens = sum(int((t.get("tokens") or {}).get(k) or 0) for t in trials for k in ("input", "output", "cache_write"))
        best = max(trials, key=lambda t: float(t.get("reward") or 0.0), default=None)
        if best is None or float(best.get("reward") or 0.0) <= 0:
            return Seen("failed", tokens=tokens, why=f"no trial of Legion's passed the check ({results.get('outcome') or 'no outcome'})",
                        final=True)
        h.data["best"] = str(best.get("result_path") or "")
        h.save()
        return Seen("done", tokens=tokens, why=f"Legion's best trial has the reward {best.get('reward')}: paid by API key")

    def answer(self, h: Handle, ask: str, text: str) -> None:
        """Legion has no way to ask a person: nothing to answer."""

    def again(self, h: Handle) -> None:
        """Legion is never held for a quota of axor's: nothing to try again."""

    def cancel(self, h: Handle) -> None:
        stop(h.data["swarm"], Path(h.home))
        engine.end_group(h.proc)

    def finish(self, h: Handle, worktree: Path) -> str:
        """The best trial's files over the worktree, only within the piece's paths."""
        best = Path(h.data.get("best") or "")
        trial = best.parent if best.suffix else best
        app = next((p for p in (trial / "artifacts" / "app", trial / "artifacts") if p.is_dir()), None)
        if app is None:
            raise Failed(f"Legion's best trial left no files to take (looked in {trial / 'artifacts'})")
        made = {p.relative_to(app).as_posix(): p for p in app.rglob("*") if p.is_file() and ".git" not in p.relative_to(app).parts}
        from axor_wrap.agents.swarm_run import git_in

        held = [f for f in git_in(worktree, "ls-files", "-z").stdout.split("\0") if f]
        # a checkout that git gives CRLF (core.autocrlf) holds what a trial, made on Linux, has with LF
        crlf = git_in(worktree, "config", "--get", "core.autocrlf").stdout.strip().lower() in ("true", "input")
        changed = [f for f, p in made.items() if not (worktree / f).is_file() or not _same((worktree / f).read_bytes(), p.read_bytes(), crlf)]
        gone = [f for f in held if f not in made]
        if outside := engine.outside_paths(changed + gone, h.piece.paths):
            raise Failed(f"Legion's trial changed files outside the piece's paths: {', '.join(outside[:12])}")
        for f in changed:
            (worktree / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(made[f], worktree / f)
        for f in gone:
            (worktree / f).unlink(missing_ok=True)
        return engine.commit_all(worktree, h.piece, "Legion")


def _same(here: bytes, there: bytes, crlf: bool) -> bool:
    """The same file as git keeps it: with ``crlf``, as it adds a text file (CRLF as LF)."""
    if here == there:
        return True
    return crlf and b"\0" not in here[:8000] and here.replace(b"\r\n", b"\n") == there.replace(b"\r\n", b"\n")


def task_files(piece: Piece, worktree: Path, *, image: str = IMAGE) -> dict[str, bytes]:
    """The piece as a Harbor task: its words, the repository at the base, its check as the test."""
    from axor_wrap.agents.swarm_run import git_in

    packed = git_in(worktree, "archive", "--format=tar.gz", piece.base, text=False).stdout
    if not packed:
        raise Refused("the repository at the base could not be packed")
    if len(packed) > MAX_FILES:
        raise Refused(f"the repository at the base is {len(packed) // 1_000_000} MB packed: too large for one task file")
    check = piece.check or "true"
    test = "\n".join(["#!/bin/sh", "mkdir -p /logs/verifier", "cd /app || exit 1",
                      f"if sh -c {shlex.quote(check)}; then echo 1 > /logs/verifier/reward.txt; "
                      "else echo 0 > /logs/verifier/reward.txt; fi", ""])
    toml = "\n".join(['artifacts = ["/app"]', "", "[agent]", f"timeout_sec = {60 * max(1, piece.minutes)}", "",
                      "[verifier]", "timeout_sec = 1800", "", "[environment]", "build_timeout_sec = 1200", ""])
    instruction = "\n".join([
        f"# {piece.name}", "", piece.does.strip(), "",
        "The repository is in /app. Only these files may change:", *(f"- {p}" for p in piece.paths), "",
        "Any other file changed, added or removed fails the whole piece, tests included.",
        *([f"The check `{piece.check}` must pass in /app at the end."] if piece.check else []), ""])
    dockerfile = "\n".join([f"FROM {image}", "RUN command -v git >/dev/null 2>&1 || (apt-get update && apt-get install -y "
                            "--no-install-recommends git && rm -rf /var/lib/apt/lists/*)",
                            "ADD app.tar.gz /app/", "WORKDIR /app", ""])
    return {"instruction.md": instruction.encode(), "task.toml": toml.encode(), "tests/test.sh": test.encode(),
            "environment/Dockerfile": dockerfile.encode(), "environment/app.tar.gz": packed}


# ── tools check legion (§10): only that it starts ──

def check(args: Any) -> int:  # noqa: ANN401
    exe = binary()
    if not exe:
        print("error: legion is not on PATH", file=sys.stderr)
        return 2
    at = commit()
    with tempfile.TemporaryDirectory(prefix="axor-check-") as tmp:
        spec = {"name": "axor-check", "model": "check", "harness": "claude-code",
                "inference": {"urls": [API_URLS["claude-code"]], "api_key_env": "ANTHROPIC_API_KEY"},
                "task": {"repo": "axor/check", "revision": "0" * 40, "selector": "axor-check"},
                "agents": {"count": 1}, "environment": {"backend": "hf-sandbox"}, "limits": {"run_timeout_seconds": 60}}
        (Path(tmp) / "spec.yaml").write_text(json.dumps(spec), encoding="utf-8")
        got = _run([exe, "launch", str(Path(tmp) / "spec.yaml"), "--dry-run", "--json"], cwd=tmp, timeout=300)
    ok = got.returncode == 0
    why = "it starts; what it makes is checked at the end only" if ok else \
        f"legion launch --dry-run failed: {' '.join((got.stdout + got.stderr).split())[-300:]}"
    engine.record_check("legion", ok=ok, level="result", version=at[:7] or COMMIT, why=why)
    if getattr(args, "json", False):
        print(json.dumps({"tool": "legion", "commit": at, "ok": ok, "level": "result" if ok else "none", "why": why}))
    else:
        print(f"legion {at[:7] or '(commit unknown)'}: {'passed' if ok else 'failed'}, level {'result' if ok else 'none'}: {why}")
    return 0 if ok else 1


# ── tools connect|disconnect legion: an engine, on the person's word ──

WORDS = ("Legion runs on your own API keys, not your subscription; the task and the repository's files at the base "
         "go to your own private Hugging Face dataset; axor has no licence to Legion's code and calls only its CLI; "
         "and Legion changes without warning.")


def connect(args: Any) -> int:  # noqa: ANN401
    """``axor-wrap tools connect legion``: asked after its words (``--yes``: taken as read)."""
    from axor_wrap.tools.adapter import asker
    from axor_wrap.tools.steps import StepFailed, Steps

    try:
        return connect_run(Steps(asker(bool(getattr(args, "yes", False)))), read_words=False)
    except StepFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code


def disconnect(args: Any) -> int:  # noqa: ANN401
    from axor_wrap.tools.adapter import asker
    from axor_wrap.tools.steps import Steps

    return disconnect_run(Steps(asker(bool(getattr(args, "yes", False)))))


def connect_run(run: Any, *, read_words: bool) -> int:  # noqa: ANN401 - axor_wrap.tools.steps.Steps
    """Legion connected as an engine, then its check: 0 when it passed.
    ``read_words``: the person read :data:`WORDS` (the console's settings
    page shows them); else they are said and asked here. Nothing of
    Legion's changes: it does a piece only where ``engines.legion.on`` is set."""
    import argparse
    import contextlib
    import io

    from axor_wrap.tools import state
    from axor_wrap.tools.steps import StepFailed

    if not binary():
        raise StepFailed("legion is not on PATH", code=2)
    if not read_words:
        run.say(WORDS)
        if not run.ask("Connect Legion as an engine, as these words say?"):
            run.not_done("Legion: not connected")
            return 1
    state.change("legion", lambda e: e.update(engine=True))
    run.done("Legion: connected as an engine — it does a piece only where the settings turn engines.legion on")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = check(argparse.Namespace(json=True))
    got = engine.checked("legion") or {}
    run.step(f"Legion's check: {'passed' if code == 0 else 'failed'} — {got.get('why') or 'no word from it'}",
             code == 0)
    return code


def disconnect_run(run: Any) -> int:  # noqa: ANN401
    from axor_wrap.tools import state

    state.change("legion", lambda e: e.update(engine=False))
    run.done("Legion: no longer connected as an engine (engines.legion in the settings is the console's)")
    return 0
