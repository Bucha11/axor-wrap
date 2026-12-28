"""Orca (stablyai/orca), tested with 1.4.214 at 10f03d37 (outside-tools §6.1).

``connect`` installs the plugin in ``plugin/`` (its manifest, worker and
panel: plain files Orca loads as they are) with ``orca plugin install``, then
axor's guard for the agent CLIs here. Orca asks the person to approve a
plugin that runs a worker: the install answers ``approval_required`` (exit
3) with a fingerprint, and the person runs the command with ``--approve``
themselves; axor never approves for them. From the console (a
``tool_connect`` job) the person approves the fingerprint there, and the job
installs with ``--approve`` only when Orca still shows that fingerprint.

The check (axor_wrap.tools.check) runs its agents as Orca's orchestration
workers, each in a new top-level worktree of a scratch repository Orca is
given for the check, and removes them, the worktrees and the repository
after.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps

TESTED = detect.TESTED["orca"]
PLUGIN_ID = "axor"
APPROVAL = 3                      # orca plugin install: the person must approve it
AGENTS = {"claude-code": "claude", "codex": "codex"}


def _json(out: str) -> dict[str, Any]:
    try:
        got = json.loads(out)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _error(got: dict[str, Any], err: str, code: int) -> str:
    said = got.get("error") if isinstance(got.get("error"), dict) else {}
    return str(said.get("message") or err.strip() or f"orca exited {code}")[:300]


def _approval(code: int, got: dict[str, Any]) -> tuple[str, str] | None:
    """(fingerprint, plugin key) when Orca answered that the person must
    approve the plugin first; None otherwise."""
    error = got.get("error") if isinstance(got.get("error"), dict) else {}
    data = error.get("data") if isinstance(error.get("data"), dict) else {}
    if code != APPROVAL or error.get("code") not in ("approval_required", "approval_stale"):
        return None
    fingerprint = str(data.get("approvalFingerprint") or "")
    if not fingerprint:
        return None
    return fingerprint, str(data.get("pluginKey") or f"local.{PLUGIN_ID}")


class Orca(Adapter):
    name = "orca"
    words = "Orca"
    orca = True

    def command(self) -> tuple[str, ...]:
        found = detect.orca_command(self.env)
        if not found:
            raise StepFailed("Orca's CLI is not on PATH (install it from Orca: Settings → CLI)")
        return found

    def orca_run(self, *args: str, timeout: float = 60.0, cwd: str | None = None) -> tuple[int, dict, str]:
        code, out, err = detect.run([*self.command(), *args], env=self.env, timeout=timeout, cwd=cwd)
        return code, _json(out), err

    def adapt_plugin(self, folder: Path) -> None:
        """Orca starts the MCP server from a desktop app's PATH: the manifest
        names this interpreter, as connect found it."""
        path = folder / "orca-plugin.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        program, *first = guard.command()
        for server in manifest["contributes"]["mcpServers"]:
            if server["name"] == "axor_work":
                server["command"], server["args"] = program, [*first, "work", "mcp"]
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    def installed(self) -> dict[str, Any] | None:
        """The plugin as Orca lists it; None when Orca does not list it (or
        cannot be asked)."""
        key = state.tool(self.name).get("plugin_key") or f"local.{PLUGIN_ID}"
        try:
            code, got, _ = self.orca_run("plugin", "list", "--json", timeout=20)
        except StepFailed:
            return None
        plugins = (got.get("result") or {}).get("plugins") if code == 0 else None
        return next((p for p in plugins or [] if isinstance(p, dict) and p.get("pluginKey") == key), None)

    def install(self, folder: Path, *approve: str) -> tuple[int, dict, str]:
        return self.orca_run("plugin", "install", str(folder), *approve, "--json", timeout=120)

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        if not run.ask(f"Install the axor plugin in Orca (`orca plugin install {self.plugin_dir()}`)?"):
            run.not_done("Orca: no plugin — Orca's agents cannot hand work to axor, nor say they were started "
                         "by Orca")
            return
        folder = self.copy_plugin()
        code, got, err = self.install(folder)
        asks = _approval(code, got)
        if asks is not None:
            fingerprint, key = asks
            if not run.approve:
                self._wait_for_approval(run, folder, fingerprint, key)
                return
            # the person approved a fingerprint in the console: only the one Orca shows now
            if run.approve != fingerprint:
                raise StepFailed(f"Orca shows the fingerprint {fingerprint} for the plugin now, not the "
                                 f"{run.approve} you approved: the plugin changed since — connect again and "
                                 "approve what Orca shows now")
            run.done(f"Orca: the fingerprint you approved ({fingerprint}) is the one Orca shows now")
            code, got, err = self.install(folder, "--approve", fingerprint)
        result = got.get("result") if isinstance(got.get("result"), dict) else {}
        if code == 0 and got.get("ok"):
            key = str(result.get("pluginKey") or f"local.{PLUGIN_ID}")
            state.change(self.name, lambda e: e.update(entry=True, plugin_key=key, plugin_dir=str(folder),
                                                       approve=None))
            run.done(f"Orca: the plugin {key} {result.get('version') or ''} is installed".rstrip())
            return
        raise StepFailed(f"Orca did not install the plugin: {_error(got, err, code)}")

    def _wait_for_approval(self, run: Steps, folder: Path, fingerprint: str, key: str) -> None:
        """Orca asks the person to approve the plugin: axor never does it for
        them. A terminal says the command; the console asks them."""
        approve = " ".join([*(shlex_quote(c) for c in self.command()), "plugin", "install",
                            shlex_quote(str(folder)), "--approve", fingerprint])
        state.change(self.name, lambda e: e.update(entry=False, plugin_key=key, plugin_dir=str(folder),
                                                   approve=fingerprint))
        run.say(f"Orca asks you to approve the plugin {key} (fingerprint {fingerprint}): "
                f"read what it may do, then run:\n  {approve}")
        run.not_done(f"Orca: the plugin {key} waits for your approval (fingerprint {fingerprint})")
        run.ask_person("orca_approve", fingerprint=fingerprint, plugin=key)

    def connected(self) -> list[str]:
        parts = super().connected()
        entry = state.tool(self.name)
        if "entry" not in parts and entry.get("approve") and self.installed() is not None:
            # the person approved it since: the plugin is in
            state.change(self.name, lambda e: e.update(entry=True, approve=None))
            parts.insert(0, "entry")
        return parts

    def disconnect_steps(self, run: Steps) -> None:
        entry = state.tool(self.name)
        key = entry.get("plugin_key")
        if key and run.ask(f"Uninstall the axor plugin from Orca (`orca plugin uninstall {key}`)?"):
            code, got, err = self.orca_run("plugin", "uninstall", key, "--json", timeout=60)
            if code != 0 and self.installed() is not None:
                raise StepFailed(f"Orca did not uninstall {key}: {_error(got, err, code)}")
            run.done(f"Orca: the plugin {key} is uninstalled")
            shutil.rmtree(self.plugin_dir(), ignore_errors=True)
            state.change(self.name, lambda e: [e.pop(k, None) for k in ("entry", "plugin_key", "plugin_dir",
                                                                         "approve")])
        elif not key:
            run.done("Orca: no plugin of axor's to uninstall")
        else:
            run.not_done(f"Orca: the plugin {key} stays, as you asked")

    def driver(self, found: detect.Found) -> OrcaDriver:
        return OrcaDriver(self)


def shlex_quote(text: str) -> str:
    import shlex

    return shlex.quote(text)


class OrcaDriver:
    """Each agent of the check is an Orca orchestration worker in a new
    top-level worktree of the scratch repository."""

    name = "orca"

    def __init__(self, orca: Orca) -> None:
        self.orca = orca

    def prepare(self, repo: Path) -> dict[str, Any]:
        code, got, err = self.orca.orca_run("repo", "add", "--path", str(repo), "--kind", "git", "--json",
                                            cwd=str(repo))
        result = got.get("result") if isinstance(got.get("result"), dict) else {}
        found = result.get("repo") if isinstance(result.get("repo"), dict) else result
        repo_id = str(found.get("id") or "")
        if code != 0 or not repo_id:
            from axor_wrap.tools.check import CheckError

            raise CheckError(f"Orca did not take the scratch repository: {_error(got, err, code)}")
        return {"repo": repo, "repo_id": repo_id}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        code, got, err = self.orca.orca_run(
            "orchestration", "worker-start", "--environment", "local", "--spec", task,
            "--agent", AGENTS[runtime], "--worktree", "new-top-level", "--repo", f"id:{ctx['repo_id']}",
            "--name", f"axor-check-{n}", "--json", cwd=str(ctx["repo"]), timeout=180)
        result = got.get("result") if isinstance(got.get("result"), dict) else {}
        dispatch = str(result.get("dispatchId") or "")
        if code != 0 or not dispatch:
            raise CheckError(f"Orca did not start agent {n}: {_error(got, err, code)}")
        worktree = result.get("worktree") if isinstance(result.get("worktree"), dict) else {}
        return {"dispatch": dispatch, "worktree": str(worktree.get("id") or worktree.get("path") or "")}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float) -> str:
        code, got, err = self.orca.orca_run(
            "orchestration", "check", "--wait", "--types", "worker_done", "--timeout-ms",
            str(int(timeout * 1000)), "--peek", "--json", cwd=str(ctx["repo"]), timeout=timeout + 60)
        if code != 0:
            return f"no word from the worker: {_error(got, err, code)}"
        return ""

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said = []
        for handle in handles:
            self.orca.orca_run("orchestration", "worker-stop", "--dispatch", handle["dispatch"], "--json",
                               cwd=str(ctx["repo"]))
        from axor_wrap.tools.check import worktrees_of

        for tree in worktrees_of(ctx["repo"]):
            code, got, err = self.orca.orca_run("worktree", "rm", "--worktree", f"path:{tree}", "--force",
                                                "--json", cwd=str(ctx["repo"]))
            if code != 0 and os.path.isdir(tree):
                said.append(f"worktree {tree} not removed by Orca: {_error(got, err, code)}")
        code, got, err = self.orca.orca_run("repo", "hide", "--repo", f"id:{ctx['repo_id']}", "--json")
        if code != 0:
            said.append(f"the scratch repository stays in Orca's list: {_error(got, err, code)}")
        return said


ADAPTER = Orca
