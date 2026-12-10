"""Acceptance for tree nodes: the parent runs the node's check itself
(axor-core plan G2 + E1/E3/E7).

``accept: {command: "pytest -q"}`` on a tree node makes the kernel judge each
of that node's children after it returns:

1. the child's work is snapshotted as a git commit — :func:`snapshot` writes
   the working tree (untracked files included, .gitignore respected) through a
   temporary index, so neither the user's index nor HEAD moves;
2. the command runs in a clean, detached worktree of exactly that commit —
   never in the shared workspace the agents keep editing, and never by reading
   what the child said its run printed;
3. the output is classified with :func:`axor_wrap.agents.checks.check_of`.

The verdict, the commit and the eval's hash land in the kernel trace as
CHILD_ACCEPTED / CHILD_REJECTED.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import shlex
import shutil
import tempfile
from dataclasses import dataclass

from axor_core.contracts.acceptance import AcceptanceSpec, Observation

from axor_wrap.agents.checks import check_of

GIT_PREFIX = "git:"


class AcceptError(ValueError):
    pass


@dataclass(frozen=True)
class AcceptConfig:
    command: str
    runner: str = "parent"
    on_reject: str = "drop"
    timeout: float = 900.0


def parse_accept(raw: object, node: str) -> AcceptConfig | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"command": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("command"), str) \
            or not raw["command"].strip():
        raise AcceptError(f"node {node!r}: accept needs a command, e.g. "
                          "accept: {command: \"pytest -q\"}")
    unknown = set(raw) - {"command", "runner", "on_reject", "timeout"}
    if unknown:
        raise AcceptError(f"node {node!r}: accept has unknown keys {sorted(unknown)}")
    runner = str(raw.get("runner", "parent"))
    if runner != "parent":
        raise AcceptError(f"node {node!r}: accept runner must be 'parent' "
                          "(named sandboxes are not wired yet)")
    cfg = AcceptConfig(command=raw["command"].strip(), runner=runner,
                       on_reject=str(raw.get("on_reject", "drop")),
                       timeout=float(raw.get("timeout", 900)))
    spec_for(cfg)  # validates on_reject
    return cfg


def eval_ref(cfg: AcceptConfig) -> str:
    """Content hash of the eval: what runs and who runs it. Pinned at spawn."""
    body = f"command={cfg.command}\nrunner={cfg.runner}\ntimeout={cfg.timeout}"
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def spec_for(cfg: AcceptConfig) -> AcceptanceSpec:
    return AcceptanceSpec(kind="command", eval_ref=eval_ref(cfg), runner=cfg.runner,
                          on_reject=cfg.on_reject, command=cfg.command)


async def _git(cwd: str, *args: str, env: dict | None = None) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise AcceptError(f"git {' '.join(args)}: {err.decode(errors='replace').strip()}")
    return out.decode().strip()


async def snapshot(workspace: str) -> str:
    """The working tree as a commit, without touching the user's index or HEAD."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(tmp, "index")}
        try:
            head = await _git(workspace, "rev-parse", "HEAD")
        except AcceptError:
            head = ""
        if head:
            await _git(workspace, "read-tree", head, env=env)
        await _git(workspace, "add", "-A", env=env)
        tree = await _git(workspace, "write-tree", env=env)
        parents = ["-p", head] if head else []
        env.update(GIT_AUTHOR_NAME="axor", GIT_AUTHOR_EMAIL="axor@localhost",
                   GIT_COMMITTER_NAME="axor", GIT_COMMITTER_EMAIL="axor@localhost")
        return await _git(workspace, "commit-tree", tree, *parents,
                          "-m", "axor: child artifact", env=env)


class CommandAcceptor:
    """Runs an accept command in a clean worktree of the child's commit."""

    def __init__(self, workspace: str, timeout: float = 900.0) -> None:
        self.workspace = workspace
        self.timeout = timeout

    async def evaluate(self, spec: AcceptanceSpec, artifact_digest: str,
                       output: str) -> Observation:
        if not artifact_digest.startswith(GIT_PREFIX):
            # nothing to check out: the child produced no commit we can judge
            return Observation(passed=False, output_digest="",
                               summary="no commit to run the check on")
        sha = artifact_digest[len(GIT_PREFIX):]
        tmp = tempfile.mkdtemp(prefix="axor-accept-")
        tree = os.path.join(tmp, "tree")
        try:
            await _git(self.workspace, "worktree", "add", "--detach", tree, sha)
            proc = await asyncio.create_subprocess_exec(
                *shlex.split(spec.command), cwd=tree,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            interrupted = False
            try:
                raw, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
            except asyncio.TimeoutError:
                proc.kill()
                raw, _ = await proc.communicate()
                interrupted = True
            text = raw.decode(errors="replace")
            failed = proc.returncode != 0
            check = check_of(spec.command, text, failed=failed, interrupted=interrupted)
            passed = (not failed and not interrupted) if check is None else check["passed"]
            summary = (check or {}).get("summary") or (
                "timed out" if interrupted else f"exit {proc.returncode}")
            return Observation(
                passed=passed,
                output_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
                summary=summary)
        finally:
            try:
                await _git(self.workspace, "worktree", "remove", "--force", tree)
            except AcceptError:
                pass
            shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["AcceptConfig", "AcceptError", "CommandAcceptor", "parse_accept",
           "eval_ref", "spec_for", "snapshot", "GIT_PREFIX"]
