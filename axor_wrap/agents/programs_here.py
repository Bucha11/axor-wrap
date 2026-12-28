"""The programs this machine runs: what the console's Start asked and this
machine's Keys signed, kept running by the daemon until the console's Stop.

``keys sign`` of a launch writes an entry here (``~/.axor/programs.json``):
the program, its swarm, the checkout and the gate's check, and when it was
signed and the program version it signed. The daemon keeps one ``axor-wrap
program run`` per entry, started again when it ends, and ends it when the
plane says that version was stopped. The plane can only stop: running again
takes a new signature (a new version, which the plane runs).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from axor_wrap.agents import lead_files
from axor_wrap.windows import read_list, write_private

log = logging.getLogger(__name__)
PASS_S = 15.0
RESTART_S = 60.0


def path() -> Path:
    return Path.home() / ".axor" / "programs.json"


def entries() -> list[dict]:
    return [e for e in read_list(path()) if isinstance(e, dict) and e.get("program")]


_lock = threading.Lock()             # a signature, the factory and the programs' own pass write it


def keep(entry: dict) -> None:
    """Run ``entry`` here, in place of any earlier one for its program."""
    with _lock:
        write_private(path(), [*[e for e in entries() if e["program"] != entry["program"]], entry])


def drop(program: str) -> None:
    """No longer run here: its process ends with the daemon's next pass."""
    with _lock:
        write_private(path(), [e for e in entries() if e["program"] != program])


def done(entry: dict, got: dict, now: float) -> bool:
    """All its work merged: every gate a workstream names is reached, in a
    report that came after this version was signed."""
    try:
        signed, ago = entry.get("signed_at"), got.get("reported_ago")
        if not isinstance(signed, (int, float)) or not isinstance(ago, (int, float)) \
                or isinstance(ago, bool) or now - ago <= signed:
            return False
        streams = got.get("workstreams")
        streams = list(streams.values()) if isinstance(streams, dict) else streams
        gates = got.get("gates")
        if isinstance(gates, list):              # the plane's own shape: [{"id", "reached"}]
            gates = {g["id"]: g for g in gates if isinstance(g, dict) and "id" in g}
        if not streams or not isinstance(gates, dict):
            return False
        for ws in streams:
            for gate in (ws.get("gates") or []):
                reached = gates.get(gate)
                if not isinstance(reached, dict) or reached.get("reached") is None:
                    return False
        return True
    except Exception:  # noqa: BLE001 - a report not understood is not a finished one
        return False


_CLI = [sys.executable, "-c", "from axor_wrap.cli import main; raise SystemExit(main())"]


def finish(entry: dict, head: str) -> subprocess.Popen:
    """The checks at ``head`` and the PR, in a process of its own: they take longer
    than a phone waits for its answer."""
    argv = [*_CLI, "program", "finish", entry["program"], "--checkout", entry["checkout"],
            "--check", entry["check"], "--yes", "--head", head, "--report",
            *(["--closes", str(entry["issue"])] if entry.get("issue") else []),
            *(["--base", entry["base"]] if entry.get("base") else []),
            *(["--title", entry["title"]] if entry.get("title") else []),
            *(["--draft"] if entry.get("draft") else []),
            *(["--into", entry["into"]] if entry.get("into") else []),
            *(x for p, blob in (entry.get("allow") or {}).items() for x in ("--allow", f"{blob}:{p}"))]
    with open(Path.home() / ".axor" / f"program-{entry['program']}.log", "a", encoding="utf-8") as out:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                         cwd=entry["checkout"], start_new_session=True)


def end(proc: Any) -> None:  # noqa: ANN401 - a process of its own session, and what it started
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except AttributeError:                       # Windows has no groups
        proc.kill()
    except OSError:
        pass


def command(entry: dict) -> list[str]:
    argv = [*_CLI, "program", "run", entry["program"], "--swarm", entry["swarm"],
            "--checkout", entry["checkout"], "--check", entry["check"],
            "--slots", str(entry.get("slots", 4)),
            *(["--branch-from", entry["base"]] if entry.get("base") else [])]
    if entry.get("agent"):
        return [*argv, "--agent", entry["agent"]]
    if isinstance(engine := entry.get("engine"), dict):      # another tool does it; an axor CLI reviews
        argv += ["--engine", str(engine["name"]), "--engine-settings",
                 json.dumps({"engines": engine.get("engines") or {}, "level": engine.get("level") or ""})]
    return [*argv, "--runtimes", ",".join(entry.get("runtimes") or [])]


SWEEP_S = 3600.0


class Programs:
    """One pass at a time (:meth:`step`): start what should run, end what was
    stopped, start again what a new Start replaced."""

    def __init__(self, call: Callable, *, spawn: Callable[[dict], Any] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.call, self.clock = call, clock
        self.spawn = spawn or _spawn
        self.running: dict[str, tuple[Any, dict]] = {}     # program -> (process, its entry)
        self.taken_over: set[str] = set()    # looked at: no earlier daemon's process runs them
        self.started: dict[str, float] = {}                # program -> last start
        self.finished: dict[str, bool] = {}                # program -> all its work merged
        self.pruned: dict[tuple, set[str]] = {}            # (program, version) -> agents its lead was told to end

    def _runs(self, entry: dict) -> bool | None:
        """Whether the plane lets this signed version run (None: no word).
        Stop holds for the version it was pressed on; a new version runs."""
        try:
            got = self.call("GET", f"/v1/programs/{entry['program']}", None)
        except Exception:  # noqa: BLE001 - the plane away: keep what runs as it is
            return None
        self.finished[entry["program"]] = done(entry, got, self.clock())
        seq = (got.get("program") or {}).get("seq")
        if seq == entry.get("seq"):              # agents of its lead that its owner stops: only less runs
            for node in {str(x) for x in got.get("prune") or []} - self.pruned.setdefault((entry["program"], seq), set()):
                lead_files.prune(entry["program"], node)
                self.pruned[entry["program"], seq].add(node)
        if got.get("stopped_at") is not None and seq == entry.get("seq"):
            keep({**entry, "stopped": True})     # for good: only a new Start, signed, runs again
        return got.get("stopped_at") is None and seq == entry.get("seq")

    def step(self) -> None:
        wanted = {e["program"]: e for e in entries()}
        for program in list(self.running):
            if program not in wanted:
                self._end(program, "no longer kept here")
        for program, entry in wanted.items():
            try:
                self._one(program, entry)
            except Exception:  # noqa: BLE001 - one bad entry does not hold the others
                log.exception("program %s", program)

    def _one(self, program: str, entry: dict) -> None:
        proc, was = self.running.get(program, (None, None))
        if proc is None and program not in self.taken_over:
            from axor_wrap.agents.swarm_run import end_other

            end_other(program)
            self.taken_over.add(program)
        if entry.get("stopped"):
            if proc is not None:
                self._end(program, "stopped from the console")
            return
        if proc is not None and was != entry:
            self._end(program, "a new Start replaced it")
            self.started.pop(program, None)      # the new one starts now
            proc = None
        runs = self._runs(entry)
        if runs is False:
            if proc is not None:
                self._end(program, "stopped from the console")
            return
        if proc is not None and proc.poll() is None:
            return
        if proc is not None:
            log.warning("program %s ended (%s)", program, proc.poll())
            self.running.pop(program)
        if runs is None or self.finished.get(program) or self.clock() - self.started.get(program, -RESTART_S) < RESTART_S:
            return                           # no word, or it ended just now: not in a loop
        log.info("program %s starts on swarm %s", program, entry["swarm"])
        self.started[program] = self.clock()
        self.running[program] = (self.spawn(entry), entry)

    def _end(self, program: str, why: str) -> None:
        proc, _ = self.running.pop(program)
        log.info("program %s ends: %s", program, why)
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()

    def stop_all(self) -> None:
        """All asked at once, then waited for: one slow to end does not leave
        the next one running past the daemon's wait."""
        procs = []
        for program in list(self.running):
            log.info("program %s ends: the daemon stops", program)
            procs.append(self.running.pop(program)[0])
        for proc in procs:
            proc.terminate()
        until = time.monotonic() + 30
        for proc in procs:
            try:
                proc.wait(timeout=max(0.1, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()


def _spawn(entry: dict) -> Any:  # noqa: ANN401
    out = Path.home() / ".axor" / f"program-{entry['program']}.log"
    with open(out, "a", encoding="utf-8") as log_file:
        return subprocess.Popen(command(entry), stdout=log_file, stderr=subprocess.STDOUT,
                                cwd=entry["checkout"])


def run(programs: Programs, stop: threading.Event) -> None:
    swept = -SWEEP_S
    try:
        while not stop.is_set():
            try:
                if time.monotonic() - swept > SWEEP_S:
                    swept = time.monotonic()
                    lead_files.sweep()
                programs.step()
            except Exception:  # noqa: BLE001 - one bad pass does not end them
                log.exception("a programs pass failed")
            stop.wait(PASS_S)
    finally:
        programs.stop_all()


def cannot_run_here(runtimes: Collection[str]) -> str:
    """Why no swarm's agents run on this machine ("": they can), said before one starts."""
    if sys.platform == "win32":
        return ("a swarm's agents and checks run in a sandbox, and Windows has none: "
                "run axor-wrap and the repository in WSL")
    missing = [t for t in ("bwrap", "socat") if not shutil.which(t)] \
        if sys.platform == "linux" and "claude-code" in runtimes else []
    if missing:                        # it would refuse to start, attempt after attempt
        return ("Claude Code's sandbox needs a tool this machine does not have: "
                f"install it first (apt install {' '.join(missing)})"
                .replace("apt install bwrap", "apt install bubblewrap"))
    return ""


def entry(swarm: str, request: dict, *, runtimes: list[str], now: float) -> dict:
    """What ``keys sign`` keeps for a launch it signed."""
    checkout = Path(request["checkout"]).expanduser()
    if not (checkout / ".git").exists():
        raise SystemExit(f"{checkout} is not a git checkout on this machine")
    if why := cannot_run_here(runtimes):
        raise SystemExit(why)
    return {"program": swarm, "swarm": swarm, "checkout": str(checkout),
            "check": str(request["check"]), "slots": int(request.get("slots", 4)),
            "runtimes": runtimes, "signed_at": now,
            **({"issue": n} if isinstance(n := request.get("issue"), int) else {}),
            # "base": where its branch starts and its pull request goes; the rest the
            # factory's own launch says, the console's never does
            **{k: str(request[k]) for k in ("base", "title") if request.get(k)},
            **({"draft": True} if request.get("draft") is True and request.get("issue") else {}),
            # work handed over on this computer (axor_wrap.work): its branch here, and no pull request
            **({"into": str(request["into"])} if INTO.fullmatch(str(request.get("into") or "")) else {})}


INTO = re.compile(r"axor/work/w-[0-9a-f]{6,16}")

