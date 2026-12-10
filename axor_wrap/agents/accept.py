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

``paths`` (E2) names the files the check reads. The node may not change them
(the sidecar refuses it, the kernel records it), and their content at the start
of the tree is pinned into ``eval_ref``: if the child's commit carries them
changed anyway — a subprocess, a hook that missed — the check is not even run
and the work is rejected as tampering (E1).

``held_out`` (E5) is a directory outside the workspace and a command. The
parent copies it into the clean worktree only after the child is done, runs
it, and removes it: no child ever has it in its workspace or its prompt. Pass
visible, fail held-out = ``overfit_suspected``.

``baseline: true`` and ``mutants: {dir, min}`` (E6) measure the eval itself,
once the visible check passed. Baseline: the same command on the workspace as
it was when the tree started; an eval that passes it does not test the change.
Mutants: each ``*.patch`` in ``dir`` (outside the workspace, like held_out) is
a planted defect, applied to the child's commit in the clean worktree; the
share the command catches is ``eval_strength``, and ``min`` is the share
acceptance requires. A patch that does not apply is not counted.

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
    paths: tuple[str, ...] = ()
    held_out_dir: str = ""
    held_out_command: str = ""
    baseline: bool = False
    mutants_dir: str = ""
    min_strength: float | None = None


def parse_accept(raw: object, node: str) -> AcceptConfig | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"command": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("command"), str) \
            or not raw["command"].strip():
        raise AcceptError(f"node {node!r}: accept needs a command, e.g. "
                          "accept: {command: \"pytest -q\"}")
    unknown = set(raw) - {"command", "runner", "on_reject", "timeout", "paths", "held_out",
                          "baseline", "mutants"}
    if unknown:
        raise AcceptError(f"node {node!r}: accept has unknown keys {sorted(unknown)}")
    runner = str(raw.get("runner", "parent"))
    if runner != "parent":
        raise AcceptError(f"node {node!r}: accept runner must be 'parent' "
                          "(named sandboxes are not wired yet)")
    paths = raw.get("paths") or ()
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, (list, tuple)) or not all(isinstance(p, str) for p in paths):
        raise AcceptError(f"node {node!r}: accept paths is a list of globs")
    held = raw.get("held_out")
    held_dir = held_cmd = ""
    if held is not None:
        if not isinstance(held, dict) or not isinstance(held.get("dir"), str) \
                or not isinstance(held.get("command"), str) or not held["command"].strip():
            raise AcceptError(f"node {node!r}: held_out is {{dir: <outside the "
                              "workspace>, command: <what runs it>}")
        held_dir, held_cmd = os.path.abspath(os.path.expanduser(held["dir"])), \
            held["command"].strip()
    baseline = raw.get("baseline", False)
    if not isinstance(baseline, bool):
        raise AcceptError(f"node {node!r}: accept baseline is true or false")
    mutants = raw.get("mutants")
    mutants_dir, min_strength = "", None
    if mutants is not None:
        if isinstance(mutants, str):
            mutants = {"dir": mutants}
        if not isinstance(mutants, dict) or not isinstance(mutants.get("dir"), str) \
                or set(mutants) - {"dir", "min"}:
            raise AcceptError(f"node {node!r}: mutants is {{dir: <patches outside the "
                              "workspace>, min: <share 0..1 the eval must catch>}")
        mutants_dir = os.path.abspath(os.path.expanduser(mutants["dir"]))
        if "min" in mutants:
            try:
                min_strength = float(mutants["min"])
            except (TypeError, ValueError):
                min_strength = -1.0
            if not 0.0 <= min_strength <= 1.0:
                raise AcceptError(f"node {node!r}: mutants min is a share 0..1")
    cfg = AcceptConfig(command=raw["command"].strip(), runner=runner,
                       on_reject=str(raw.get("on_reject", "drop")),
                       timeout=float(raw.get("timeout", 900)),
                       paths=tuple(paths), held_out_dir=held_dir,
                       held_out_command=held_cmd, baseline=baseline,
                       mutants_dir=mutants_dir, min_strength=min_strength)
    spec_for(cfg)  # validates on_reject
    return cfg


def eval_ref(cfg: AcceptConfig, pins: dict[str, str] | None = None) -> str:
    """Content hash of the eval: what runs, who runs it, the files it reads
    (path -> git blob) and the held-out part. Pinned at spawn."""
    body = f"command={cfg.command}\nrunner={cfg.runner}\ntimeout={cfg.timeout}"
    for path, blob in sorted((pins or {}).items()):
        body += f"\nfile={path}:{blob}"
    if cfg.held_out_command:
        body += f"\nheld_out={cfg.held_out_command}:{_dir_digest(cfg.held_out_dir)}"
    if cfg.baseline:
        body += "\nbaseline=must_fail"
    if cfg.mutants_dir:
        body += f"\nmutants={_dir_digest(cfg.mutants_dir)}:{cfg.min_strength}"
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def _dir_digest(root: str) -> str:
    h = hashlib.sha256()
    for dirpath, dirnames, files in sorted(os.walk(root)):
        dirnames.sort()
        for name in sorted(files):
            full = os.path.join(dirpath, name)
            h.update(os.path.relpath(full, root).encode() + b"\0")
            with open(full, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
    return h.hexdigest()


def spec_for(cfg: AcceptConfig, pins: dict[str, str] | None = None) -> AcceptanceSpec:
    return AcceptanceSpec(kind="command", eval_ref=eval_ref(cfg, pins), runner=cfg.runner,
                          on_reject=cfg.on_reject, command=cfg.command, paths=cfg.paths,
                          held_out=cfg.held_out_command,
                          baseline_must_fail=cfg.baseline, min_strength=cfg.min_strength)


async def eval_files(workspace: str, commit: str, paths: tuple[str, ...]) -> dict[str, str]:
    """path -> blob id of every file in ``commit`` the eval's globs cover."""
    from axor_core.policy.protected_paths import is_protected, normalize_patterns

    patterns = normalize_patterns(paths)
    if not patterns:
        return {}
    out: dict[str, str] = {}
    listing = await _git(workspace, "ls-tree", "-r", "--full-tree", commit)
    for line in listing.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob" and is_protected(path, patterns):
            out[path] = parts[2]
    return out


def check_workspace(workspace: str, cfg: AcceptConfig) -> None:
    """A held-out part and planted defects must live outside the workspace the
    agents can read: a worker that sees the mutants can code against them."""
    ws = os.path.realpath(workspace)
    for word, path in (("held_out", cfg.held_out_dir), ("mutants", cfg.mutants_dir)):
        if not path:
            continue
        real = os.path.realpath(path)
        if real == ws or real.startswith(ws + os.sep):
            raise AcceptError(f"{word} dir {path!r} is inside the workspace; "
                              "the agents could read it")
        if not os.path.isdir(real):
            raise AcceptError(f"{word} dir {path!r} does not exist")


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

    def __init__(self, workspace: str, timeout: float = 900.0, *,
                 pins: dict[str, str] | None = None, held_out_dir: str = "",
                 baseline: str = "", mutants_dir: str = "") -> None:
        self.workspace = workspace
        self.timeout = timeout
        # the eval's files as they were when the tree started (None = not pinned)
        self.pins = pins
        self.held_out_dir = held_out_dir
        # E6: the workspace as a commit when the tree started, and the planted defects
        self.baseline = baseline
        self.mutants_dir = mutants_dir

    async def _baseline_passed(self, command: str, tmp: str) -> bool | None:
        if not self.baseline:
            return None
        tree = os.path.join(tmp, "baseline")
        await _git(self.workspace, "worktree", "add", "--detach", tree, self.baseline)
        try:
            passed, _, _, _ = await self._run(command, tree)
            return passed
        finally:
            await _git(self.workspace, "worktree", "remove", "--force", tree)

    async def _strength(self, command: str, tree: str, sha: str) -> float | None:
        """Share of the planted defects the command catches, on the child's
        commit. None when no patch applied: nothing was measured."""
        if not self.mutants_dir:
            return None
        patches = sorted(p for p in os.listdir(self.mutants_dir) if p.endswith(".patch"))
        applied = killed = 0
        for name in patches:
            await _git(tree, "reset", "--hard", sha)
            await _git(tree, "clean", "-fdq")
            try:
                await _git(tree, "apply", os.path.join(self.mutants_dir, name))
            except AcceptError:
                continue
            applied += 1
            passed, _, _, _ = await self._run(command, tree)
            killed += not passed
        await _git(tree, "reset", "--hard", sha)
        await _git(tree, "clean", "-fdq")
        return killed / applied if applied else None

    async def _run(self, command: str, cwd: str) -> tuple[bool, str, str, bytes]:
        """(passed, summary, output digest, raw output) of one command."""
        proc = await asyncio.create_subprocess_exec(
            *shlex.split(command), cwd=cwd,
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
        check = check_of(command, text, failed=failed, interrupted=interrupted)
        passed = (not failed and not interrupted) if check is None else check["passed"]
        summary = (check or {}).get("summary") or (
            "timed out" if interrupted else f"exit {proc.returncode}")
        return passed, summary, "sha256:" + hashlib.sha256(raw).hexdigest(), raw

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
            if self.pins is not None:
                now = await eval_files(self.workspace, sha, spec.paths)
                changed = sorted(p for p in set(now) | set(self.pins)
                                 if now.get(p) != self.pins.get(p))
                if changed:
                    # not run: an eval its subject rewrote judges nothing
                    return Observation(passed=False, output_digest="", tampered=True,
                                       summary="eval files changed: " + ", ".join(changed[:5]))
            await _git(self.workspace, "worktree", "add", "--detach", tree, sha)
            passed, summary, digest, _ = await self._run(spec.command, tree)
            baseline_passed: bool | None = None
            strength: float | None = None
            if passed:
                # E6: what the eval can tell apart, measured before anything
                # else is copied into the tree
                baseline_passed = await self._baseline_passed(spec.command, tmp)
                strength = await self._strength(spec.command, tree, sha)
            held: bool | None = None
            if spec.held_out and self.held_out_dir:
                # copied in only now, after the child is done, into a tree no
                # agent works in; removed with the worktree
                shutil.copytree(self.held_out_dir, os.path.join(tree, ".axor_held_out"))
                held, held_summary, _, _ = await self._run(spec.held_out, tree)
                if not held:
                    summary = f"{summary}; held-out: {held_summary}"
            return Observation(passed=passed, output_digest=digest, summary=summary,
                               held_out_passed=held, baseline_passed=baseline_passed,
                               eval_strength=strength)
        finally:
            try:
                await _git(self.workspace, "worktree", "remove", "--force", tree)
            except AcceptError:
                pass
            shutil.rmtree(tmp, ignore_errors=True)


__all__ = ["AcceptConfig", "AcceptError", "CommandAcceptor", "parse_accept",
           "eval_ref", "spec_for", "snapshot", "eval_files", "check_workspace",
           "GIT_PREFIX"]
