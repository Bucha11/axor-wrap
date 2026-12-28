"""bb (get-bb/bb), tested with 0.52.0 at commit 12ebafd (outside-tools §6.2).

``connect`` adds axor as one of bb's ACP agents (``acp-axor``, beside Claude
Code and Codex: ``axor-wrap work acp``), merged with the custom agents the
person already has; installs the plugin in ``plugin/`` (``@axor/bb``: agent
tools, ``bb axor``, the worktree registration — plain JavaScript bb loads as
it is) with ``bb plugin install``; then axor's guard for the agent CLIs here.

bb finds ``claude`` and ``codex`` on the PATH of the person's login shell,
where the shim is first. ``BB_CLAUDE_CODE_EXECUTABLE`` and
``BB_CODEX_BRIDGE_APP_SERVER_COMMAND`` override that: set in bb's environment
and pointing past the shim, the guard is not where bb starts its agents, and
the check says so by name.

The check runs its agents as bb threads, each in a new worktree of a scratch
project, and deletes the threads and the project after.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps

TESTED = detect.TESTED["bb"]
PLUGIN_ID = "bb"                  # derived by bb from the package name @axor/bb
ACP_ID = "axor"
OVERRIDES = {"claude-code": "BB_CLAUDE_CODE_EXECUTABLE", "codex": "BB_CODEX_BRIDGE_APP_SERVER_COMMAND"}


def _json(out: str) -> Any:  # noqa: ANN401 - a CLI's JSON
    try:
        return json.loads(out)
    except ValueError:
        return {}


def _error(got: Any, err: str, code: int) -> str:  # noqa: ANN401
    said = got.get("error") if isinstance(got, dict) else None
    if isinstance(said, dict):
        said = said.get("message")
    return str(said or err.strip() or f"bb exited {code}")[:300]


def bb_environs(proc: Path = Path("/proc")) -> list[dict[str, str]]:
    """The environments of this user's bb processes (its server, its
    daemon), where this system shows them (Linux /proc)."""
    out: list[dict[str, str]] = []
    if not proc.is_dir():
        return out
    uid = os.getuid() if hasattr(os, "getuid") else None
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if uid is not None and entry.stat().st_uid != uid:
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if not _is_bb(argv):
                continue
            raw = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        env = {}
        for item in raw:
            name, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and name in OVERRIDES.values():
                env[name] = value
        out.append(env)
    return out


def _is_bb(argv: list[bytes]) -> bool:
    words = [os.path.basename(a.decode("utf-8", "replace")) for a in argv[:3] if a]
    return any(w in ("bb", "bb.exe", "bb-server", "bb-app") for w in words) or any(
        b"/bb-app/" in a or b"get-bb" in a for a in argv[:3])


def past_the_shim(value: str) -> str:
    """The program ``value`` names, when it is not axor's shim; "" when it is
    (or names the agent bare, which bb finds on PATH)."""
    first = value.strip().split()[0] if value.strip() else ""
    if not first:
        return ""
    if os.sep not in first and "/" not in first:
        return ""                     # a bare name: bb looks for it on the login shell's PATH, as unset
    shim = os.path.realpath(guard.shim_dir())
    real = os.path.realpath(first)
    if os.path.dirname(real) == shim or os.path.dirname(os.path.abspath(first)) == shim:
        return ""
    return first


class Bb(Adapter):
    name = "bb"
    words = "bb"

    def __init__(self, env: Mapping[str, str] | None = None,
                 environs: Callable[[], Iterable[Mapping[str, str]]] | None = None) -> None:
        super().__init__(env)
        self.environs = environs or (lambda: bb_environs())

    def command(self) -> str:
        found = shutil.which("bb", path=self.env.get("PATH"))
        if not found:
            raise StepFailed("bb's CLI is not on PATH")
        return found

    def bb_run(self, *args: str, timeout: float = 60.0, cwd: str | None = None) -> tuple[int, Any, str]:
        code, out, err = detect.run([self.command(), *args], env=self.env, timeout=timeout, cwd=cwd)
        return code, _json(out), err

    def override(self, runtime: str) -> str:
        """Why bb starts ``runtime`` past the shim, by name; "" when it does not."""
        name = OVERRIDES[runtime]
        for where, env in (("this shell", self.env), *(("bb's environment", e) for e in self.environs())):
            value = env.get(name, "")
            if value and (past := past_the_shim(value)):
                return (f"{name} is set in {where} to {past}, past axor's shim: bb starts "
                        f"{guard.WORDS[runtime]} there unguarded — unset it, or point it at "
                        f"{guard.shim_dir() / guard.AGENT_BINARIES[runtime]}")
        return ""

    def guard_missing(self, runtime: str) -> str:
        return "; ".join(x for x in (super().guard_missing(runtime), self.override(runtime)) if x)

    # ── the ACP agent ────────────────────────────────────────────────────────
    def acp_agent(self) -> dict[str, Any]:
        program, *first = guard.command()
        return {"id": ACP_ID, "displayName": "axor", "command": program, "args": [*first, "work", "acp"]}

    def custom_agents(self) -> list[Any]:
        code, got, err = self.bb_run("plugin", "config", "provider-acp", "--json")
        if code != 0 or not isinstance(got, dict):
            raise StepFailed(f"bb's ACP agents were not read: {_error(got, err, code)}")
        raw = (got.get("values") or {}).get("customAgents") or ""
        if not raw.strip():
            return []
        try:
            agents = json.loads(raw)
        except ValueError as exc:
            raise StepFailed("bb's customAgents setting is not valid JSON: fix it in bb's settings "
                             "(Installed plugins → ACP) first") from exc
        if not isinstance(agents, list):
            raise StepFailed("bb's customAgents setting is not a JSON array: fix it in bb's settings first")
        return agents

    def set_custom_agents(self, agents: list[Any]) -> None:
        code, got, err = self.bb_run("plugin", "config", "provider-acp", "set", "customAgents",
                                     json.dumps(agents))
        if code != 0:
            raise StepFailed(f"bb did not take the ACP agent: {_error(got, err, code)}")

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        if run.ask("Add axor to bb's ACP agents (`bb plugin config provider-acp set customAgents`)?"):
            agents = self.custom_agents()
            mine = self.acp_agent()
            kept = [a for a in agents if not (isinstance(a, dict) and a.get("id") == ACP_ID)]
            self.set_custom_agents([*kept, mine])
            state.change(self.name, lambda e: e.update(acp=True))
            run.done(f"bb: axor is an ACP agent (acp-{ACP_ID}), beside the {len(kept)} other custom agents")
        else:
            run.not_done("bb: axor is not one of its ACP agents — bb cannot start axor as an agent")
        if run.ask(f"Install the axor plugin in bb (`bb plugin install {self.plugin_dir()}`)?"):
            folder = self.copy_plugin()
            code, got, err = self.bb_run("plugin", "install", str(folder), "--yes", "--json", timeout=300)
            plugin = got.get("plugin") if isinstance(got, dict) and isinstance(got.get("plugin"), dict) else {}
            if code != 0 or (isinstance(got, dict) and got.get("ok") is False):
                raise StepFailed(f"bb did not install the plugin: {_error(got, err, code)}")
            plugin_id = str(plugin.get("id") or PLUGIN_ID)
            state.change(self.name, lambda e: e.update(entry=True, plugin_id=plugin_id, plugin_dir=str(folder)))
            run.done(f"bb: the plugin {plugin_id} is installed (tools axor_submit … for its agents, `bb axor`)")
        else:
            run.not_done("bb: no plugin — bb's agents cannot hand work to axor with a tool")
        for runtime in guard.RUNTIMES:
            if why := self.override(runtime):
                run.not_done(f"bb: {why}")

    def connected(self) -> list[str]:
        entry = state.tool(self.name)
        parts = super().connected()
        if "entry" not in parts and entry.get("acp"):
            parts.insert(0, "entry")
        return parts

    def disconnect_steps(self, run: Steps) -> None:
        entry = state.tool(self.name)
        if entry.get("plugin_id") and run.ask(f"Remove the axor plugin from bb (`bb plugin remove "
                                          f"{entry['plugin_id']}`)?"):
            code, got, err = self.bb_run("plugin", "remove", entry["plugin_id"], "--yes", "--json")
            if code != 0:
                raise StepFailed(f"bb did not remove the plugin: {_error(got, err, code)}")
            shutil.rmtree(self.plugin_dir(), ignore_errors=True)
            state.change(self.name, lambda e: [e.pop(k, None) for k in ("entry", "plugin_id", "plugin_dir")])
            run.done(f"bb: the plugin {entry['plugin_id']} is removed")
        elif entry.get("plugin_id"):
            run.not_done(f"bb: the plugin {entry['plugin_id']} stays, as you asked")
        if entry.get("acp") and run.ask("Remove axor from bb's ACP agents?"):
            agents = self.custom_agents()
            self.set_custom_agents([a for a in agents if not (isinstance(a, dict) and a.get("id") == ACP_ID)])
            state.change(self.name, lambda e: e.pop("acp", None))
            run.done("bb: axor is no longer an ACP agent")
        elif entry.get("acp"):
            run.not_done("bb: axor stays one of its ACP agents, as you asked")
        if not entry.get("plugin_id") and not entry.get("acp"):
            run.done("bb: nothing of axor's to remove")

    def driver(self, found: detect.Found) -> BbDriver:
        return BbDriver(self)


class BbDriver:
    """Each agent of the check is a bb thread in a new worktree of a scratch
    project."""

    name = "bb"

    def __init__(self, bb: Bb) -> None:
        self.bb = bb

    def prepare(self, repo: Path) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        code, got, err = self.bb.bb_run("project", "create", "--name", "axor tool check", "--root", str(repo),
                                        "--json")
        project = got.get("project") if isinstance(got, dict) and isinstance(got.get("project"), dict) else got
        project_id = str(project.get("id") or "") if isinstance(project, dict) else ""
        if code != 0 or not project_id:
            raise CheckError(f"bb did not take the scratch project: {_error(got, err, code)}")
        return {"repo": repo, "project": project_id, "files": []}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        fd, prompt = tempfile.mkstemp(prefix=f"axor-check-{n}-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(task)
        ctx["files"].append(prompt)
        code, got, err = self.bb.bb_run("thread", "spawn", "--project", ctx["project"], "--new-environment",
                                        "worktree", "--prompt-file", prompt, "--provider", runtime, "--json",
                                        timeout=180)
        thread = got.get("thread") if isinstance(got, dict) and isinstance(got.get("thread"), dict) else got
        thread_id = str(thread.get("id") or "") if isinstance(thread, dict) else ""
        if code != 0 or not thread_id:
            raise CheckError(f"bb did not start agent {n}: {_error(got, err, code)}")
        return {"thread": thread_id}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float) -> str:
        minutes = max(1, int(timeout // 60))
        code, got, err = self.bb.bb_run("thread", "wait", handle["thread"], "--timeout", f"{minutes}m", "--json",
                                        timeout=timeout + 60)
        if code != 0 or (isinstance(got, dict) and got.get("matched") is False):
            return f"thread {handle['thread']} did not finish: {_error(got, err, code)}"
        return ""

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said = []
        for handle in handles:
            code, got, err = self.bb.bb_run("thread", "delete", handle["thread"], "--yes", "--json")
            if code != 0:
                said.append(f"thread {handle['thread']} not deleted: {_error(got, err, code)}")
        code, got, err = self.bb.bb_run("project", "delete", ctx["project"], "--yes", "--json")
        if code != 0:
            said.append(f"the scratch project stays in bb: {_error(got, err, code)}")
        for prompt in ctx.get("files", []):
            with _quiet():
                os.unlink(prompt)
        return said


def _quiet():  # noqa: ANN202
    import contextlib

    return contextlib.suppress(OSError)


ADAPTER = Bb
