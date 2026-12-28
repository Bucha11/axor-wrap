"""What every adapter of a tool that runs the person's own agent CLIs does
(Orca, bb, T3 Code): connect, disconnect, check and say its level.

``connect`` asks before each step that changes the person's files or settings
(``--yes`` asks nothing) and says what it did, one line a step. ``disconnect``
undoes what ``connect`` did and nothing else: the guard stays while another
connected tool still uses it. The tool's own steps are the subclass's
(:meth:`Adapter.connect_steps`, :meth:`Adapter.disconnect_steps`).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any

from axor_wrap.tools import check, detect, guard, levels, state

from axor_wrap.tools.steps import Ask, Say, StepFailed, Steps

__all__ = ["Adapter", "Ask", "Say", "StepFailed", "Steps", "adapter", "asker", "check_tool", "run_checks"]


def asker(yes: bool, *, stdin: Any = None) -> Ask:  # noqa: ANN401 - a text stream
    """``--yes``: every step goes. Else asked on the terminal, one line a step;
    without a terminal nothing is changed."""
    stream = stdin or sys.stdin

    def ask(line: str) -> bool:
        if yes:
            return True
        if not stream.isatty():
            print(f"{line} — skipped: no terminal to ask on (run with --yes)")
            return False
        print(f"{line} [Y/n] ", end="", flush=True)
        answer = stream.readline().strip().lower()
        return answer in ("", "y", "yes")

    return ask


class Adapter:
    name = ""
    words = ""
    orca = False                  # Codex's hooks also go into the Codex home Orca keeps
    starts: tuple[str, ...] = guard.RUNTIMES      # the agent CLIs the tool starts

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)

    # ── what the tool is here ──────────────────────────────────────────────
    def found(self) -> detect.Found | None:
        return detect.find(self.name, self.env)

    def runtimes_here(self) -> list[str]:
        """The agent CLIs here that this tool starts."""
        return [r for r in guard.runtimes_here() if r in self.starts]

    def plugin_source(self) -> Path:
        return Path(str(resources.files(f"axor_wrap.tools.{self.name}") / "plugin"))

    def plugin_dir(self) -> Path:
        """Where connect puts the plugin's files: under ~/.axor, where an
        update of axor-wrap does not move them and agents cannot write."""
        return state.folder() / self.name / "plugin"

    def copy_plugin(self) -> Path:
        from axor_wrap import connection

        target = self.plugin_dir()
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(self.plugin_source(), target)
        (target / "axor-command.json").write_text(json.dumps({
            "command": guard.command(), "plane": connection.plane_url() or "",
            "home": str(Path.home())}, indent=1) + "\n", encoding="utf-8")
        self.adapt_plugin(target)
        return target

    def adapt_plugin(self, folder: Path) -> None:
        """The copy's files as this computer runs them (the subclass's)."""

    # ── the guard ───────────────────────────────────────────────────────────
    def guard_missing(self, runtime: str) -> str:
        """What of the guard is not in place for ``runtime`` where this tool
        starts it; "" when it all is."""
        return guard.missing(runtime, orca=self.orca)

    def preflight(self, runtime: str) -> str:
        """Why a check through ``runtime`` cannot pass now; "" when it can run."""
        return self.guard_missing(runtime)

    # ── level ────────────────────────────────────────────────────────────────
    def level(self, found: detect.Found, runtimes: list[str] | None = None) -> tuple[str, str]:
        runtimes = [r for r in (self.runtimes_here() if runtimes is None else runtimes) if r in self.starts]
        entry = state.tool(self.name)
        level, note = levels.computed(
            version=found.version, guard={r: self.guard_missing(r) for r in runtimes},
            checks=entry.get("checks") or {}, runtimes=runtimes)
        if level == "none" and not found.tested and not _passed_at(entry, found.version):
            note = (f"{self.words} {found.version or '(no version)'} is not a version axor was tested "
                    f"with: it runs nothing until `axor-wrap tools check {self.name}` passes on it"
                    + (f"; {note}" if note else ""))
        return level, note

    def connected(self) -> list[str]:
        entry = state.tool(self.name)
        parts = []
        if entry.get("entry"):
            parts.append("entry")
        if entry.get("guard"):
            parts.append("guard")
        return parts

    # ── connect, disconnect ──────────────────────────────────────────────────
    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        raise NotImplementedError

    def disconnect_steps(self, run: Steps) -> None:
        raise NotImplementedError

    def connect(self, *, ask: Ask | None = None, say: Say = print, run_check: bool = True,
                run: Steps | None = None, runtimes: list[str] | None = None) -> int:
        """The tool's steps, axor's guard for ``runtimes`` (default: the agent
        CLIs here), then the check through them. 0 when all of it went (or
        stopped at what only the person can give), 1 when a step or the check
        failed."""
        run = run or Steps(ask or asker(False), say)
        found = self.found()
        if found is None:
            run.failed(f"{self.words} is not on this computer (or not on PATH)")
            return 1
        run.say(f"{self.words} {found.version or '(version unknown)'}"
                + ("" if found.tested else " — not a version axor was tested with: it runs nothing until a "
                   "check passes on it here"))
        try:
            self.connect_steps(found, run)
            if run.waiting:
                return 0
            self.connect_guard(run, runtimes)
        except StepFailed as exc:
            run.failed(str(exc))
            return 1
        if not run_check:
            return 0
        if not run.ask(f"Run `axor-wrap tools check {self.name}` now (it gives the tool a small task with "
                       "your sign-in)?"):
            run.not_done(f"not checked: its level stays none until `axor-wrap tools check {self.name}` passes")
            return 0
        outcomes = check_tool(self.name, None, runtimes=runtimes, say=run.say, env=self.env)
        if not outcomes:
            run.not_done(f"{self.words} was not checked")
            return 1
        for r, o in outcomes.items():
            run.step(f"{self.name} · {r}: {'passed' if o.ok else 'failed'} — level {o.level}"
                     + (f" ({o.why})" if o.why else ""), o.ok)
        return 0 if all(o.ok for o in outcomes.values()) else 1

    def connect_guard(self, run: Steps, runtimes: list[str] | None = None) -> None:
        runtimes = self.runtimes_here() if runtimes is None else runtimes
        if not runtimes:
            run.not_done("neither claude nor codex is on PATH: no guard to install, and nothing to check")
            return
        done: list[str] = list(state.tool(self.name).get("guard") or [])
        for runtime in runtimes:
            if not guard.missing(runtime, orca=self.orca):
                run.done(f"{guard.WORDS[runtime]}: axor's guard is already in place")
                if runtime not in done:
                    done.append(runtime)
                continue
            if not run.ask(f"Install axor's guard for {guard.WORDS[runtime]} (its hooks in your user settings, "
                           "the shim first on PATH)?"):
                run.not_done(f"{guard.WORDS[runtime]}: no guard — agents {self.words} starts with it run "
                             "unguarded (level none)")
                continue
            try:
                lines = guard.install(runtime, orca=self.orca)
            except (OSError, ValueError) as exc:
                raise StepFailed(f"{guard.WORDS[runtime]}'s guard not installed: {exc}") from exc
            for line in lines:
                run.done(f"{guard.WORDS[runtime]}: {line}")
            if runtime == "codex":
                run.not_done("Codex runs new hooks only after you trust them: run /hooks in codex once")
            done.append(runtime)
        installed = sorted(set(done))
        state.change(self.name, lambda e: e.update(guard=installed) if installed else e.pop("guard", None))
        if any(guard.missing(r, orca=self.orca) == "" for r in installed):
            run.say("open a new terminal, and restart " + self.words + ", for the shim to be first on PATH there")

    def disconnect(self, *, ask: Ask | None = None, say: Say = print, run: Steps | None = None) -> int:
        run = run or Steps(ask or asker(False), say)
        try:
            self.disconnect_steps(run)
            self.disconnect_guard(run)
        except StepFailed as exc:
            run.failed(str(exc))
            return 1
        return 0

    def disconnect_guard(self, run: Steps) -> None:
        mine = list(state.tool(self.name).get("guard") or [])
        others = {r for name, entry in state.load().items() if name != self.name
                  and isinstance(entry, dict) for r in entry.get("guard") or []}
        for runtime in mine:
            if runtime in others:
                run.done(f"{guard.WORDS[runtime]}: axor's guard stays — another connected tool uses it")
                continue
            if not run.ask(f"Remove axor's guard for {guard.WORDS[runtime]} (its hooks and the shim)?"):
                run.not_done(f"{guard.WORDS[runtime]}: axor's guard stays, as you asked")
                continue
            for line in guard.uninstall(runtime, orca=self.orca):
                run.done(f"{guard.WORDS[runtime]}: {line}")
        state.change(self.name, lambda e: e.pop("guard", None))

    # ── check ───────────────────────────────────────────────────────────────
    def driver(self, found: detect.Found) -> check.Driver:
        raise NotImplementedError


def _passed_at(entry: Mapping[str, Any], version: str) -> bool:
    return any(isinstance(c, dict) and c.get("ok") and c.get("version") == version
               for c in (entry.get("checks") or {}).values())


ADAPTERS = {"orca": "axor_wrap.tools.orca", "bb": "axor_wrap.tools.bb",
            "t3code": "axor_wrap.tools.t3code", "paseo": "axor_wrap.tools.paseo",
            "vibekanban": "axor_wrap.tools.vibekanban", "symphony": "axor_wrap.tools.symphony",
            "gastown": "axor_wrap.tools.gastown", "claudesquad": "axor_wrap.tools.claudesquad"}   # Gnomish, Legion: engine.py


def adapter(name: str, env: Mapping[str, str] | None = None) -> Adapter | None:
    """The tool's adapter, None when this axor-wrap has none for it (a
    module with an ``ADAPTER`` class)."""
    import importlib

    module = ADAPTERS.get(name)
    if module is None:
        return None
    try:
        found = importlib.import_module(module)
    except ImportError:
        return None
    cls = getattr(found, "ADAPTER", None)
    return cls(env) if isinstance(cls, type) and issubclass(cls, Adapter) else None


def run_checks(tool: str, runtime: str | None, *, say: Say = print, as_json: bool = False,
               env: Mapping[str, str] | None = None) -> int:
    """``tools check``: each runtime asked (or every one here); 0 when all
    passed."""
    outcomes = check_tool(tool, runtime, say=say, env=env)
    if not outcomes:
        return 1
    if as_json:
        print(json.dumps({"tool": tool, **check.summary(outcomes).result(),
                          "runtimes": {r: o.result() for r, o in outcomes.items()}}))
    else:
        for r, o in outcomes.items():
            say(f"{tool} · {r}: {'passed' if o.ok else 'failed'} — level {o.level}"
                + (f" ({o.why})" if o.why else ""))
    return 0 if all(o.ok for o in outcomes.values()) else 1


def check_tool(tool: str, runtime: str | None, *, say: Say = print,
               env: Mapping[str, str] | None = None,
               seen: check.Seen | None = None,
               runtimes: list[str] | None = None) -> dict[str, check.Outcome]:
    """The checks of ``tool`` through ``runtime`` (or ``runtimes``, or every
    agent CLI here), kept in the state; {} when it is not here or has no
    adapter (said why)."""
    from axor_wrap import connection
    from axor_wrap.machine import machine_id

    found_adapter = adapter(tool, env)
    if found_adapter is None or not hasattr(found_adapter, "driver"):
        say(f"axor-wrap has no check of {tool} here")
        return {}
    found = found_adapter.found()
    if found is None:
        say(f"{found_adapter.words} is not on this computer (or not on PATH)")
        return {}
    runtimes = [runtime] if runtime else (list(runtimes) if runtimes else found_adapter.runtimes_here())
    if not runtimes:
        say("neither claude nor codex is on PATH: nothing to check through")
        return {}
    url, key = connection.plane_url(), connection.ingest_key()
    out: dict[str, check.Outcome] = {}
    for r in runtimes:
        if guard.real_binary(guard.AGENT_BINARIES[r]) is None:
            out[r] = check.failed(tool, r, f"{guard.WORDS[r]} is not on this computer",
                                  version=found.version)
            continue
        why = found_adapter.preflight(r)
        if not why and (not url or not key):
            why = ("this computer is not connected to the Control Plane: the check fetches a page "
                   "it serves (axor-wrap connect <plane> --key <key>)")
        if why:
            out[r] = check.failed(tool, r, why, version=found.version)
            continue
        out[r] = check.run(found_adapter.driver(found), r, version=found.version,
                           seen=seen or check.plane_seen(url, key, machine_id()), plane_url=url,
                           say=say)
    state.change(tool, lambda e: e.update(checked_ts=time.time()))
    return out
