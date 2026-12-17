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
3. the workstream's gates checked there, on the merged tree, by the
   program's own check (a member's "gate reached" is a claim);
4. only then does the integration branch move. So it never breaks: two heads
   that pass alone and break together are caught on the second.

Main is reached only by the final PR, after the owner approves the final
commit (:func:`axor_core.kernel.route.may_end`).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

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


@dataclass
class Outcome:
    candidate: Candidate
    merged: bool
    head: str
    reasons: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    cases: list[dict] = field(default_factory=list)


def _env() -> dict[str, str]:
    # a hook's GIT_DIR and the like would point git at another repository
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=check, timeout=600, env=_env())


def _names(out: str) -> list[str]:
    return [n for n in out.split("\0") if n]


# what of the owner's home a member's code sees: its toolchains, no other dotfile
# (keys, sign-ins, credentials, history); and under those, no keyring
_TOOLCHAINS = (".local", ".cache", ".cargo", ".rustup", ".nvm", ".pyenv", ".rbenv", ".volta",
               ".bun", ".deno", ".asdf", ".sdkman", ".m2", ".gradle", "go")
_KEYRINGS = (".local/share/keyrings", ".cargo/credentials", ".cargo/credentials.toml",
             ".gradle/gradle.properties", ".m2/settings.xml", ".local/share/fish/fish_history")
# the environment a check runs with: nothing else (no tokens, no AXOR_*, no GIT_*)
_KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "VIRTUAL_ENV")


def _shown(home: Path) -> list[Path]:
    return [e for e in sorted(home.iterdir()) if home.is_dir()
            and (not e.name.startswith(".") or e.name in _TOOLCHAINS)]


def sandboxed(command: list[str], tree: Path) -> list[str] | None:
    """``command`` confined for running a member's code (PG4): the file
    system read-only but for ``tree`` and a scratch /tmp and home, the
    owner's dotfiles, sockets and mounted drives hidden, no network. A check
    runs offline: its toolchain is ready on this machine. None when this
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
        return [*argv, "--bind", str(tree), str(tree), "--chdir", str(tree), "--", *command]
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


def command_check(command: list[str], *, sandbox: bool = True) -> Check:
    """A gate is the program's own command, run in the merged tree (its tests):
    a member's code, so in a sandbox unless the program says otherwise."""
    def check(tree: Path, gate: str) -> tuple[bool, str]:
        argv = sandboxed(command, tree) if sandbox else list(command)
        if argv is None:
            return False, (f"{gate}: no sandbox here (bwrap or sandbox-exec) to run a "
                           "member's code in; the program's ceiling asks for one")
        env = {k: v for k, v in os.environ.items() if k in _KEEP_ENV} if sandbox else _env()
        if sandbox and shutil.which("bwrap"):
            env["TMPDIR"] = "/tmp"                   # the sandbox's own scratch
        elif sandbox:
            env["TMPDIR"] = tempfile.gettempdir()
        try:
            done = subprocess.run(argv, cwd=tree, capture_output=True, text=True,
                                  timeout=3600, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{gate}: the check did not run ({exc})"
        tail = (done.stdout + done.stderr).strip().splitlines()[-3:]
        return done.returncode == 0, f"{gate}: exit {done.returncode}: " + " | ".join(tail)
    return check


class ProgramGateRunner:
    def __init__(self, program, repo: Path, check: Check, *,  # noqa: ANN001
                 holder: Callable[[str], str | None],
                 admitted: Callable[[str], str | None]) -> None:
        self.program, self.repo, self.check = program, repo, check
        self.holder, self.admitted = holder, admitted
        self.branch = program.integration_branch

    def head(self) -> str:
        return _git(self.repo, "rev-parse", f"refs/heads/{self.branch}").stdout.strip()

    def train(self, candidates: Iterable[Candidate]) -> list[Outcome]:
        out = []
        for c in candidates:
            try:
                out.append(self.one(c))
            except (OSError, subprocess.SubprocessError) as exc:
                log.exception("the gate failed on %s", c.sha)
                out.append(Outcome(c, False, self.head(), [f"the gate failed: {exc}"]))
        return out

    def one(self, c: Candidate, *, tries: int = 3) -> Outcome:
        from axor_core.kernel import program_gate as rules

        head = self.head()
        out = Outcome(c, False, head)
        ws = self.program.workstreams.get(c.workstream)
        if ws is None:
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
            out.reasons.append(f"{c.sha} is already in {self.branch}")
            return out
        changed = _names(_git(self.repo, "diff", "--no-renames", "--name-only", "-z",
                              f"{base}..{c.sha}").stdout)
        out.reasons.extend(rules.ownership(self.program, c.workstream, changed, c.reviewed_by))
        if out.reasons:
            return out
        tree = Path(tempfile.mkdtemp(prefix="program-gate-"))
        try:
            _git(self.repo, "worktree", "add", "--quiet", "--detach", str(tree), head)
            merged = subprocess.run(
                ["git", "-C", str(tree), "-c", "user.name=program gate",
                 "-c", "user.email=gate@axor.invalid", "merge", "--no-ff", "--no-edit",
                 "-m", f"{c.member}: {c.workstream} ({c.sha[:12]})", c.sha],
                capture_output=True, text=True, timeout=600)
            if merged.returncode != 0:
                out.conflicts = _names(_git(tree, "diff", "--name-only", "-z",
                                            "--diff-filter=U", check=False).stdout)
                out.reasons.append("it does not merge onto the integration head: "
                                   + (", ".join(out.conflicts) or merged.stderr.strip()[:200]))
                return out
            new = _git(tree, "rev-parse", "HEAD").stdout.strip()   # before any check runs
            for gate in ws.gates:
                passed, saw = self.check(tree, gate)
                if not passed:
                    out.reasons.append(saw)
                case = rules.claim_case(c.member, gate, gate in c.claimed, passed, c.sha, saw)
                if case:
                    out.cases.append(dict(case))
            if out.reasons:
                return out
            # only now, and only if nobody moved it meanwhile
            if _git(self.repo, "update-ref", f"refs/heads/{self.branch}", new, head,
                    check=False).returncode != 0:
                if tries > 1:                # not the member's doing: on the new head
                    return self.one(c, tries=tries - 1)
                out.reasons.append(f"{self.branch} moved while this was checked")
                return out
            out.merged, out.head = True, new
            log.info("%s's %s merged into %s at %s", c.member, c.workstream, self.branch, new)
            return out
        finally:
            _git(self.repo, "worktree", "remove", "--force", str(tree), check=False)
            shutil.rmtree(tree, ignore_errors=True)
