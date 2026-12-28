"""Another tool does a piece of axor's work: the engine contract (outside-tools §11).

A lead's piece, or a whole issue (``single``), may be done by Gnomish, Legion or
a command named in the factory's settings instead of by one of axor's agents.
The keeper treats such a leaf as any leaf: a worktree from the lead's branch, a
share, a lease, Stop, and the lead's gate on what comes back. What the engine
says (its summary, its questions, its log) is outside text, and what it made is
a claim until the gate has run the check itself.

:func:`run_leaf` is the leaf's process: it starts the engine, looks at it every
20 seconds, carries its questions to the lead and the answers back, waits out a
quota, ends it on Stop, and leaves one commit in the worktree.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from axor_wrap import windows
from axor_wrap.windows import IS_WINDOWS, write_private

log = logging.getLogger("axor.engine")

# lowest first; `none` is a tool whose work axor does not take at all
LEVELS = ("none", "result", "contained", "per_call_in_box", "per_call")
NEEDED = "contained"                  # what the factory settings ask for when they say nothing
POLL_S = 20.0                         # between two looks at an engine
END_S = 10.0                          # a group told to end is killed after this
SAID = 4_000
KINDS = ("gnomish", "legion")         # an engine of its own; any other name is a command


# a lane of a swarm whose template is so named is run by that engine (outside-tools §11.1). The template
# itself says what the engine drives (axor-core reads only real runtimes there), so a ceiling holds it too
_TEMPLATE = re.compile(r"engine-([a-z][a-z0-9_-]{0,31})@[A-Za-z0-9][A-Za-z0-9._-]{0,31}")


def template_of(name: str) -> str:
    """The name of the template of a lane ``name`` runs."""
    return f"engine-{name}@1"


def of_template(template: str) -> str:
    """The engine a lane's template names ("": an agent of axor's runs it)."""
    m = _TEMPLATE.fullmatch(template or "")
    return m.group(1) if m else ""


class Refused(Exception):
    """An engine that may not do this piece, and why, in words for the lead."""


class Failed(Exception):
    """What an engine left cannot be taken: the piece failed, and why."""


@dataclass(frozen=True)
class Piece:
    """What the engine is to do: the share's name, the words, the files, the
    check, where it begins, and what the share gives it."""
    name: str
    does: str
    paths: tuple[str, ...]
    check: str
    base: str
    checkout: str                     # the person's clone: the one a tool registered
    task: str = ""                    # a name unique to this go at the piece
    minutes: int = 180
    tokens: int = 0                   # 0: the share above has no ceiling
    agents: int = 1


@dataclass(frozen=True)
class Ask:
    id: str
    text: str


@dataclass(frozen=True)
class Seen:
    """One look at an engine. ``state``: working, asks, done, failed, quota."""
    state: str
    asks: tuple[Ask, ...] = ()
    tokens: int | None = None         # None: the engine does not say
    log: str = ""
    why: str = ""
    retry_at: float = 0.0             # of a quota: when to try again
    final: bool = False               # of a failure: trying again changes nothing


@dataclass
class Handle:
    """An engine's run of one piece, kept on disk beside the leaf's process."""
    engine: str
    piece: Piece
    worktree: str
    home: str                         # its own folder under ~/.axor
    data: dict[str, Any] = field(default_factory=dict)
    proc: Any = None                  # the running group's leader, while there is one
    env: dict[str, str] = field(default_factory=dict, repr=False)    # never written down: keys are in it

    def save(self) -> None:
        write_private(Path(self.home) / "handle.json", {"engine": self.engine, "piece": asdict(self.piece),
                                                        "worktree": self.worktree, "data": self.data,
                                                        "pid": getattr(self.proc, "pid", 0) or 0})


class Engine(Protocol):
    name: str
    level: str                        # what holds while it works (§7)
    paid: str                         # api | subscription

    def ready(self, checkout: Path) -> str | None: ...       # None, or why not
    def start(self, piece: Piece, worktree: Path, env: Mapping[str, str]) -> Handle: ...
    def poll(self, h: Handle) -> Seen: ...
    def answer(self, h: Handle, ask: str, text: str) -> None: ...
    def again(self, h: Handle) -> None: ...                  # after a quota: the same work goes on
    def cancel(self, h: Handle) -> None: ...
    def finish(self, h: Handle, worktree: Path) -> str: ...  # the head it left


# ── which engine, and whether it may ──

def rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else 0


def holds(level: str, needed: str) -> bool:
    """Whether work at ``level`` may be taken where the settings ask for ``needed``."""
    return rank(level) >= rank(needed if needed in LEVELS else NEEDED) and level != "none"


def needed(settings: Mapping[str, Any]) -> str:
    outside = settings.get("outside") if isinstance(settings.get("outside"), Mapping) else {}
    level = outside.get("level", NEEDED)
    return level if level in LEVELS[1:] else NEEDED


def of(name: str, settings: Mapping[str, Any], checkout: str | Path) -> Engine:
    """The engine ``name`` as the settings set it up, for this checkout."""
    engines = settings.get("engines") if isinstance(settings.get("engines"), Mapping) else {}
    conf = engines.get(name)
    if not isinstance(conf, Mapping):
        raise Refused(f"no engine {name!r} is set up in this repository's factory settings"
                      + (f": there are {', '.join(sorted(engines))}" if engines else ""))
    if name == "gnomish":
        from axor_wrap.tools import gnomish

        return gnomish.Gnomish(conf, Path(checkout))
    if name == "legion":
        from axor_wrap.tools import legion

        return legion.Legion(conf, Path(checkout))
    from axor_wrap.tools import command

    return command.Command(name, conf)


def refusal(name: str, settings: Mapping[str, Any], checkout: str | Path, *, ready: bool = True) -> str:
    """Why ``name`` may not do a piece here ("": it may): not set up, not on,
    below the level the settings ask for, or not ready."""
    engines = settings.get("engines") if isinstance(settings.get("engines"), Mapping) else {}
    conf = engines.get(name)
    if not isinstance(conf, Mapping):
        return f"no engine {name!r} is set up in this repository's factory settings" + (
            f" (there are {', '.join(sorted(engines))})" if engines else "")
    if conf.get("on") is not True:
        if name == "legion":
            return ("Legion is not turned on in the factory settings. It runs on your own API keys, not the subscription; the "
                    "task and the repository's files go to your Hugging Face dataset; it has no licence and changes without "
                    "warning. Turn it on there once you have read that.")
        return f"the engine {name} is not turned on in the factory settings"
    try:
        engine = of(name, settings, checkout)
    except Refused as exc:
        return str(exc)
    want = needed(settings)
    if not holds(engine.level, want):
        return (f"{name} works at the level {engine.level}, and this repository asks for {want} at least: "
                + ("name `result` in the settings' outside.level to take work checked only at the end" if engine.level == "result"
                   else "connect it with axor's guard first (axor-wrap tools connect " + name + ")"))
    if ready and (why := engine.ready(Path(checkout))):
        return f"{name} is not ready: {why}"
    return ""


# ── what a check measured ──
# A check of a tool's level (`tools check gnomish|legion`), kept under ~/.axor
# where no agent's sandbox writes: a page an agent read cannot raise its level.

def _checks() -> Path:
    from axor_wrap.agents.sidecar import state_dir

    return state_dir() / "tools" / "engines.json"


def record_check(name: str, *, ok: bool, level: str, version: str, why: str = "") -> None:
    got = _json(_checks())
    got[name] = {"ok": ok, "level": level if ok else "none", "version": version, "why": why[:300], "ts": round(time.time())}
    write_private(_checks(), got)


def checked(name: str, version: str = "") -> dict[str, Any] | None:
    """The last check of ``name`` at ``version`` (any, when "")."""
    got = _json(_checks()).get(name)
    if not isinstance(got, dict) or (version and got.get("version") != version):
        return None
    return got


def measured(name: str, claimed: str, version: str) -> str:
    """The level that holds: a failed check lowers it to none until one passes;
    a passed one says what it measured, never more than the setup claims."""
    got = checked(name, version)
    if got is None:
        return claimed
    if not got.get("ok"):
        return "none"
    return min(claimed, str(got.get("level") or "none"), key=rank)


# ── what a leaf's process does ──

def clone_of(worktree: str | Path) -> str:
    """The repository's own checkout, which a worktree of it shares its objects and branches with."""
    from axor_wrap.agents import safe_git

    common = safe_git.run(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    common = os.path.realpath(common) if common else str(worktree)
    return str(Path(common).parent) if Path(common).name == ".git" else common


def task_name(program: str, piece: str, base: str, does: str = "") -> str:
    """A name Gnomish takes ([A-Za-z0-9_-]+): the same for a run of the same
    piece that begins again, another for new words (a round after an answer)."""
    import hashlib

    plain = re.sub(r"[^A-Za-z0-9_-]+", "-", piece).strip("-")[:40] or "piece"
    return f"axor-{plain}-{hashlib.sha256(f'{program} {piece} {base} {does}'.encode()).hexdigest()[:10]}"


def home_of(task: str) -> Path:
    """Its own folder, out of the agents' sandboxes' reach."""
    return Path.home() / ".axor" / "engines" / task


def group(argv: list[str] | str, *, cwd: str | Path, env: Mapping[str, str], out: Path) -> subprocess.Popen:
    """A tool's process, the leader of a group of its own: ended whole. POSIX: a
    session of its own. Windows: a process group of its own (Ctrl+C in the
    person's terminal does not reach it) and no window; a CLI named by its path
    or bare name is run as :func:`axor_wrap.windows.cli_argv` says (npm's
    ``.cmd`` shim as the script it wraps: no cmd.exe reads its words). A
    string is a command line as it is given to CreateProcess (Windows only)."""
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if IS_WINDOWS:
        how: dict[str, Any] = {"creationflags": windows.CREATE_NEW_PROCESS_GROUP | windows.CREATE_NO_WINDOW}
        argv = windows.cli_argv(argv) if isinstance(argv, list) else argv
    else:
        how = {"start_new_session": True}
    with open(out, "ab") as fh:
        proc = subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                **how)
    proc.axor_started = started_of(proc.pid)       # type: ignore[attr-defined]  # what it left is found by it (Windows)
    return proc


def started_of(pid: int) -> str:
    """When ``pid`` started, as words equal for the same process only ("": it
    does not run, or nobody says): what a later keeper tells it by."""
    if IS_WINDOWS:
        return str(windows.process_started(pid) or "")
    from axor_wrap.agents import proc_groups

    return proc_groups.started(pid)


def _kill_group(pid: int, started: str) -> None:
    """At once: the group ``pid`` leads (POSIX), or the tree it started
    (Windows: there by ``started``, also once ``pid`` itself ended)."""
    if IS_WINDOWS:
        windows.kill_tree(pid, int(started) if started.isdigit() else None)
        return
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)


def end_group(proc: Any, wait_s: float = END_S) -> None:  # noqa: ANN401
    """SIGTERM to its group, SIGKILL after ``wait_s``. Windows has no SIGTERM
    for a console process: its tree ends at once."""
    if proc is None:
        return
    pid = getattr(proc, "pid", 0) or 0
    if IS_WINDOWS:
        if pid > 0:
            _kill_group(pid, str(getattr(proc, "axor_started", "") or ""))
        with contextlib.suppress(Exception):
            proc.wait(2)
        return
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGTERM)
    until = time.monotonic() + wait_s
    while proc.poll() is None and time.monotonic() < until:
        time.sleep(0.1)
    _kill_group(pid, "")
    with contextlib.suppress(Exception):
        proc.wait(2)


def tail(path: Path, n: int = 2_000) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - n))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def commit_all(worktree: str | Path, piece: Piece, by: str) -> str:
    """Everything the engine changed in the worktree as one commit on its base:
    the gate, not this, decides what of it may go in."""
    from axor_wrap.agents.swarm_run import _LEAVINGS, git_in

    tree = Path(worktree)
    left_out = [f":(exclude,glob)**/{x.rstrip('/')}/**" if x.endswith("/") else f":(exclude,glob)**/{x}" for x in _LEAVINGS]
    git_in(tree, "add", "-A", "--", ".", *left_out)
    if git_in(tree, "diff", "--cached", "--quiet").returncode == 0:
        return git_in(tree, "rev-parse", "HEAD").stdout.strip()
    who = {f"GIT_{x}_{y}": v for x in ("AUTHOR", "COMMITTER") for y, v in (("NAME", f"axor ({by})"), ("EMAIL", "engine@axor.invalid"))}
    done = git_in(tree, "commit", "-q", "--no-verify", "-m", f"{piece.name}: done by {by}", env=who)
    if done.returncode:
        raise Failed(f"what {by} made could not be committed: {done.stderr.strip()[:300]}")
    return git_in(tree, "rev-parse", "HEAD").stdout.strip()


def outside_paths(changed: list[str], paths: tuple[str, ...]) -> list[str]:
    from axor_core.kernel.program_gate import matches

    return [f for f in changed if not matches(f, list(paths))]


def left(box: Path) -> None:
    """What a leaf's process that was killed left of its engine: its tool's
    group goes, and what the tool keeps of the run (Gnomish's boxes, a Legion
    swarm). ``box``: the leaf's folder, or the run's own."""
    at = _json(box / "engine.json").get("home") or str(box)
    got = _json(Path(at) / "group.json")
    pid, began = int(got.get("pgid") or 0), str(got.get("started") or "")
    # POSIX: the group, while its leader is the one noted; Windows: the tree it
    # started, the noted time telling its own processes from a later one's
    if pid > 1 and began and (IS_WINDOWS or started_of(pid) == began):
        _kill_group(pid, began)
    if got.get("engine") == "gnomish" and got.get("task"):
        from axor_wrap.tools import gnomish

        gnomish.remove_boxes(str(got["task"]))
    if got.get("engine") == "legion" and got.get("swarm"):
        from axor_wrap.tools import legion

        legion.stop(str(got["swarm"]), Path(at))
    (Path(at) / "group.json").unlink(missing_ok=True)


def _json(path: Path) -> dict[str, Any]:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


class _Stop:
    def __init__(self) -> None:
        self.asked = False

    def __call__(self, *_: Any) -> None:  # noqa: ANN401
        self.asked = True


def run_leaf(engine: Engine, piece: Piece, worktree: Path, env: Mapping[str, str], *, box: str = "", result: str = "",
             used: str = "", poll_s: float | None = None, clock: Callable[[], float] = time.time,
             stop: _Stop | None = None) -> int:
    """One piece through ``engine``, to a commit in ``worktree`` or to why not.
    ``box``: the lead's folder for questions (none: a question ends the run and
    goes to the person). ``used``: where its host counts tokens."""
    poll_s = float(os.environ.get("AXOR_ENGINE_POLL_S") or POLL_S) if poll_s is None else poll_s
    stop = stop or _Stop()
    with contextlib.suppress(ValueError):          # not the main thread: a test drives it
        signal.signal(signal.SIGTERM, stop)
    until = clock() + 60 * max(1, piece.minutes)
    said: dict[str, Any] = {"engine": engine.name, "level": engine.level, "paid": engine.paid, "outside": True, "tokens": None}

    def done(code: int, why: str, **more: Any) -> int:  # noqa: ANN401
        if result:
            write_private(Path(result), {**said, "why": why[:SAID], **more})
        return code

    def count(seen: Seen) -> None:
        if seen.tokens is None:
            return
        said["tokens"] = seen.tokens
        if box:
            with contextlib.suppress(OSError):
                write_private(Path(box) / "engine-usage.json", {"tokens": seen.tokens})
        if used:
            with contextlib.suppress(OSError):
                write_private(Path(used), {"turns": 0, "tokens": seen.tokens})

    def note(h: Handle) -> None:
        """Where a keeper finds what to end, should this process be killed."""
        pid = getattr(h.proc, "pid", 0) or 0
        began = str(getattr(h.proc, "axor_started", "") or "") or (started_of(pid) if pid else "")
        with contextlib.suppress(OSError):
            write_private(Path(h.home) / "group.json", {"engine": engine.name, "task": piece.task, "pgid": pid,
                                                        "started": began,
                                                        "swarm": str(h.data.get("swarm") or "")})
            if box:
                write_private(Path(box) / "engine.json", {"home": h.home})

    def nap(seconds: float) -> None:
        end = time.monotonic() + seconds
        while not stop.asked and time.monotonic() < end:
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))

    try:
        h = engine.start(piece, worktree, env)
    except (Refused, Failed) as exc:
        return done(1, f"{engine.name} could not begin: {exc}", final=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return done(1, f"{engine.name} could not begin: {str(exc)[:300]}")
    note(h)
    heard: set[str] = set()
    try:
        while True:
            if stop.asked:
                engine.cancel(h)
                return done(143, "it was stopped")
            seen = engine.poll(h)
            count(seen)
            if seen.state == "working":
                if clock() > until:
                    engine.cancel(h)
                    return done(1, f"{engine.name} was not done in time", final=True)
                nap(poll_s)
                continue
            if seen.state == "asks":
                ask = seen.asks[0] if seen.asks else Ask("", seen.why or f"{engine.name} waits for an answer")
                if not box:
                    return done(1, f"asks you: {ask.text}"[:SAID])
                write_private(Path(box) / f"say-{time.time_ns()}.json", {"question": f"{engine.name} asks: {ask.text}"[:SAID],
                                                                          "outside": True, "engine": True})
                text = _answer_of(Path(box), heard, stop, lambda: clock() > until)
                if text is None:
                    engine.cancel(h)
                    return done(143 if stop.asked else 1, "it was stopped" if stop.asked else "its question was not answered in time")
                engine.answer(h, ask.id, text)
                note(h)
                continue
            if seen.state == "quota":
                if seen.retry_at > until:
                    engine.cancel(h)
                    return done(1, f"{engine.name}'s account is held until after this piece's time: {seen.why}", unavailable=True)
                log.info("%s waits for its account until %s", engine.name, time.strftime("%H:%M", time.localtime(seen.retry_at)))
                nap(max(1.0, seen.retry_at - clock()))
                if not stop.asked:
                    engine.again(h)
                    note(h)
                continue
            if seen.state == "done":
                try:
                    head = engine.finish(h, worktree)
                except Failed as exc:
                    return done(1, str(exc), final=True)
                return done(0, (seen.why or f"{engine.name} says it is done") + (f" (head {head[:12]})" if head else ""))
            return done(1, seen.why or f"{engine.name} failed", final=seen.final)
    finally:
        with contextlib.suppress(OSError):
            (Path(h.home) / "group.json").unlink(missing_ok=True)
            if box:
                (Path(box) / "engine.json").unlink(missing_ok=True)


def _answer_of(box: Path, heard: set[str], stop: _Stop, late: Callable[[], bool]) -> str | None:
    """What the lead wrote to the engine's question: its next ``tell``."""
    while not stop.asked and not late():
        for f in sorted(box.glob("tell-*.json")):
            if f.name in heard:
                continue
            heard.add(f.name)
            got = _json(f)
            if str(got.get("text") or "").strip():
                return str(got["text"])
        time.sleep(0.2)
    return None


def leaf_main(workdir: str, task: Mapping[str, Any], result: str) -> int:
    """``swarm_run agent`` for a leaf an engine does (AXOR_ENGINE): a lead's
    piece, or the whole issue of ``single``."""
    from axor_wrap.agents import safe_git

    name = os.environ.pop("AXOR_ENGINE", "")
    conf = _loads(os.environ.pop("AXOR_ENGINE_SETTINGS", ""))
    box, used = os.environ.pop("AXOR_LEAD_BOX", ""), os.environ.pop("AXOR_USAGE", "")
    with contextlib.suppress(OSError):
        safe_git.pin(workdir)
    base = safe_git.run(workdir, "rev-parse", "HEAD").stdout.strip()
    checkout = str(conf.get("checkout") or clone_of(workdir))
    settings = {"engines": conf.get("engines") or {}, "outside": {"level": conf.get("level") or NEEDED}}
    does = str(os.environ.get("AXOR_ENGINE_DOES") or task.get("feature") or "")
    os.environ.pop("AXOR_ENGINE_DOES", None)
    piece = Piece(name=str(task.get("workstream") or "work"), does=does,
                  paths=tuple(str(p) for p in task.get("paths") or ["**"]), check=str(task.get("check") or ""), base=base,
                  checkout=checkout, task=task_name(str(task.get("program") or ""), str(task.get("workstream") or "work"), base, does),
                  minutes=int(conf.get("minutes") or 180), tokens=int(conf.get("tokens") or 0), agents=int(conf.get("agents") or 1))
    if why := refusal(name, settings, checkout, ready=False):
        if result:
            write_private(Path(result), {"why": why, "outside": False, "engine": name, "final": True})
        return 1
    left(home_of(piece.task))                       # a run of it that was killed
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AXOR_LIVE_", "AXOR_GATE_", "AXOR_LEAD_"))}
    return run_leaf(of(name, settings, checkout), piece, Path(workdir), env, box=box, result=result, used=used)


def _loads(text: str) -> dict[str, Any]:
    try:
        got = json.loads(text or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}
