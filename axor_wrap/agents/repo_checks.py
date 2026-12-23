"""How a repository is checked on this computer, so nobody types it on a phone.

:func:`checks`: commands known without running anything: what was used here
before, then pytest under a Python that has it and all the project needs.
:func:`find`: one that was seen to pass, in any language: those, the usual ones
of its build tool, then what an agent reads in its docs and its CI. Each is run
on a clean checkout, in the sandbox the work will be checked in."""
from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

MOST = 5
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DEV = ("dev", "test", "tests", "testing")


def _names(found: Iterable) -> set[str]:
    return {re.sub(r"[-_.]+", "-", m.group()).lower() for x in found
            if isinstance(x, str) and (m := _NAME.match(x.strip()))}


def _needs(repo: Path) -> tuple[set[str], set[str]]:
    """What the project needs to run, and what its tests need besides."""
    try:
        made = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
        project = made.get("project") or {}
        extras = {**(project.get("optional-dependencies") or {}), **(made.get("dependency-groups") or {})}
        return _names(project.get("dependencies") or []), _names(x for k in _DEV for x in extras.get(k) or [])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        return _names((repo / "requirements.txt").read_text(encoding="utf-8").splitlines()), set()
    except (OSError, ValueError):
        return set(), set()


def _pythons(repo: Path) -> list[tuple[Path, set[str]]]:
    """Its environments: (the Python, the names of what is installed)."""
    out = []
    for name in (".venv", "venv", "env"):
        exe = next((p for p in (repo / name / "bin" / "python", repo / name / "Scripts" / "python.exe") if p.exists()), None)
        if exe is not None:
            has = {re.sub(r"[-_.]+", "-", d.name.split("-")[0]).lower() for shape in ("lib/python*", "Lib")
                   for d in (repo / name).glob(f"{shape}/site-packages/*.dist-info")}
            out.append((exe, has))
    return out


def _tested(repo: Path) -> bool:
    return any((repo / d).is_dir() for d in ("tests", "test")) or any(repo.glob("test_*.py"))


def checks(repo: Path, others: Iterable[Path] = ()) -> list[dict[str, str]]:
    """[{run, note}], the best first."""
    from axor_wrap.agents import factory, programs_here

    out: dict[str, str] = {}
    for e in [*factory.entries(), *reversed(programs_here.entries())]:
        if e.get("checkout") == str(repo) and e.get("check"):
            out.setdefault(str(e["check"]), "used here before")
    own, lent = [(0, exe, "its own Python") for exe, has in _pythons(repo) if "pytest" in has], []
    if _tested(repo):
        needs, wants = _needs(repo)
        lent = sorted(((1 + len(wants - has), exe, f"Python of {o.name}") for o in others if o != repo
                       for exe, has in _pythons(o) if "pytest" in has and needs <= has), key=lambda x: x[0])
    elif not any(repo.glob("*/*/tests")) and not any(repo.glob("*/tests")):       # of several packages
        own = []
    for _, exe, note in [*own, *lent]:
        out.setdefault(f"{shlex.quote(str(exe))} -m pytest -q -p no:cacheprovider", note)
    return [{"run": run, "note": note} for run, note in list(out.items())[:MOST]]


def _scripts(repo: Path) -> dict[str, str]:
    try:
        got = json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts")
        return {k: v for k, v in got.items() if isinstance(v, str)} if isinstance(got, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def usual(repo: Path) -> list[str]:
    """What the build tools of its root are checked with everywhere."""
    def has(*names: str) -> bool:
        return any(any(repo.glob(n)) for n in names)

    out = []
    if has("package.json"):
        tool, ready = next(((t, r) for lock, t, r in (
            ("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile"), ("yarn.lock", "yarn", "yarn install --frozen-lockfile"),
            ("bun.lock*", "bun", "bun install --frozen-lockfile"), ("package-lock.json", "npm", "npm ci")) if has(lock)),
            ("npm", "npm install"))
        said = _scripts(repo)
        name = next((n for n in ("test", "typecheck", "build") if n in said and "no test specified" not in said[n]), None)
        if name:
            out.append(f"{ready} :: {tool} run {name}")
    # these fetch what running the tests needs only when tests run
    for file, tool, wrapper, ready, check in (
            ("pom.xml", "mvn", "mvnw", "-B -q -Dmaven.test.failure.ignore=true test", "-B -o test"),
            ("*.gradle*", "gradle", "gradlew", "--no-daemon --continue test", "--no-daemon --offline test")):
        if has(file):
            exe = f"./{wrapper}" if has(wrapper) else tool
            out.append(f"{exe} {ready} :: {exe} {check}")
    if has("*.sln", "*.slnx", "*.csproj", "*.fsproj", "*.vbproj"):
        out.append("dotnet restore :: dotnet test --no-restore")
    if has("Cargo.toml"):
        out.append("cargo fetch :: cargo test --offline")
    if has("go.mod"):
        out.append("go mod download :: go test ./...")
    if has("composer.json", "phpunit.xml*"):
        out.append("composer install --no-interaction :: vendor/bin/phpunit")
    return out


_KINDS = {"node": ("package.json",), "java": ("pom.xml", "build.gradle", "build.gradle.kts"), "dotnet": (".csproj", ".fsproj", ".vbproj"),
          "rust": ("Cargo.toml",), "go": ("go.mod",), "php": ("composer.json",), "ruby": ("Gemfile",),
          "python": ("pyproject.toml", "setup.py", "requirements.txt")}


def _kinds(repo: Path) -> set[str]:
    """The build tools of all its folders."""
    names = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, text=True, errors="replace",
                           check=True).stdout.split("\0")
    return {k for k, ends in _KINDS.items() for n in names if n.rsplit("/", 1)[-1].endswith(ends)}


PROMPT = """\
Say how the code of this repository is checked, whatever language it is in. Read its README, its CI \
configuration, its build files and its tests. Change nothing and install nothing. Answer only with one JSON \
object, nothing before or after it:

{{"ready": "<command>", "check": "<command>"}}

It runs on a clean checkout on this computer, from the repository's root.
"ready" gets what the project depends on, with the network, before anything is checked; "" when nothing is \
to be got. It runs in an empty home folder, so it is told no password. What it leaves is kept until a file \
that names dependencies changes, so it must not build or check the project's own code.
"check" runs after it WITHOUT a network and exits with an error when the code is wrong: the whole test suite, of every \
part when the repository has several. When \
there are no tests, or they need a service that is not here (a database, a key), the most that works without: \
the tests that need none, else a type check or a build. Never one that cannot fail.
Commands may be joined with &&; no pipes, no redirections, no variables. A program that is not on PATH is \
named by its absolute path. These are on this computer: {tools}.
{tried}"""
_LOOKED = ("node npm pnpm yarn bun deno python3 uv poetry java mvn gradle dotnet mono msbuild go cargo ruby bundle php composer "
           "elixir mix swift dart flutter ghc cabal stack sbt scala kotlinc clang gcc cmake make ninja perl lua R julia fbc "
           "docker").split()
ASKED = 3
_NOTHING = {"true", "echo", ":", "exit", "printf"}


def find(checkout: Path, base: str, ask: Callable[[str, Path], str], others: Iterable[Path] = ()) -> dict[str, Any]:
    """{run} seen to pass at ``base``, or {run: "", why}: what was tried."""
    from axor_wrap.agents.deps import BETWEEN, programs
    from axor_wrap.agents.program_gate import _checkout, cannot_start, command_check
    from axor_wrap.agents.recipe_draft import DraftError, json_object

    tried: dict[str, str] = {}

    def passes(run: str) -> bool:
        if run in tried:
            return False
        try:
            argv = shlex.split(run)
            own = programs(argv[argv.index(BETWEEN) + 1:] if BETWEEN in argv else argv)
            why = "it cannot fail" if not own or set(own) <= _NOTHING else cannot_start(argv, checkout)
            if not why:
                with _checkout(checkout, base) as tree:
                    ok, why = command_check(argv)(tree, "check")
                if ok:
                    return True
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            why = str(exc)
        tried[run] = str(why)[:900]
        print(f"{run}: {why}", file=sys.stderr, flush=True)
        return False

    with _checkout(checkout, base) as tree:
        known = checks(checkout, others)[:2]
        used = [c["run"] for c in known if c["note"] == "used here before"]
        plain = [*(c["run"] for c in known if c["run"] not in used), *usual(tree)]
        # the usual command would leave a part unchecked, or run no test: an agent is asked first
        part = len(_kinds(tree)) > 1 or bool(plain) and plain[0].endswith((" run typecheck", " run build"))
        for run in [*used, *([] if part else plain)]:
            if passes(run):
                return {"run": run}
        broke = ""
        for _ in range(ASKED):
            failed = "".join(f"\nTried, and it did not pass: `{run}`: {why}" for run, why in tried.items())
            try:
                said = json_object(ask(PROMPT.format(
                    tools=", ".join(t for t in _LOOKED if shutil.which(t)), tried=failed), tree), "check")
            except (DraftError, ValueError, OSError) as exc:
                broke = str(exc)[:300]
                break
            ready, check = (" ".join(str(said.get(k) or "").split()) for k in ("ready", "check"))
            run = f"{ready} {BETWEEN} {check}" if ready else check
            if check and passes(run):
                return {"run": run}
        for run in plain if part else []:
            if passes(run):
                return {"run": run}
    if broke:
        return {"run": "", "why": broke, "broke": True}
    last = list(tried.items())[-1:] or [("nothing", "no agent named a command")]
    return {"run": "", "why": f"tried {len(tried)}, the last: `{last[0][0]}`: {last[0][1]}"[:600]}


def main(job: Mapping[str, Any]) -> dict[str, Any]:
    from axor_wrap.agents.recipe_draft import ask_once, forget_sessions_in
    from axor_wrap.daemon import known_repos

    def ask(prompt: str, tree: Path) -> str:
        try:
            return ask_once(str(job["agent"]), prompt, tree, role="find-check", model=str(job.get("model") or ""))
        finally:
            forget_sessions_in(tree)

    return find(Path(job["checkout"]), str(job["base"]), ask, [Path(r) for r in known_repos()])


if __name__ == "__main__":
    print(json.dumps(main(json.loads(sys.stdin.read()))))
