"""Process groups that outlive who started them: is one still ours?

A host that was killed leaves its agents running, each the leader of its own
group. The next one ends them, and must end nothing else: after a restart of
the computer the same number may be anybody's. Two things tell:

- **when the leader started**, noted while it ran. A process that took its
  number later started at another time.
- **its environment**, once the leader is gone or where no time was noted (a
  state file of an older version): a process of the group names the swarm. The
  system gives a number to nobody while a group still has it.

Linux says both in /proc. macOS has no /proc: ``ps`` says the time, and the
environment of what is not the system's own (``/bin/sh``), which is why the time
comes first. Windows has neither, nor such groups: nothing is said there, and
nothing is ours.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

PROC = Path("/proc")


def _ps(*args: str) -> str:
    if os.name == "nt":
        return ""
    try:
        # the same words whatever the zone and the language it is asked in
        return subprocess.run(["ps", *args], capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def _stat(pid: int | str) -> list[str]:
    """/proc/<pid>/stat from its third field on: the name before them may hold anything."""
    try:
        return (PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    except OSError:
        return []


def _linux() -> bool:
    return (PROC / "self").is_dir()


def started(pid: int) -> str:
    """When this process started, as the system says it ("": it does not run,
    or nobody says). Equal words are the same process."""
    if not _linux():
        return " ".join(_ps("-o", "lstart=", "-p", str(pid)).split())
    fields = _stat(pid)
    try:                                              # counted since the boot: of another boot it says nothing
        boot = (PROC / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        boot = ""
    return f"{boot}:{fields[19]}" if len(fields) > 19 else ""


def ours(pgid: int, when: str, swarm: str) -> bool:
    """Whether the group is still one an agent of ``swarm`` led; ``when``: its
    leader's ``started``, "" when it was not noted."""
    if pgid <= 1:
        return False
    if when and (now := started(pgid)):
        return now == when
    if not _linux():
        words = [line.split() for line in _ps("-E", "-ww", "-ax", "-o", "pgid=,command=").splitlines()]
        return any(w[0] == str(pgid) and _named(w[1:], swarm) for w in words if w)
    for entry in PROC.iterdir():
        if entry.name.isdigit() and (fields := _stat(entry.name)) and fields[2:3] == [str(pgid)]:
            try:
                env = (entry / "environ").read_bytes().decode("utf-8", "replace").split("\0")
            except OSError:
                continue
            if _named(env, swarm):
                return True
    return False


def _named(env: list[str], swarm: str) -> bool:
    return f"AXOR_SWARM={swarm}" in env and any(x.startswith("AXOR_SLOT=") for x in env)
