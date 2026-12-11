"""How a swarm host starts, pauses and stops one agent process."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol


class Launcher(Protocol):
    def start(self, agent: str, labels: dict, template_version: str) -> None: ...
    def alive(self, agent: str) -> bool: ...
    def stop(self, agent: str) -> None: ...
    def pause(self, agent: str) -> None: ...
    def resume(self, agent: str) -> None: ...
    def workdir(self, agent: str) -> Path | None: ...


class ProcessLauncher:
    """Runs ``command`` (a shell-free argv; ``{agent}``, ``{lane}`` and
    ``{template}`` are substituted) in its own directory and process group,
    with its spawn labels in the environment — the agent reads them, it does
    not get to choose them."""

    def __init__(self, command: list[str], root: Path, env: dict | None = None, *,
                 env_for: Callable[[str], dict[str, str | None]] | None = None,
                 leash: bool = True) -> None:
        self.command, self.root, self.env = command, root, env or {}
        # per agent (the host's spend meter): a None value removes the variable
        self.env_for = env_for
        # each agent on a leash (axor_wrap.swarm.leash): it ends with this host
        self.leash = leash
        self._procs: dict[str, subprocess.Popen] = {}

    def workdir(self, agent: str) -> Path:
        return self.root / agent.replace("/", "_").replace("#", "-")

    def start(self, agent: str, labels: dict, template_version: str) -> None:
        work = self.workdir(agent)
        work.mkdir(parents=True, exist_ok=True)
        argv = [p.replace("{agent}", agent).replace("{lane}", str(labels.get("lane", "")))
                 .replace("{template}", template_version) for p in self.command]
        env = {**os.environ, **self.env, "AXOR_SWARM_AGENT": agent,
               "AXOR_SWARM_LABELS": json.dumps(labels, sort_keys=True),
               # its hook appends what it read here (axor_wrap.swarm.reads)
               "AXOR_SWARM_READS": str(work / "reads.jsonl"),
               # where its host keeps the gate's P5 levels, a sentinel snapshot
               "AXOR_SWARM_REPUTATION": str(work / "reputation"),
               # each call its hook saw, for sentinel's exfiltration predicates
               "AXOR_SWARM_SESSIONS": str(work / "sessions.jsonl")}
        if self.leash:
            argv = [sys.executable, "-I", "-m", "axor_wrap.swarm.leash", str(os.getpid()),
                    "--", *argv]
        for key, value in (self.env_for(agent) if self.env_for else {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        self._procs[agent] = subprocess.Popen(  # noqa: S603 - the operator's own command
            argv, cwd=work, env=env, start_new_session=True,
            stdout=open(work / "agent.log", "ab"), stderr=subprocess.STDOUT)  # noqa: SIM115

    def alive(self, agent: str) -> bool:
        p = self._procs.get(agent)
        return p is not None and p.poll() is None

    def _signal(self, agent: str, sig: int) -> None:
        p = self._procs.get(agent)
        if p is not None and p.poll() is None:
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                pass

    def stop(self, agent: str) -> None:
        self._signal(agent, signal.SIGCONT)      # a paused process cannot exit
        self._signal(agent, signal.SIGTERM)
        p = self._procs.get(agent)
        if p is not None:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                self._signal(agent, signal.SIGKILL)
                p.wait(5)

    def pause(self, agent: str) -> None:
        self._signal(agent, signal.SIGSTOP)

    def resume(self, agent: str) -> None:
        self._signal(agent, signal.SIGCONT)


__all__ = ["Launcher", "ProcessLauncher"]
