"""``axor-wrap daemon``: this machine, for the Control Plane — in one process.

Started by the background service ``axor-wrap connect`` installs (or by hand),
it is the laptop's half of everything done from the console: the remote
sessions host (``axor-wrap host run``: the agents' sessions on the phone) and
the job worker (``axor-wrap worker``: the jobs queued for this machine), both
under the one machine id the host reports as.

The worker serves every repository the machine knows: the one ``connect`` was
run in (where a job that names none runs) and each one an agent session ran
in, found from the session registry's working folders. A repository once seen
is remembered in ``~/.axor/host/repos.json`` while its folder is there, so it
does not drop off the console a day after its last session.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.remote import registry
from axor_wrap.windows import IS_WINDOWS

RETRY_FIRST_S = 5.0
RETRY_MAX_S = 60.0


def _say(text: str) -> None:
    print(f"[axor daemon] {text}", file=sys.stderr, flush=True)


class Stamped:
    """The daemon's stderr (its log, ``~/.axor/daemon.log``) with the local
    time ahead of each line: without it, a run of failures could not be laid
    beside what an agent's transcript says happened when."""

    def __init__(self, out: Any, clock: Callable[[], str] | None = None) -> None:  # noqa: ANN401
        import time

        self._out = out
        self._clock = clock or (lambda: time.strftime("%Y-%m-%d %H:%M:%S"))
        self._fresh = True

    def write(self, text: str) -> int:
        stamped = []
        for part in text.splitlines(keepends=True):
            if self._fresh:
                stamped.append(f"{self._clock()} ")
            stamped.append(part)
            self._fresh = part.endswith("\n")
        self._out.write("".join(stamped))
        return len(text)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - flush, fileno, encoding, …
        return getattr(self._out, name)


def _toplevel(folder: str) -> str:
    from axor_wrap.agents.repo import _git

    return _git(folder, "rev-parse", "--show-toplevel") if os.path.isdir(folder) else ""


def _native(path: str) -> str:
    """A folder as this system writes it: git answers ``C:/x`` on Windows."""
    return os.path.normpath(path) if IS_WINDOWS and path else path


def _under(path: str, root: str) -> bool:
    if IS_WINDOWS:
        path, root = (os.path.normcase(os.path.normpath(p)) for p in (path, root))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def repos_path() -> Path:
    return registry.base_dir() / "repos.json"


def _temp_root() -> str:
    import tempfile

    return tempfile.gettempdir()


def _temporary(folder: str) -> bool:
    """A folder in the system's temporary one (a job's scratch repository,
    an eval's copy): never a repository this machine serves."""
    tmp = os.path.normcase(os.path.realpath(_temp_root()))
    here = os.path.normcase(os.path.realpath(folder))
    return here == tmp or here.startswith(tmp + os.sep)


def _worktree(folder: str) -> bool:
    """A checkout made with ``git worktree add`` (an agent's, a tree run's):
    its ``.git`` is a file naming the main repository's ``worktrees/`` entry.
    The main checkout is the repository; these copies are not listed."""
    try:
        text = Path(folder, ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False                    # a directory (the main checkout), or none
    return "/worktrees/" in text.replace("\\", "/")


def _last_used(repos: list[str], records: list[dict[str, Any]]) -> list[str]:
    """The repositories, the one a session last ran in first; those with no
    session in the registry after them, as they were."""
    when: dict[str, float] = {}
    for rec in records:
        cwd = str(rec.get("cwd") or "")
        t = float(rec.get("updated") or rec.get("started") or 0)
        for r in repos:
            if cwd and _under(cwd, r) and t > when.get(r, 0):
                when[r] = t
    return sorted(repos, key=lambda r: -when.get(r, 0))


def known_repos(*, sessions: Callable[[], list[dict[str, Any]]] = registry.load_all,
                toplevel: Callable[[str], str] = _toplevel) -> list[Path]:
    """The repositories this machine serves: connect's, those remembered,
    and the one each agent session works in; only those still on disk, and
    no worktree but connect's own. The one a session last ran in comes first:
    the phone's New session lists them so."""
    from axor_wrap import connection

    try:
        seen = [str(r) for r in json.loads(repos_path().read_text(encoding="utf-8"))["repos"]]
    except (OSError, ValueError, KeyError, TypeError):
        seen = []
    found = list(seen)
    home = _native(connection.repo() or "")
    if home and home not in found:
        found.insert(0, home)
    records = sessions()
    for rec in records:
        cwd = str(rec.get("cwd") or "")
        if not cwd or any(_under(cwd, r) for r in found):
            continue
        top = _native(toplevel(cwd))
        if top and top not in found:
            found.append(top)
    out = [r for r in found if os.path.isabs(r) and os.path.isdir(r) and not _temporary(r)
           and (r == home or not _worktree(r))]
    if out != seen:
        # the host's heartbeat and the worker's both get here: a whole file or none
        with contextlib.suppress(OSError):
            repos_path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = repos_path().with_name(f".repos-{os.getpid()}-{threading.get_ident()}")
            tmp.write_text(json.dumps({"repos": out}), encoding="utf-8")
            os.replace(tmp, repos_path())
    return [Path(r) for r in _last_used(out, records)]


def machine_worker(http: Any, url: str, key: str, machine: str) -> Any:  # noqa: ANN401
    """The worker for the whole machine, reporting as ``machine``."""
    from axor_wrap import connection
    from axor_wrap.worker import Worker

    home = connection.repo()
    return Worker(http, Path(home) if home else None, plane_url=url, key=key,
                  machine=machine, repos=known_repos)


def _work(worker: Any, stop: threading.Event) -> None:  # noqa: ANN401
    """The worker's loop, started again after the plane failed it."""
    from axor_wrap.worker import WorkerError

    backoff = RETRY_FIRST_S
    while not stop.is_set():
        try:
            worker.loop()
        except Exception as exc:  # noqa: BLE001 - keep serving, say why
            _say(f"jobs: {exc}" if isinstance(exc, WorkerError) else
                 f"jobs: {type(exc).__name__}: {exc}")
            stop.wait(backoff)
            backoff = min(backoff * 2, RETRY_MAX_S)


def _stop_on_term() -> None:
    """A TERM (kill, a service manager) ends the daemon as Ctrl+C does: through
    its finally, which ends the programs it started. Without this Python dies
    at once and they run on, beside the ones the next daemon starts."""
    import signal

    def _interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _interrupt)


def main() -> int:
    from axor_wrap import connection
    from axor_wrap.machine import machine_id
    from axor_wrap.remote.host import Host
    from axor_wrap.worker import http_client

    sys.stderr = Stamped(sys.stderr)
    from axor_wrap.windows import ensure_wsl_interop

    ensure_wsl_interop()
    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        _say("not connected — run `axor-wrap connect <plane url> --key <key>` first")
        return 2
    from axor_wrap.remote import shim

    for path in shim.refresh():
        _say(f"shim {path} brought up to date")
    http = http_client(url, key)
    machine = machine_id()
    worker = machine_worker(http, url, key, machine)
    # one heartbeat for both halves: the host's would say no jobs
    host = Host(http, machine=machine, beat=worker.heartbeat)
    _say(f"machine {machine} on {url} · jobs: {', '.join(worker.kinds)} · repositories: "
         f"{', '.join(r['label'] for r in worker.repos()) or 'none yet'}")
    if connection.is_runner(url, key):
        from axor_wrap.issued import seal_fingerprint

        fp = seal_fingerprint(worker.seal_key())
        _say(f"team runner · seal key {fp or 'none (install axor-wrap[plane])'} — "
             f"compare with Settings → runners before accepting a new key there")
    stop = threading.Event()
    threading.Thread(target=_work, args=(worker, stop), name="axor-jobs", daemon=True).start()
    # the programs this machine signed a Start for, until the console's Stop
    from axor_wrap.agents import programs_here

    _stop_on_term()
    programs = threading.Thread(target=programs_here.run, name="axor-programs", daemon=True,
                                args=(programs_here.Programs(http), stop))
    programs.start()
    from axor_wrap import neighbours
    from axor_wrap.agents import factory

    # the pieces this computer does for colleagues' leads
    theirs = threading.Thread(target=neighbours.Serving(call=http).run, name="axor-neighbours", daemon=True, args=(stop,))
    theirs.start()
    line = factory.Factory(http)
    threading.Thread(target=factory.run, name="axor-factory", daemon=True, args=(line, stop)).start()
    # what a tool on this computer hands to it (axor_wrap.work): ~/.axor/work.sock
    from axor_wrap.work import api as work_api

    try:
        work = work_api.serve(line)
    except (OSError, RuntimeError) as exc:
        work = None
        _say(f"work from your tools is not taken: {exc}")
    from axor_wrap.agents import journal

    # each repository's journal of outside text, compacted once a day
    threading.Thread(target=journal.run, name="axor-journal", daemon=True, args=(stop,)).start()
    from axor_wrap.tools import report

    # the person's tools checked again when their version changed, once a day at most
    threading.Thread(target=report.run, name="axor-tools", daemon=True, args=(stop,)).start()
    # the console's "Pair a phone", for the browser on this machine only
    from axor_wrap.remote import local

    api = local.start(http, machine, url)
    if IS_WINDOWS:
        # this user's WSL daemon drives the Windows WezTerm through this one
        from axor_wrap.remote import wsl_bridge

        wsl_bridge.start(stop)
    try:
        host.run(stop)
    except KeyboardInterrupt:
        pass
    finally:
        import signal

        signal.signal(signal.SIGTERM, signal.SIG_IGN)   # a second TERM does not cut the cleanup short
        stop.set()
        programs.join(timeout=40)      # its runs end with it, not orphaned
        theirs.join(timeout=40)
        if api is not None:
            api.close()
        if work is not None:
            work.close()
    return 0
