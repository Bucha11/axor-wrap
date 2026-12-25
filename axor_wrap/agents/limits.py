"""What many agents share on one machine: how many of them fit, how many of
their checks run at once, and the memory one runaway test may take."""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger(__name__)
AGENT_MB = 250                # an agent's CLI and its sidecar, measured
SPARE_MB = 1000               # for the checks, which one runaway may fill until it is stopped
LOOK_S = 2.0


def _meminfo() -> dict[str, int]:
    """In megabytes; {} where there is no /proc (macOS, Windows)."""
    try:
        lines = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
        return {k: int(v.split()[0]) // 1024 for k, v in (x.split(":", 1) for x in lines)}
    except (OSError, ValueError, IndexError):
        return {}


# at once, whoever runs them: by the machine's whole memory, so that every process counts the same
CHECKS = max(3, min((os.cpu_count() or 2) // 2, _meminfo().get("MemTotal", 9000) // 1500, 6))


def agents_fit() -> int:
    """How many agents this machine can run now."""
    free = _meminfo().get("MemAvailable")
    if free is None:
        return 5
    return max(2, min((free - SPARE_MB) // AGENT_MB, os.cpu_count() or 2, 20))


@contextlib.contextmanager
def check_slot() -> Iterator[None]:
    """One of the machine's few places to run a check in; waits for one. The
    system frees a place whose process died."""
    try:
        import fcntl
    except ImportError:                      # Windows: no sandbox there, so no checks either
        yield
        return
    folder = Path(tempfile.gettempdir()) / f"axor-checks-{os.getuid()}"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        files = [open(folder / str(i), "w") for i in range(CHECKS)]  # noqa: SIM115
    except OSError:                          # nowhere to queue: run it
        yield
        return
    try:
        while True:
            for f in files:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
                yield
                return
            time.sleep(0.5)
    finally:
        for f in files:
            f.close()


def _below(root: int) -> dict[int, tuple[int, str]]:
    """Every process under ``root``: pid -> (megabytes, name)."""
    found: dict[int, tuple[int, int, str]] = {}
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            with contextlib.suppress(OSError, ValueError, KeyError):
                said = dict(x.split(":", 1) for x in (p / "status").read_text().splitlines() if ":" in x)
                if "VmRSS" in said:
                    found[int(p.name)] = (int(said["PPid"]), int(said["VmRSS"].split()[0]) // 1024, said["Name"].strip())
    under, more = {root}, True
    while more:
        new = {pid for pid, (parent, _, _) in found.items() if parent in under} - under
        under |= new
        more = bool(new)
    return {pid: found[pid][1:] for pid in under - {root} if pid in found}


def guard(most_mb: int | None = None) -> threading.Event:
    """Stop any process started below this one that takes over a quarter of
    the machine's memory: a test that ran away would take the others' agents
    with it. Set the event it returns to end the watch."""
    over = threading.Event()
    total = _meminfo().get("MemTotal")
    if total is None:
        return over
    most = most_mb or max(1500, total // 4)

    def watch() -> None:
        while not over.wait(LOOK_S):
            for pid, (mb, name) in _below(os.getpid()).items():
                if mb > most:
                    log.warning("stopped %s (%d): it took %d MB, more than %d", name, pid, mb, most)
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGKILL)

    threading.Thread(target=watch, name="axor-memory", daemon=True).start()
    return over
