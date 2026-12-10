"""A gate runner over git: its own clone, a clean worktree per commit, its own
key (axor-core ``GateRunner`` protocol).

World checks a route may name:

``tests_pass``    {command?, test?, not_weakened? = true} — the command passes at
                  the head commit; by default ``tests_not_weakened`` against base
                  rides along (no test removed, skipped or with fewer asserts, no
                  selection loosened in config).
``fails_at_base`` {test, reason_class?} — the named test exists at head, and run
                  against the BASE tree it fails, for the reason class asked
                  (``assertion``: an assertion failure, not an import or
                  collection error). Verifies the output the test was named by.
``file_exists``   {path}
``commit_on``     {branch} — the commit is on the remote branch.

``"$out.<name>"`` in args is the value the node reported for output ``name``;
when the check that names it passes, the output is verified and the signed
record carries it.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import tempfile
from collections.abc import Mapping
from typing import Any

from axor_core.contracts.route import Gate, GateResult
from axor_core.node.route import sign_result

from axor_wrap.agents.accept import AcceptError, _git
from axor_wrap.agents.checks import check_of
from axor_wrap.gate.weakened import is_selection_config, is_test_file, weakened

_OUT = "$out."


def _substitute(args: Any, reported: Mapping[str, str], names: set[str]) -> Any:
    if isinstance(args, str) and args.startswith(_OUT):
        name = args[len(_OUT):]
        names.add(name)
        return reported.get(name, "")
    if isinstance(args, dict):
        return {k: _substitute(v, reported, names) for k, v in args.items()}
    if isinstance(args, list):
        return [_substitute(v, reported, names) for v in args]
    return args


class GitGateRunner:
    def __init__(self, clone: str, signer: Any, runner_id: str, *, remote: str = "origin",
                 test_command: str = "python -m pytest -q", timeout: float = 900.0) -> None:
        self.clone = clone
        self.signer = signer
        self.runner_id = runner_id
        self.remote = remote
        self.test_command = test_command
        self.timeout = timeout

    # ── git helpers ──────────────────────────────────────────────────────────

    async def _have(self, sha: str) -> bool:
        try:
            await _git(self.clone, "cat-file", "-e", f"{sha}^{{commit}}")
            return True
        except AcceptError:
            return False

    async def _fetch(self, sha: str) -> str | None:
        """The commit, from the repository — never from a node's workspace."""
        if await self._have(sha):
            return None
        try:
            await _git(self.clone, "fetch", "-q", self.remote, sha)
        except AcceptError as exc:
            return f"cannot fetch {sha} from {self.remote}: {exc}"
        return None if await self._have(sha) else f"{sha} is not in {self.remote}"

    async def _files(self, sha: str, keep) -> dict[str, str]:
        out: dict[str, str] = {}
        names = await _git(self.clone, "ls-tree", "-r", "--name-only", sha)
        for path in names.splitlines():
            if keep(path):
                try:
                    out[path] = await _git(self.clone, "show", f"{sha}:{path}")
                except AcceptError:
                    pass
        return out

    async def _run(self, command: str, cwd: str) -> tuple[bool, str]:
        proc = await asyncio.create_subprocess_exec(
            *shlex.split(command), cwd=cwd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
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
        return passed, text

    # ── checks ───────────────────────────────────────────────────────────────

    async def _tests_pass(self, args: dict, head_tree: str, head: str, base: str
                          ) -> tuple[bool, str]:
        command = str(args.get("command") or self.test_command)
        if args.get("test"):
            command = f"{command} {shlex.quote(str(args['test']))}"
        passed, text = await self._run(command, head_tree)
        if not passed:
            tail = [ln for ln in text.splitlines() if ln.strip()][-1:] or ["failed"]
            return False, f"{command}: {tail[0][:160]}"
        if args.get("not_weakened", True) and base:
            keep = lambda p: is_test_file(p) or is_selection_config(p)  # noqa: E731
            findings = weakened(await self._files(base, keep), await self._files(head, keep))
            if findings:
                return False, "tests weakened: " + "; ".join(findings[:5])
        return True, command

    async def _fails_at_base(self, args: dict, head: str, base: str) -> tuple[bool, str]:
        test = str(args.get("test") or "")
        path, _, name = test.partition("::")
        if not path or not base:
            return False, "fails_at_base needs a test id (path::name) and a base commit"
        try:
            source = await _git(self.clone, "show", f"{head}:{path}")
        except AcceptError:
            return False, f"{path} does not exist at {head[:12]}"
        if name and f"def {name.split('::')[-1]}" not in source:
            return False, f"{test} does not exist at {head[:12]}"
        tmp = tempfile.mkdtemp(prefix="axor-gate-base-")
        tree = os.path.join(tmp, "tree")
        try:
            await _git(self.clone, "worktree", "add", "--detach", tree, base)
            os.makedirs(os.path.dirname(os.path.join(tree, path)) or tree, exist_ok=True)
            with open(os.path.join(tree, path), "w") as fh:
                fh.write(source + ("\n" if not source.endswith("\n") else ""))
            passed, text = await self._run(f"{self.test_command} {shlex.quote(test)}", tree)
        finally:
            await self._remove(tree, tmp)
        if passed:
            return False, f"{test} passes at base {base[:12]}: it reproduces nothing"
        reason = str(args.get("reason_class") or "")
        if reason == "assertion":
            broken = any(s in text for s in ("ERROR collecting", "ImportError",
                                              "ModuleNotFoundError", "SyntaxError",
                                              "NameError", "no tests ran"))
            if broken or ("AssertionError" not in text and "assert " not in text):
                return False, f"{test} fails at base, but not on an assertion"
        return True, f"{test} fails at base {base[:12]}"

    async def _remove(self, tree: str, tmp: str) -> None:
        try:
            await _git(self.clone, "worktree", "remove", "--force", tree)
        except AcceptError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    # ── the protocol ─────────────────────────────────────────────────────────

    async def run(self, gate: Gate, commit: str, base: str, route_hash: str,
                  reported: Mapping[str, str]) -> GateResult:
        checks: list[tuple[str, bool, str]] = []
        outputs: dict[str, str] = {}
        changed: tuple[str, ...] = ()
        for sha in (commit, base):
            if sha:
                missing = await self._fetch(sha)
                if missing is not None:
                    checks.append(("fetch", False, missing))
        if not checks:
            tmp = tempfile.mkdtemp(prefix="axor-gate-")
            head_tree = os.path.join(tmp, "tree")
            try:
                await _git(self.clone, "worktree", "add", "--detach", head_tree, commit)
                for check in gate.world:
                    names: set[str] = set()
                    args = _substitute(dict(check.args), reported, names)
                    ok, detail = await self._check(check.kind, args, head_tree, commit, base)
                    checks.append((check.kind, ok, detail))
                    if ok:
                        outputs.update({n: reported[n] for n in names if n in reported})
            finally:
                await self._remove(head_tree, tmp)
            if base:
                diff = await _git(self.clone, "diff", "--name-only", base, commit)
                changed = tuple(sorted(p for p in diff.splitlines() if p))
        verdict = bool(checks) and all(ok for _, ok, _ in checks)
        return sign_result(GateResult(
            gate_id=gate.id, head_sha=commit, base_sha=base, route_hash=route_hash,
            checks=tuple(checks), verdict=verdict, outputs=outputs,
            changed_files=changed, runner=self.runner_id), self.signer)

    async def _check(self, kind: str, args: dict, head_tree: str, head: str,
                     base: str) -> tuple[bool, str]:
        if kind == "tests_pass":
            return await self._tests_pass(args, head_tree, head, base)
        if kind == "fails_at_base":
            return await self._fails_at_base(args, head, base)
        if kind == "file_exists":
            path = str(args.get("path") or "")
            ok = bool(path) and os.path.exists(os.path.join(head_tree, path))
            return ok, path if ok else f"{path} does not exist at {head[:12]}"
        if kind == "commit_on":
            branch = str(args.get("branch") or "")
            try:
                await _git(self.clone, "fetch", "-q", self.remote, branch)
                await _git(self.clone, "merge-base", "--is-ancestor", head, "FETCH_HEAD")
                return True, f"on {branch}"
            except AcceptError:
                return False, f"{head[:12]} is not on {self.remote}/{branch}"
        # an unknown check passes nothing
        return False, f"unknown world check {kind!r}"


__all__ = ["GitGateRunner"]
