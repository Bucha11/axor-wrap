"""What a project's check needs before it can run, for any language.

A check is ``READY :: CHECK``: READY gets the dependencies and may use the
network (``npm ci``, ``dotnet restore``, ...), CHECK runs without it. What
READY left is kept and laid into every clean checkout the check runs in, until
a file that names dependencies changes. READY runs a member's code with a
network, so it sees nothing of the owner's home but toolchains."""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

BETWEEN = "::"
AT = "/tmp/axor-work"                   # one path in every sandbox: some tools write their own into what they make
HOME = "/tmp/axor-home"
READY_S = 1800
KEPT = 12                               # prepared sets; the least used go first
_NAMES = re.compile(
    r"(package(-lock)?\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-(lock|workspace)\.yaml|bun\.lockb?|\.npmrc|\.yarnrc(\.yml)?"
    r"|\.nvmrc|deno\.(jsonc?|lock)|requirements[^/]*\.(txt|in)|pyproject\.toml|uv\.lock|poetry\.lock|Pipfile(\.lock)?|setup\.(py|cfg)"
    r"|go\.(mod|sum|work)|Cargo\.(toml|lock)|rust-toolchain(\.toml)?|pom\.xml|[^/]*\.gradle(\.kts)?|gradle\.properties"
    r"|gradle-wrapper\.properties|[^/]*\.versions\.toml|build\.sbt|[^/]*\.(cs|fs|vb|vcx)proj|[^/]*\.slnx?|Directory\.[^/]*\.props"
    r"|packages\.(config|lock\.json)|nuget\.config|global\.json|Gemfile(\.lock)?|[^/]*\.gemspec|composer\.(json|lock)|mix\.(exs|lock)"
    r"|rebar\.(config|lock)|Package\.(swift|resolved)|Podfile(\.lock)?|pubspec\.(yaml|lock)|[^/]*\.cabal|stack\.yaml(\.lock)?"
    r"|dune-project|[^/]*\.patch|[^/]*\.opam|(Project|Manifest)\.toml|CMakeLists\.txt|conanfile\.[^/]*|vcpkg\.json|Makefile|flake\.(nix|lock)"
    r"|DESCRIPTION|cpanfile|[^/]*\.rockspec|[^/]*\.prisma)", re.IGNORECASE)
# built from the code itself, not from what it depends on: made anew by each check
_BUILT = {"target", "build", "out", "bin", "dist", "coverage", "__pycache__", ".pytest_cache"}
# toolchains in the owner's home that READY sees, by their folders of programs
_TOOLS = (".nvm", ".pyenv", ".rbenv", ".volta", ".bun", ".deno", ".asdf", ".sdkman", ".rustup", ".cargo/bin", ".dotnet",
          ".ghcup", ".juliaup", ".goenv", ".nodenv", ".jenv", "go/bin", ".local/bin", ".local/lib", ".local/share/uv/python",
          ".local/share/uv/tools", ".local/share/pipx", ".local/share/pypoetry", ".local/share/mise", ".local/share/fnm", ".local/share/pnpm")
_HIDDEN = ".dotnet/corefx"               # among them: certificates with their keys
_NAMED = ("JAVA_HOME", "DOTNET_ROOT", "GOROOT", "ANDROID_HOME")
_NODE = {"npm", "pnpm", "yarn", "bun"}
_ROOTS = {"RUSTUP_HOME": ".rustup", "PYENV_ROOT": ".pyenv", "RBENV_ROOT": ".rbenv", "VOLTA_HOME": ".volta",
          "NODENV_ROOT": ".nodenv", "GOENV_ROOT": ".goenv", "ASDF_DATA_DIR": ".asdf"}


_SETS = re.compile(r"[A-Za-z_]\w*=")


class NotReady(Exception):
    """READY failed; its words say why."""


def split(command: list[str]) -> tuple[str, list[str]]:
    """(READY as a shell line or "", CHECK as an argv)."""
    ready, check = "", command
    if BETWEEN in command:
        at = command.index(BETWEEN)
        ready, check = _line(command[:at]), command[at + 1:]
    return ready, ["sh", "-c", _line(check)] if {"&&", "||", ";"} & set(check) or _SETS.match((check or [""])[0]) else check


def _line(tokens: list[str]) -> str:
    def word(t: str) -> str:
        if t in ("&&", "||", ";"):
            return t
        m = _SETS.match(t)                            # NAME=value before a program
        return m.group() + shlex.quote(t[m.end():]) if m else shlex.quote(t)
    return " ".join(map(word, tokens))


def check_of(said: str) -> str:
    """The CHECK of a check, as an agent is told of it: READY was done for it."""
    return said.split(f" {BETWEEN} ", 1)[-1].strip()


def programs(command: list[str]) -> list[str]:
    """The program each part of a check begins with."""
    out, first = [], True
    for t in command:
        if t in (BETWEEN, "&&", "||", ";"):
            first = True
        elif first and "=" not in t:
            out.append(t)
            first = False
    return out


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def env(home: str) -> dict[str, str]:
    """The environment of both halves: a home of their own, the owner's toolchains."""
    real = _home()
    return {"HOME": home, "CI": "1", "HUSKY": "0", "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
            "JAVA_TOOL_OPTIONS": f"-Duser.home={home}",
            **{k: str(real / d) for k, d in _ROOTS.items() if (real / d).is_dir()},
            **{k: os.environ[k] for k in _NAMED if os.environ.get(k)}}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args], capture_output=True,
                          encoding="utf-8", errors="surrogateescape", check=True, timeout=600,
                          env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).stdout


def _key(ready: str, repo: Path, rev: str) -> str:
    files = [x for x in _git(repo, "ls-tree", "-r", "-z", rev).split("\0") if x]
    words = shlex.split(ready)
    said = {w.removeprefix("./") for w in words}      # a script of its own that READY runs
    named = [x for x in files if (n := x.rsplit("\t", 1)[-1]) in said or _NAMES.fullmatch(n.rsplit("/", 1)[-1])]
    tools = [f"{p} {os.stat(p).st_mtime_ns}" for w in programs(words) if (at := shutil.which(w)) and (p := os.path.realpath(at))]
    return hashlib.sha256("\0".join([ready, *tools, *(named or files)]).encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _kept() -> Path:
    return _home() / ".cache" / "axor" / "ready"


@contextlib.contextmanager
def _alone(key: str) -> Iterator[None]:
    """One process makes a set, the others wait for it."""
    with open(_kept() / f"{key}.lock", "w", encoding="utf-8") as f:
        with contextlib.suppress(ImportError):   # none on Windows, where no program runs
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def prepared(ready: str, repo: Path, rev: str = "HEAD") -> Path | None:
    """The folder with what READY leaves at ``rev``: ``tree``, laid over a
    checkout, and ``home``. None: nothing is to be got ready."""
    if not ready:
        return None
    _kept().mkdir(parents=True, exist_ok=True)
    key = _key(ready, repo, rev)
    done = _kept() / key
    with _alone(key):
        if not done.is_dir():
            _make(ready, repo, rev, done)
        os.utime(done)
    old = sorted((d for d in _kept().iterdir() if d.is_dir() and not d.name.startswith("new-")),
                 key=lambda d: d.stat().st_mtime, reverse=True)
    for d in old[KEPT:]:
        if time.time() - d.stat().st_mtime > 86400:   # none that a check may be reading
            _gone(d)
    return done


def _gone(d: Path) -> None:
    for folder, inner, _ in os.walk(d):               # Go's module cache is read-only
        for x in inner:
            if not os.path.islink(p := os.path.join(folder, x)):
                os.chmod(p, 0o700)
    shutil.rmtree(d, ignore_errors=True)


def _make(ready: str, repo: Path, rev: str, done: Path) -> None:
    from axor_wrap.agents.program_gate import _checkout

    new = Path(tempfile.mkdtemp(prefix="new-", dir=_kept()))
    node = set(programs(shlex.split(ready))) - {"cd"} <= _NODE
    try:
        (new / "home").mkdir()
        (new / "tree").mkdir()
        with _checkout(repo, rev) as tree:
            own = (tree / ".git").read_text(encoding="utf-8")
            try:
                code, said = _run(ready, tree, new / "home")
                if code:                              # the network may have been away for a moment
                    time.sleep(5)
                    code, said = _run(ready, tree, new / "home")
            finally:                                  # a git of READY's own would run what it says, out of the sandbox
                if (tree / ".git").is_dir() and not (tree / ".git").is_symlink():
                    _gone(tree / ".git")
                else:
                    (tree / ".git").unlink(missing_ok=True)
                (tree / ".git").write_text(own, encoding="utf-8")
            if code:
                raise NotReady(f"`{ready[:200]}` failed (exit {code}): {said}")
            for name in _git(tree, "ls-files", "-z", "--others", "--directory", "--no-empty-directory").split("\0"):
                p = Path(name.rstrip("/"))
                if node and p.name not in ("node_modules", ".yarn", ".pnp.cjs", ".pnp.loader.mjs"):
                    continue                          # what the project's own scripts built of its code
                if name and p.name not in _BUILT and (tree / p).exists():
                    (new / "tree" / p).parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(tree / p, new / "tree" / p)
        shutil.rmtree(new / "home" / ".npm", ignore_errors=True)     # node_modules holds it all
        new.rename(done)
    finally:
        _gone(new)


def _run(ready: str, tree: Path, home: Path) -> tuple[int, str]:
    from axor_wrap.agents.try_out import _LIMITED, _ends

    argv, at = _confined([*_LIMITED, "sh", "-c", ready], tree, home)
    keep = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TERM") if os.environ.get(k)}
    with tempfile.TemporaryFile() as out:
        try:
            code = subprocess.run(argv, cwd=tree, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                  timeout=READY_S, env={**keep, **env(at)}, check=False).returncode
        except subprocess.TimeoutExpired:
            return 124, f"it did not finish in {READY_S // 60} minutes"
        except OSError as exc:
            return 127, str(exc)
        return code, " | ".join(_ends(out).strip().splitlines()[-6:])[-900:]


def _confined(command: list[str], tree: Path, home: Path) -> tuple[list[str], str]:
    """``command`` with the network, and of the owner's home its toolchains
    alone; (the argv, its home there)."""
    real = _home()
    named = [Path(os.environ[k]) for k in _NAMED if os.environ.get(k)]
    tools = [*(real / t for t in _TOOLS if (real / t).exists()),
             *(p for p in named if p.is_dir() and p != real and p.is_relative_to(real))]
    if shutil.which("bwrap"):
        argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--unshare-all", "--share-net", "--new-session", "--die-with-parent", "--tmpfs", str(real)]
        if Path("/var/run").resolve() != Path("/run"):
            argv += ["--tmpfs", "/var/run"]
        for mounted in ("/mnt", "/media", "/Volumes"):
            if Path(mounted).is_dir():
                argv += ["--tmpfs", mounted]
        names = Path("/etc/resolv.conf").resolve()    # it is often a link to a folder hidden above
        if names.is_file() and names.is_relative_to("/etc") is False:
            argv += ["--ro-bind", str(names), str(names)]
        for t in tools:
            argv += ["--ro-bind", str(t.resolve()), str(t)]
        if (real / _HIDDEN).is_dir():
            argv += ["--tmpfs", str(real / _HIDDEN)]
        return [*argv, "--bind", str(tree), AT, "--bind", str(home), HOME, "--chdir", AT, "--", *command], HOME
    if shutil.which("sandbox-exec"):
        may = " ".join(f'(subpath "{p.resolve()}")' for p in (tree, home, *tools))
        profile = (f'(version 1)(allow default)(deny file-read* (require-all (subpath "{real.resolve()}") '
                   f"(require-not (require-any {may}))))"
                   f'(deny file-read* (subpath "{real.resolve() / _HIDDEN}"))'
                   f'(deny file-write* (require-not (require-any (subpath "{tree.resolve()}") (subpath "{home.resolve()}") '
                   '(subpath "/private/tmp") (subpath "/private/var/folders") (subpath "/dev"))))')
        return ["sandbox-exec", "-p", profile, *command], str(home)
    raise NotReady("no sandbox here (bwrap or sandbox-exec) to run it in")


def laid(command: list[str], ready: Path | None) -> list[str]:
    """``command`` in a clean checkout, with what was got ready put there first."""
    if ready is None:
        return command
    home = HOME if shutil.which("bwrap") else "$(mktemp -d)"
    put = ('cp -a "$0/tree/." . && h=' + home + ' && mkdir -p "$h" && cp -a "$0/home/." "$h" && export HOME="$h" '
           'JAVA_TOOL_OPTIONS="-Duser.home=$h" && exec "$@"')
    return ["sh", "-c", put, str(ready), *command]


def lay(said: str, tree: Path) -> str:
    """The dependencies put into an agent's worktree, for it to run the code: only
    what git ignores there. What the agent is told of it, "" for nothing."""
    try:
        ready = prepared(split(shlex.split(said))[0], tree)
    except (NotReady, OSError, ValueError, subprocess.SubprocessError) as exc:
        return ("What the project depends on could not be got ready, so its code may not run here; "
                f"the gate runs it. Why: {str(exc)[:500]}")
    if ready is None:
        return ""
    put = False
    for folder, inner, files in os.walk(ready / "tree"):
        for name in [*inner, *files]:
            rel = Path(folder, name).relative_to(ready / "tree")
            if not (tree / rel).exists() and subprocess.run(
                    ["git", "-C", str(tree), "check-ignore", "-q", "--", str(rel) + ("/" if name in inner else "")],
                    capture_output=True, check=False).returncode == 0:
                put |= subprocess.run(["cp", "-a", str(Path(folder, name)), str(tree / rel)], check=False,
                                      capture_output=True).returncode == 0
        # a folder that was put there whole, or is the project's own: only the latter is looked into
        inner[:] = [d for d in inner if _tracked(tree, Path(folder, d).relative_to(ready / "tree"))]
    said = ["What the project depends on is in your worktree already."] if put else []
    if any((ready / "home").iterdir()):
        said.append(f"What its tools keep in a home folder is in {ready}/home. To run the code offline: "
                    f"cp -a {ready}/home/. \"$(mktemp -d)\", then put HOME=<that folder> and "
                    "JAVA_TOOL_OPTIONS=-Duser.home=<that folder> before each such command; never export them.")
    return " ".join(said or ["The project's code may not run here; the gate runs it."])


def _tracked(tree: Path, rel: Path) -> bool:
    return bool(_git(tree, "ls-files", "-z", "--", str(rel)))
