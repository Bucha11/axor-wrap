"""The program gate runner (plan PG4, PG5) on a laptop that holds the
program's ``service: gate`` certificate.

Members' work reaches the program's **integration branch** (``program/<id>``)
only through here, one at a time (a merge train): for each member head, in
order,

1. the program's own rules on what it observed: the author holds the leg for
   its workstream, the work ran under the spec the program admitted, and its
   diff stays in the workstream's paths (or carries the owners' reviews);
2. merged onto the integration head in a scratch worktree: a conflict goes
   back to the member, naming the files;
3. the workstream's gates checked there, on the merged tree: each gate's
   world predicates (axor-eval's), ``tests_pass`` by the program's own check
   with no test lost since the integration head (a member's "gate reached"
   is a claim). What the author believed, when its session could be asked, is
   set against it (:func:`axor_core.kernel.route.gate_verdict`);
4. only then does the integration branch move. So it never breaks: two heads
   that pass alone and break together are caught on the second.

Main is reached only by the final PR, after the owner approves the final
commit (:func:`axor_core.kernel.route.may_end`).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from axor_wrap.agents import deps, limits, safe_git

log = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

# check(worktree, gate_id) -> (passed, what it saw)
Check = Callable[[Path, str], tuple[bool, str]]


@dataclass(frozen=True)
class Candidate:
    member: str
    workstream: str
    sha: str
    fetch: str = ""                       # where the gate fetches it by sha (a remote)
    reviewed_by: tuple[str, ...] = ()     # workstreams whose holders approved it
    spawn_digests: tuple[str, ...] = ()   # the spec digests its spawns named
    claimed: tuple[str, ...] = ()         # gates the member says it reached
    believes: bool | None = None          # its agent, asked after: the check passes (C3)
    on_course: bool | None = None         # ...and it names the workstream it was given


class NoWord(str):
    """Why a check says no when it could not tell of the work: it did not run,
    or did not end."""


@dataclass
class Outcome:
    candidate: Candidate
    merged: bool
    head: str
    reasons: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    cases: list[dict] = field(default_factory=list)
    # gate -> {reached, saw, verdict}: checked facts (the gate digest, C6)
    gates: dict[str, dict] = field(default_factory=dict)
    waits: str = ""              # it would go in, but merging is halted now
    # what is wrong is the work itself: a check that passes without it fails on
    # it alone. Not a conflict, nor a check that could not run
    wrong: bool = False


def _env() -> dict[str, str]:
    # a hook's GIT_DIR and the like would point git at another repository
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str, check: bool = True, **env: str) -> subprocess.CompletedProcess:
    # no hook fires: with a relative core.hooksPath it would be a member's own code
    argv, more = safe_git.command(repo, *args)
    return subprocess.run(argv, capture_output=True,
                          encoding="utf-8", errors="surrogateescape",
                          check=check, timeout=600, env={**_env(), **env, **more})


_adding = threading.Lock()


@contextmanager
def _checkout(repo: Path, rev: str) -> Iterator[Path]:
    """A worktree of ``rev`` of its own, gone afterwards."""
    tree = Path(tempfile.mkdtemp(prefix="program-gate-"))
    try:
        with _adding:                                 # git reads the others' while it makes one
            _git(repo, "worktree", "add", "--quiet", "--detach", str(tree), rev)
        safe_git.pin(tree)                            # before any code of a member's runs there
        yield tree
    finally:
        _git(repo, "worktree", "remove", "--force", str(tree), check=False)
        shutil.rmtree(tree, ignore_errors=True)
        safe_git.forget(tree)


def _names(out: str) -> list[str]:
    return [n for n in out.split("\0") if n]


# what of the owner's home a member's code sees: its toolchains, no other dotfile
# (keys, sign-ins, credentials, history); and under those, no keyring
_TOOLCHAINS = (".local", ".cache", ".cargo", ".rustup", ".nvm", ".pyenv", ".rbenv", ".volta",
               ".bun", ".deno", ".asdf", ".sdkman", ".m2", ".gradle", ".dotnet", ".ghcup", ".juliaup", ".goenv",
               ".nodenv", ".jenv", "go")
_KEYRINGS = (".local/share/keyrings", ".cargo/credentials", ".cargo/credentials.toml",
             ".gradle/gradle.properties", ".m2/settings.xml", ".local/share/fish/fish_history")
# the environment a check runs with: nothing else (no tokens, no AXOR_*, no GIT_*)
_KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "VIRTUAL_ENV")


def _shown(home: Path) -> list[Path]:
    return [e for e in sorted(home.iterdir()) if home.is_dir()
            and (not e.name.startswith(".") or e.name in _TOOLCHAINS)]


def sandboxed(command: list[str], tree: Path, *writes: Path, at: str = "") -> list[str] | None:
    """``command`` confined for running a member's code (PG4): the file
    system read-only but for ``tree``, ``writes`` and a scratch /tmp and home, the
    owner's dotfiles, sockets and mounted drives hidden, no network. A check
    runs offline: its toolchain is ready on this machine. ``at``: the folder of
    ``tree`` it runs in under one path for all (deps.AT). None when this
    machine has no sandbox to do it."""
    home = Path(os.environ.get("HOME") or Path.home())
    if shutil.which("bwrap"):
        argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                "--tmpfs", "/tmp", "--tmpfs", "/run", "--unshare-all", "--new-session",
                "--die-with-parent", "--tmpfs", str(home)]
        if Path("/var/run").resolve() != Path("/run"):
            argv += ["--tmpfs", "/var/run"]
        for mounted in ("/mnt", "/media", "/Volumes"):
            if Path(mounted).is_dir():
                argv += ["--tmpfs", mounted]
        for e in _shown(home):
            argv += (["--symlink", os.readlink(e), str(e)] if e.is_symlink()
                     else ["--ro-bind", str(e), str(e)])
        for k in _KEYRINGS:
            if (home / k).is_dir():
                argv += ["--tmpfs", str(home / k)]
            elif (home / k).exists():
                argv += ["--ro-bind", "/dev/null", str(home / k)]
        for w in writes:
            argv += ["--bind", str(w), str(w)]
        argv += ["--bind", str(tree), str(tree)]
        if at:
            argv += ["--bind", f"{tree}{at}", deps.AT]
        return [*argv, "--chdir", deps.AT if at else str(tree), "--", *command]
    if shutil.which("sandbox-exec"):
        real, tmp = tree.resolve(), Path(tempfile.gettempdir()).resolve()
        hidden = [e for e in home.iterdir() if e not in _shown(home)] if home.is_dir() else []
        hidden += [home / "Library", *(home / k for k in _KEYRINGS), Path("/Volumes")]
        deny = " ".join(f'(subpath "{h.resolve()}")' for h in hidden)
        profile = ("(version 1)(allow default)(deny network*)"
                   f'(deny file-write* (require-not (require-any (subpath "{real}") '
                   f'(subpath "{tmp}") (subpath "/private/tmp") (subpath "/dev"))))'
                   f"(deny file-read* {deny})")
        return ["sandbox-exec", "-p", profile, *command]
    return None


def cannot_start(command: list[str], checkout: Path) -> str | None:
    """Why a program's check could never run here, or None. Said before the
    program is signed: no agent can mend it, and each would be sent back for it.
    Only what is missing is looked for; the check itself may fail for now."""
    from itertools import groupby

    if deps.BETWEEN in command or "&&" in command:
        parts = [list(g) for end, g in groupby(command, lambda t: t in (deps.BETWEEN, "&&", "||", ";")) if not end]
        # one named by a path may be READY's to bring, or under a folder it went to
        return next((why for p in parts if (exe := (deps.programs(p) or ["cd"])[0]) != "cd"
                     and ("/" not in exe or exe.startswith("/")) and (why := cannot_start(p[p.index(deps.programs(p)[0]):], checkout))), None) \
            if parts else "the check is empty"
    if not command:
        return "the check is empty"
    exe, module = command[0], ""
    if "python" in Path(exe).name and command[1:2] == ["-m"] and len(command) > 2:
        module = command[2]
    if "/" in exe and not exe.startswith("/") and subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", exe], cwd=checkout,
            capture_output=True, check=False).returncode:
        return f"the check runs {exe}, which is not committed in the repository: give its absolute path"
    if not exe.startswith("/") and "/" in exe:
        return None                              # in the tree each check gets
    with tempfile.TemporaryDirectory() as empty:
        def runs(argv: list[str]) -> bool:
            confined = sandboxed(argv, Path(empty))
            return confined is None or subprocess.run(
                confined, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                env=_check_env(True), check=False).returncode == 0
        if not runs(["sh", "-c", 'command -v -- "$1"', "sh", exe]):
            return (f"the check's program {exe} is not found in the sandbox it runs in "
                    "(files under /tmp and hidden folders of your home are not seen there)")
        if module and not runs([exe, "-c", "import sys, importlib.util as u; "
                                "sys.exit(u.find_spec(sys.argv[1].split('.')[0]) is None)", module]):
            return f"{exe} has no module {module}: name the Python the project's tests run with"
    return None


def _check_env(sandbox: bool, tree: Path | None = None, *, ready: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _KEEP_ENV} if sandbox else _env()
    if sandbox:                                  # the sandbox's own scratch
        env["TMPDIR"] = "/tmp" if shutil.which("bwrap") else tempfile.gettempdir()
    if ready is not None:
        env.update({k: v for k, v in deps.env(deps.HOME).items() if k != "HOME"})
    if tree is not None:
        # a project installed editable names the owner's checkout: the tree's comes first
        env["PYTHONPATH"] = os.pathsep.join(
            [*_packages(tree), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])])
    return env


def _packages(tree: Path) -> list[str]:
    """Where the Python projects of ``tree`` keep their packages: its own
    ``src`` and root, and those of the projects in it (a monorepo's)."""
    roots = [tree]
    for folder, inner, names in os.walk(tree):
        deep = len(Path(folder).relative_to(tree).parts)
        inner[:] = [] if deep >= 3 else sorted(
            d for d in inner if not d.startswith(".") and d != "node_modules")
        if deep and {"pyproject.toml", "setup.py", "setup.cfg"} & set(names):
            roots.append(Path(folder))
    return [str(p) for r in roots[:50] for p in ((r / "src", r) if (r / "src").is_dir() else (r,))]


# every pytest process of a check says that it started and what came of each
# test, in files of its own: one cut short started and reported nothing
_REPORTER = """
import os
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))

@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if hasattr(config, "workerinput"):
        return
    name = os.path.join(HERE, f"{os.getpid()}-{id(config)}")
    open(name + ".started", "w").close()
    if not getattr(config.option, "xmlpath", None):
        config.option.xmlpath = name + ".xml"
    config._axor_done = name + ".done"

@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    if hasattr(config, "_axor_done"):
        open(config._axor_done, "w").close()
"""
_PLUGIN = "axor_gate_report"


def _reports(io: Path) -> tuple[dict, int]:
    """What every pytest process of a check reported, and how many ended before they did."""
    try:
        from axor_eval.world import predicates as wp
    except ImportError:
        return {}, 0
    cases: dict = {}
    for path in sorted(io.glob("*.xml")):
        for key, got in (wp._report(path) or {}).items():
            cases.setdefault(key, []).extend(got)
    return cases, len(list(io.glob("*.started"))) - len(list(io.glob("*.done")))


def _eval_sandbox(ready: Path | None = None) -> list[str] | None:
    """:func:`sandboxed` as axor-eval's runner takes it: an argv put before
    each command, ``{dir}`` the run's own directory (the command runs in its
    ``co``), the environment emptied of everything a check does not need."""
    argv = sandboxed(deps.laid([], ready), Path("{dir}"), at="/co" if ready else "")
    if argv is None:
        return None
    if argv[0] == "bwrap" and not ready:
        argv[argv.index("--chdir") + 1] = "{dir}/co"
    return ["env", "-i", *(f"{k}={v}" for k, v in _check_env(True, ready=ready).items()), *argv]


def _telling(said: str) -> str:
    """The first lines that name a failure, and the last ones: some tools end
    with their summary, others with a link to their manual."""
    lines = [x.strip()[:200] for x in re.sub(r"\x1b\[[0-9;]*m", "", said).splitlines() if x.strip()]
    named = [x for x in lines[:-3] if re.search(r"\b(error|failed|failures?|exception|expected)\b", x, re.IGNORECASE)]
    return " | ".join([*named[:3], *lines[-3:]])


KEPT = 64                     # checks of heads whose turn is still to come
CHECK_S = 1800                # a check still running then hangs


def command_check(command: list[str], *, sandbox: bool = True) -> Check:
    """A gate is the program's own command, run in the merged tree (its tests):
    a member's code, so in a sandbox unless the program says otherwise."""
    def check(tree: Path, gate: str, report: Path | None = None) -> tuple[bool, str]:
        """``report``: a folder where pytest, if the command runs it, says what ran."""
        from axor_wrap.agents.try_out import _LIMITED, _ends

        first, own = deps.split(command)
        try:
            ready = deps.prepared(first, tree)
        except (deps.NotReady, OSError, subprocess.SubprocessError) as exc:
            return False, NoWord(f"{gate}: the dependencies could not be got ready: {exc}")
        limited = [*_LIMITED, *deps.laid(own, ready)]
        argv = sandboxed(limited, tree, *([report] if report else []), at="/." if ready else "") if sandbox else limited
        if argv is None:
            return False, NoWord(f"{gate}: no sandbox here (bwrap or sandbox-exec) to run a "
                                 "member's code in; the program's ceiling asks for one")
        env = _check_env(sandbox, tree, ready=ready)
        if report is not None:
            (report / f"{_PLUGIN}.py").write_text(_REPORTER, encoding="utf-8")
            env["PYTEST_ADDOPTS"] = f"-p {_PLUGIN}"
            env["PYTHONPATH"] += os.pathsep + str(report)
        try:
            with limits.check_slot(), tempfile.TemporaryFile() as out:
                done = subprocess.run(argv, cwd=tree, stdin=subprocess.DEVNULL, stdout=out,
                                      stderr=subprocess.STDOUT, timeout=CHECK_S, env=env, check=False)
                said = _ends(out).strip()
        except subprocess.TimeoutExpired:
            return False, NoWord(f"{gate}: the check did not end in {CHECK_S // 60} minutes: something in it hangs")
        except (OSError, subprocess.SubprocessError) as exc:
            return False, NoWord(f"{gate}: the check did not run ({exc})")
        killed = done.returncode in (137, -9)
        if killed:
            said += "\nerror: it was killed, most likely because it took too much memory"
        if report is not None and done.returncode and f'"{_PLUGIN}"' in said:
            return check(tree, gate)             # a Python of its own that takes no plugin
        saw = f"{gate}: exit {done.returncode}: {_telling(said)}"
        return done.returncode == 0, NoWord(saw) if killed else saw
    check.reports = True                         # it takes ``report``
    return check


# what decides which tests run, wherever it lives, and tests this gate cannot read
_RUNNERS = frozenset({"conftest.py", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg",
                      "pyproject.toml", "sitecustomize.py", "usercustomize.py", "noxfile.py",
                      "Makefile", "package.json"})
_OTHER_TESTS = re.compile(r"(?:_test\.(?:go|dart|exs|cc|cpp)|[._](?:test|spec)\.[cm]?[jt]sx?|_(?:spec|test)\.rb"
                          r"|Tests?\.(?:java|kt|cs|swift|php))$|(?:^|/)(?:tests?|__tests__|spec)/")


def _weakening(repo: Path, base: str, head: str):  # noqa: ANN202 - axor-eval's Weakening
    """axor-eval's ``tests_not_weakened`` from ``base`` to ``head``; None
    when the axor-eval here is missing or has no gate runner."""
    try:
        from axor_eval.world import predicates as wp
        from axor_eval.world.weakening import tests_not_weakened
    except ImportError:
        return None
    return tests_not_weakened(
        wp.wt._files(repo, base), wp.wt._files(repo, head),
        lambda rev, path: wp._show(repo, base if rev == "base" else head, path))


class ProgramGateRunner:
    def __init__(self, program, repo: Path, check: Check, *,  # noqa: ANN001
                 holder: Callable[[str], str | None],
                 admitted: Callable[[str], str | None]) -> None:
        self.program, self.repo, self.check = program, repo, check
        self.holder, self.admitted = holder, admitted
        # gates whose work is in: their owner's own checks hold on every later head too
        self.reached: Callable[[], Iterable[str]] = tuple
        self.halted: Callable[[Candidate], str] = lambda _c: ""      # why nothing of it merges now
        # commit -> what pytest reported of the check there, how many runs of it were cut short
        self._seen: dict[str, tuple[dict, int]] = {}
        # (commit, gate) -> what the check said there and pytest's report, run ahead of its turn
        self._ahead: dict[tuple[str, str], tuple[tuple[bool, str], tuple[dict, int] | None]] = {}
        self._sound: dict[str, bool] = {}    # a head -> whether the program's check passes there
        self._last: tuple = ()               # (commit, gate, what the check said): the last one run
        self.branch = program.integration_branch

    def head(self) -> str:
        return _git(self.repo, "rev-parse", f"refs/heads/{self.branch}").stdout.strip()

    def behind(self, ref: str) -> bool:
        return _git(self.repo, "merge-base", "--is-ancestor", self.head(), ref,
                    check=False).returncode == 0

    def forward(self, ref: str) -> None:
        new = _git(self.repo, "rev-parse", f"{ref}^{{commit}}").stdout.strip()
        _git(self.repo, "update-ref", f"refs/heads/{self.branch}", new, self.head(), check=False)

    def has(self, sha: str) -> bool:
        """Whether the integration branch holds ``sha``: there is nothing to review."""
        return bool(_SHA.fullmatch(sha)) and _git(
            self.repo, "merge-base", "--is-ancestor", sha, self.head(),
            check=False).returncode == 0

    def changed(self, sha: str) -> list[str]:
        """What ``sha`` changed since it left the integration branch; none
        when it is not here, or is in."""
        base = _git(self.repo, "merge-base", self.head(), sha, check=False).stdout.strip() \
            if _SHA.fullmatch(sha) else ""
        return _names(_git(self.repo, "diff", "--no-renames", "--name-only", "-z", f"{base}..{sha}",
                           check=False).stdout) if base else []

    def notes(self, sha: str, fetch: str = "") -> list[str]:
        """What a reviewer of ``sha`` looks at closely: changes to tests, and
        to the code around them, since it left the integration branch."""
        if _SHA.fullmatch(sha) and fetch and not fetch.startswith("-"):
            _git(self.repo, "fetch", "--quiet", "--", fetch, sha, check=False)
        base = _git(self.repo, "merge-base", self.head(), sha, check=False).stdout.strip() \
            if _SHA.fullmatch(sha) else ""
        if not base:
            return ["what it changes around the tests could not be read here: look for it yourself"]
        weak = _weakening(self.repo, base, sha)
        said = list(weak.weakened) if weak is not None else []
        for line in _git(self.repo, "diff", "--no-renames", "--name-status", "-z",
                         f"{base}..{sha}", check=False).stdout.split("\0")[1::2]:
            if any(w.startswith(line) for w in said):
                continue
            if Path(line).name in _RUNNERS or line.endswith(".pth"):
                said.append(f"{line}: which tests run, or how, may have changed")
            elif not line.endswith(".py") and _OTHER_TESTS.search(line):
                said.append(f"{line}: a test, or its data, changed or is gone")
        return said[:20]

    def train(self, candidates: Iterable[Candidate]) -> list[Outcome]:
        out = []
        for c in candidates:
            try:
                out.append(self.one(c))
            except (OSError, subprocess.SubprocessError) as exc:
                log.exception("the gate failed on %s", c.sha)
                out.append(Outcome(c, False, self.head(), [f"the gate failed: {exc}"]))
        return out

    def ahead(self, candidates: Iterable[Candidate]) -> None:
        """The program's check on the heads the next few candidates would
        make, at the same time. Each still takes its turn in ``one``, which
        judges it as ever and only finds the answer there; when one before it
        is refused, its head is another commit and is checked then."""
        heads = []                           # what is known of a head already stays
        if not self.program.ceiling.sandbox:
            return
        with _checkout(self.repo, self.head()) as tree:
            for c in candidates:
                ws = self.program.workstreams.get(c.workstream)
                if ws is None or not _SHA.fullmatch(c.sha) or c.fetch.startswith("-"):
                    continue
                if c.fetch:
                    _git(self.repo, "fetch", "--quiet", "--", c.fetch, c.sha, check=False)
                if self._merge(tree, c).returncode:
                    _git(tree, "merge", "--abort", check=False)
                    continue
                heads.append((_git(tree, "rev-parse", "HEAD").stdout.strip(), ws.gates[0]))
        with ThreadPoolExecutor(limits.CHECKS) as at_once:
            for at, got in zip(heads, list(at_once.map(lambda h: self._own(h[1], h[0]), heads)), strict=True):
                self._ahead[at] = got, self._seen.pop(at[0], None)

    def _merge(self, tree: Path, c: Candidate) -> subprocess.CompletedProcess:
        """Dated by its head: the same merge is the same commit whenever it is made."""
        when = _git(self.repo, "show", "-s", "--format=%cI", c.sha, check=False).stdout.strip()
        return _git(tree, "-c", "user.name=program gate", "-c", "user.email=gate@axor.invalid",
                    "merge", "--no-ff", "--no-edit", "-m", f"{c.member}: {c.workstream} ({c.sha[:12]})", c.sha,
                    check=False, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)

    def _held_out(self, p, gate_id: str, head: str) -> tuple[bool, str]:  # noqa: ANN001
        """The owner's own check, held out from the author, on ``head``."""
        said = str(p.args["check"])
        with _checkout(self.repo, head) as tree:
            holds, why = command_check(shlex.split(said), sandbox=self.program.ceiling.sandbox
                                       )(tree, gate_id)
        return holds, "the owner's check passes" if holds else type(why)(f"{why} (the owner's check: {said[:300]})")

    def _own(self, gate_id: str, head: str, *, keep: bool = False) -> tuple[bool, str]:
        """The program's check on ``head``, in a checkout no other check wrote
        to; pytest's own report of it is kept. ``keep``: what it said too, for
        the head's own turn."""
        if (head, gate_id) in self._ahead:
            got, report = self._ahead[(head, gate_id)] if keep else self._ahead.pop((head, gate_id))
            if report is not None:
                self._seen[head] = report
            return got
        if keep:
            got = self._own(gate_id, head)
            self._ahead[(head, gate_id)] = got, self._seen.get(head)
            for old in list(self._ahead)[:-KEPT]:
                del self._ahead[old]
            return got
        if not getattr(self.check, "reports", False):
            with _checkout(self.repo, head) as tree:
                return self.check(tree, gate_id)
        if self._last[:1] == (head,):            # one command for every gate: the same commit, the same answer
            _, gate, (passed, saw) = self._last
            return passed, type(saw)(f"{gate_id}{saw.removeprefix(gate)}")
        with _checkout(self.repo, head) as tree:
            io = Path(tempfile.mkdtemp(prefix="program-report-"))
            try:
                got = self.check(tree, gate_id, io)
                self._seen[head] = _reports(io)
                self._last = head, gate_id, got
                return got
            finally:
                shutil.rmtree(io, ignore_errors=True)

    def _passes(self, head: str) -> bool:
        """Whether the program's check passes on what is in already: where it
        does not, it says nothing of the work that comes."""
        if head not in self._sound:
            self._sound[head] = self._own(self.program.route.gates[0].id, head)[0]
        return self._sound[head]

    def _ran(self, gate_id: str, base: str, head: str, extra: dict) -> str:
        """Every test seen to pass at ``base`` is seen to pass at ``head``, by
        the runner's own report, not its exit code alone; else why not."""
        if base not in self._seen:
            self._own(gate_id, base)
        (was, cut), (now, cut_now) = self._seen.get(base, ({}, 0)), self._seen.get(head, ({}, 0))
        if cut_now > cut:
            return NoWord("the suite ended before its report: it showed nothing")

        def passed(cases: dict) -> dict[str, int]:
            out: dict[str, int] = {}             # a test's name -> in how many classes it passed
            for (_c, n), got in cases.items():
                out[n] = out.get(n, 0) + all(o == "passed" for o, _ in got)
            return out

        before, after, became = passed(was), passed(now), extra.get("became") or {}
        gone = [n for n in extra.get("names") or () if after.get(n, 0) < before.get(n, 0)
                and not (n in became and (not became[n] or after.get(became[n], 0)))]
        return f"tests that passed before did not run and pass: {', '.join(gone[:5])}" if gone else ""

    def _gate(self, gate_id: str, base: str, head: str, *, lost: bool = True,
              keep: bool = False) -> tuple[bool, str]:
        """The gate's predicates at ``head``, merged onto ``base``: all hold,
        and what was seen. ``lost``: no test was lost since ``base`` either;
        ``keep``: as in ``_own``."""
        saw = []
        for p in self.program.route.gate(gate_id).world:
            if p.kind == "tests_pass" and p.args.get("check"):
                holds, why = self._held_out(p, gate_id, head)
                if not holds:
                    return False, why
                saw.append(why)
                continue
            own = p.kind == "tests_pass" and not p.args.get("command")
            holds, why = self._own(gate_id, head, keep=keep) if own else (True, "")
            if holds and (lost or not own):
                got, seen = self._world(p, base, head, own, gate_id)
                holds, why = got, type(seen)(f"{why}; {seen}" if why else f"{gate_id}: {seen}")
            saw.append(why)
            if not holds:
                return False, why
        return True, "; ".join(saw)

    def _world(self, p, base: str, head: str, own: bool,  # noqa: ANN001
               gate_id: str) -> tuple[bool, str]:
        if own:
            if p.args.get("weakening_ok") is True:
                return True, "losing tests is allowed"
            weak = _weakening(self.repo, base, head)
            if weak is None:                 # the check itself ran: said, not refused
                return True, ("tests lost are not looked for: axor-eval here is missing "
                              "or too old")
            lost = weak.extra["lost"]
            if lost:
                return False, "tests lost: " + "; ".join(lost[:5])
            hidden = self._ran(gate_id, base, head, weak.extra)
            if hidden:
                return False, hidden
            return True, ("no test lost" if weak.holds
                          else "no test lost, but look at: " + "; ".join(weak.weakened[:3]))
        try:
            from axor_eval.world import predicates as wp
        except ImportError:
            return False, NoWord(f"{p.kind} needs axor-eval with its gate runner here")
        if p.refs():
            return False, f"{p.kind}: a program's gate binds no outputs"
        confined = self.program.ceiling.sandbox
        got = asyncio.run(wp.evaluate(p.kind, wp.World(
            self.repo, head, base, sandbox=_eval_sandbox() if confined else None,
            same_user_ok=not confined), p.args))
        return got.holds, f"{p.kind}: {got.reason}"

    def one(self, c: Candidate) -> Outcome:
        return self.group([c])[0]

    def look(self, c: Candidate) -> Outcome:
        """What the gate says of a head before anybody is asked to review it:
        nothing merges, and what a review may still allow is not held against
        it. What the check said is there when its turn comes (``_own``)."""
        return self.group([c], look=True)[0]

    def _stands(self, c: Candidate, head: str, *, look: bool = False) -> Outcome:
        """The program's own rules on ``c``, before anything is merged or run:
        reasons, merged already, or neither: it may be tried."""
        from axor_core.kernel import program_gate as rules

        out = Outcome(c, False, head)
        if c.workstream not in self.program.workstreams:
            out.reasons.append(f"no workstream {c.workstream}")
            return out
        if self.holder(c.workstream) != c.member:
            out.reasons.append(f"{c.member} does not hold {c.workstream} now")
        digest = self.admitted(c.member)
        why = rules.spec_admitted(digest or "", c.spawn_digests) if digest else \
            f"{c.member} is not admitted"
        if why:
            out.reasons.append(why)
        if not _SHA.fullmatch(c.sha) or c.fetch.startswith("-"):
            out.reasons.append("a head is named by its full commit id, from a plain remote")
        if out.reasons:
            return out
        if c.fetch and _git(self.repo, "fetch", "--quiet", "--", c.fetch, c.sha,
                            check=False).returncode != 0:
            out.reasons.append(f"{c.sha} could not be fetched from {c.fetch}")
            return out
        if _git(self.repo, "cat-file", "-e", f"{c.sha}^{{commit}}", check=False).returncode:
            out.reasons.append(f"no commit {c.sha}")
            return out
        base = _git(self.repo, "merge-base", head, c.sha, check=False).stdout.strip()
        if not base:
            out.reasons.append(f"{c.sha} shares no history with {self.branch}")
            return out
        if base == c.sha:
            # merged before, then a crash before it was written down: it is in
            out.merged = any(c.sha in line.split()[1:] for line in _git(
                self.repo, "log", "--merges", "--format=%P", head).stdout.splitlines())
            if not out.merged:
                out.reasons.append("no change was made")
            return out
        changed = _names(_git(self.repo, "diff", "--no-renames", "--name-only", "-z",
                              f"{base}..{c.sha}").stdout)
        out.reasons.extend(rules.ownership(self.program, c.workstream, changed,
                                           tuple(self.program.workstreams) if look else c.reviewed_by))
        return out

    def group(self, cs: list[Candidate], *, tries: int = 3, look: bool = False) -> list[Outcome]:
        """All of ``cs`` onto the integration head, checked together: all go in
        or none does. One that may not be tried, or does not merge onto those
        before it, says so and is left out of it. ``look``: nothing goes in."""
        from axor_core.kernel import program_gate as rules
        from axor_core.kernel.route import gate_verdict

        head = self.head()
        outs = [self._stands(c, head, look=look) for c in cs]
        if not any(not o.reasons and not o.merged for o in outs):
            return outs
        with _checkout(self.repo, head) as tree:
            on = []                                   # those that are in the merged tree
            for out in outs:
                if out.reasons or out.merged:
                    continue
                merged = self._merge(tree, out.candidate)
                if merged.returncode == 0:
                    on.append(out)
                    continue
                out.conflicts = _names(_git(tree, "diff", "--name-only", "-z",
                                            "--diff-filter=U", check=False).stdout)
                out.reasons.append("it does not merge onto the integration head: "
                                   + (", ".join(out.conflicts) or merged.stderr.strip()[:200])
                                   + (f" (with {_and(o.candidate.workstream for o in on)})" if on else ""))
                _git(tree, "merge", "--abort", check=False)
            if not on:
                return outs
            new = _git(tree, "rev-parse", "HEAD").stdout.strip()   # before any check runs
            bad: list[str] = []
            theirs = {g for o in on for g in self.program.workstreams[o.candidate.workstream].gates}
            for out in on:
                c = out.candidate
                for gate in self.program.workstreams[c.workstream].gates:
                    passed, saw = self._gate(gate, head, new, keep=look)
                    out.gates[gate] = {"reached": passed, "saw": saw[:500], "verdict":
                                       gate_verdict(passed, c.believes, c.on_course)}
                    if not passed:
                        out.reasons.append(saw)
                        bad.append(saw)
                    case = rules.claim_case(c.member, gate, gate in c.claimed, passed, c.sha, saw)
                    if case and not look and len(cs) == 1:       # of a group, each was judged alone before
                        out.cases.append(dict(case))
            for gate in sorted({g.id for g in self.program.route.gates} & set(self.reached()) - theirs) \
                    if not bad else ():
                for p in self.program.route.gate(gate).world:
                    if p.kind == "tests_pass" and p.args.get("check"):
                        holds, why = self._held_out(p, gate, new)
                        # one its owner changed since may fail on what is in already
                        if not holds and self._held_out(p, gate, head)[0]:
                            bad.append(type(why)(f"it breaks what {gate} did: {why}"))
            if len(cs) == 1 and bad and not any(isinstance(w, NoWord) for w in bad):
                on[0].wrong = self._passes(head)
            if bad or look:
                for out in on:                        # together or not at all
                    out.reasons.extend(w for w in dict.fromkeys(bad) if w not in out.reasons)
                return outs
            # said while the checks ran
            if waits := next((w for o in on if (w := self.halted(o.candidate))), ""):
                for out in on:
                    out.waits = waits
                return outs
            # only now, and only if nobody moved it meanwhile
            if _git(self.repo, "update-ref", f"refs/heads/{self.branch}", new, head,
                    check=False).returncode != 0:
                if tries > 1:                # not the member's doing: on the new head
                    return self.group(cs, tries=tries - 1)
                for out in on:
                    out.reasons.append(f"{self.branch} moved while this was checked")
                return outs
            for out in on:
                out.merged, out.head = True, new
                log.info("%s's %s merged into %s at %s", out.candidate.member, out.candidate.workstream,
                         self.branch, new)
            self._seen = {new: self._seen[new]} if new in self._seen else {}   # the next one's base
            self._sound = {new: True}
            return outs


def _and(names: Iterable[str]) -> str:
    return ", ".join(sorted(names))
