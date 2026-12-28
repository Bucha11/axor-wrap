"""Symphony (openai/symphony, its Elixir reference implementation), tested
with 0.0.3 at commit be10a1b (outside-tools §6.5).

Symphony polls a tracker (Linear, GitHub Issues, Jira, Asana, GitLab), makes
a folder per issue under ``workspace.root`` (its ``hooks.after_create`` fills
it, usually with ``git clone``) and runs one agent there: the shell line
``codex.command`` of its WORKFLOW.md (default ``codex app-server``), started
as ``bash -lc "exec <codex.command>"`` with Symphony's own environment and
spoken to in Codex's app-server protocol. It starts Codex only. It has no
plugins and no settings but the workflow file, which it reads again within a
second when it changes, and it puts nothing of its own into the agent's
environment (it only takes tracker tokens out).

So what ``connect`` changes is that one line, in each workflow it is pointed
at (``--workflow``), that a running Symphony uses (Linux: its processes), or
./WORKFLOW.md:

- ``env AXOR_LAUNCHER=symphony`` before it: Codex's sessions say Symphony
  started them;
- two ``--config`` words after the program, for axor's work tools
  (``axor_work``: ``axor-wrap work mcp --from symphony``): every agent this
  workflow starts can hand work to axor, and no other Codex gets them.

Then axor's guard for Codex, as for Orca and bb. Symphony finds ``codex`` on
the PATH of a login bash, where the shim must be first: connect puts the
shim's PATH line in ~/.bash_profile, ~/.bash_login or ~/.profile when a login
bash does not find it. What takes an agent past the guard is said by name: a
``codex.command`` that names its program by a path, by a variable or is not
codex at all, Codex hooks switched off there, ``env -i``, a ``CODEX_HOME``
without axor's hooks (in the line or in Symphony's environment), agents on
other computers (``worker.ssh_hosts``), and a login bash that finds another
codex first.

The check runs Symphony itself, on a workflow of its own: a tracker the
check serves on 127.0.0.1 (the two GraphQL queries Symphony asks Linear, two
issues, no Linear account), each issue's workspace a new worktree of the
scratch repository, and the ``codex.command`` connect wrote. Its agents run
on the person's Codex sign-in; Symphony takes no key.

Symphony is not an engine under axor: it runs the Codex axor's own lanes run,
and takes work only from a tracker.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import textwrap
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from axor_wrap.agents import install as hooks
from axor_wrap.remote import shim
from axor_wrap.tools import detect, guard, state, yamlish
from axor_wrap.tools.adapter import Adapter, Ask, Say, StepFailed, Steps, asker
from axor_wrap.tools.t3code import _args_off, past_the_shim

LAUNCHER = "symphony"
LAUNCHER_VAR = "AXOR_LAUNCHER"
MCP_NAME = "axor_work"
DEFAULT_COMMAND = "codex app-server"            # Symphony's own when the file names none
MARK = f"env {LAUNCHER_VAR}={LAUNCHER} "
ACK = "--i-understand-that-this-will-be-running-without-the-usual-guardrails"
BANNER = "This Symphony implementation is a low key engineering preview."
WORKFLOW = "WORKFLOW.md"
# a release's file name: symphony-v0.0.3-linux_x86_64, symphony-nightly-…, symphony-<sha7>-…
_RELEASE = re.compile(r"^symphony-(v\d+\.\d+\.\d+[0-9A-Za-z.+-]*?|nightly|[0-9a-f]{7})-(?:macos|linux)_")
_MCP = re.compile(r" --config 'mcp_servers\.axor_work\.command=[^']*' --config 'mcp_servers\.axor_work\.args=[^']*'")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
_META = set(";&|<>()`\n")
LOGIN_FILES = (".bash_profile", ".bash_login", ".profile")      # the first one there is what bash -l reads
POLL_S = 2.0
STOP_S = 10.0
LOGIN_TTL_S = 60.0
_login_cache: dict[tuple[str, str], tuple[float, str, str]] = {}


# ── what Symphony is here ──────────────────────────────────────────────────
def version_of(exe: str) -> tuple[str, str]:
    """(version, why it is not said) of the ``symphony`` at ``exe``. It has no
    --version: a release says it in its file's name; the escript ``mix
    build`` makes (``elixir/bin/symphony``) is its project's version and
    commit (``0.0.3+be10a1b``)."""
    real = Path(os.path.realpath(exe))
    found = _RELEASE.match(real.name)
    if found:
        said = found.group(1)
        return (said[1:] if said.startswith("v") else said), ""
    project = real.parent.parent
    try:
        mix = (project / "mix.exs").read_text(encoding="utf-8", errors="replace") \
            if real.parent.name == "bin" else ""
    except OSError:
        mix = ""
    if "app: :symphony_elixir" in mix:
        said = re.search(r'^\s*version: "([^"]+)"', mix, re.M)
        version = said.group(1) if said else ""
        code, out, _err = detect.run(["git", "-C", str(project), "rev-parse", "--short=7", "HEAD"])
        commit = out.strip() if code == 0 and re.fullmatch(r"[0-9a-f]{7,40}", out.strip()) else ""
        if version and commit:
            return f"{version}+{commit}", ""
        return version, "Symphony's checkout did not say its commit" if version else "Symphony's mix.exs has no version"
    return "", "Symphony did not say its version (not a release's file, no mix.exs beside its bin/)"


def symphony_processes(proc: Path = Path("/proc")) -> list[dict[str, Any]]:
    """This user's running Symphony processes, where this system shows them
    (Linux /proc): the workflow each runs and its CODEX_HOME. A running
    Symphony always has the guardrails flag on its command line."""
    out: list[dict[str, Any]] = []
    if not proc.is_dir():
        return out
    uid = os.getuid() if hasattr(os, "getuid") else None
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if uid is not None and entry.stat().st_uid != uid:
                continue
            argv = [a.decode("utf-8", "replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
            if ACK not in argv:
                continue
            cwd = os.readlink(entry / "cwd")
            raw = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        after = argv[argv.index(ACK) + 1:]
        named = [a for i, a in enumerate(after) if a.endswith(".md") and (i == 0 or after[i - 1] != "--logs-root")]
        workflow = Path(cwd, named[-1]) if named else Path(cwd, WORKFLOW)
        env = {}
        for item in raw:
            name, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and name == "CODEX_HOME":
                env[name] = value
        out.append({"workflow": Path(os.path.normpath(workflow)), "env": env})
    return out


# ── its workflow file ───────────────────────────────────────────────────────
class Workflow:
    """A WORKFLOW.md: its YAML front matter between ``---`` lines, the prompt
    after. Edits change only the lines of ``codex.command``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StepFailed(f"{path} was not read: {exc}") from exc
        self.newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.replace("\r\n", "\n").split("\n")
        if not lines or lines[0] != "---" or "---" not in lines[1:]:
            raise StepFailed(f"{path} is not a Symphony workflow: it has no front matter between --- lines")
        end = lines.index("---", 1)
        self.front, self.rest = lines[1:end], lines[end:]

    def text(self) -> str:
        return self.newline.join(["---", *self.front, *self.rest])

    def config(self) -> Any:  # noqa: ANN401
        return yamlish.load("\n".join(self.front)) if any(x.strip() for x in self.front) else {}

    def is_symphony(self) -> bool:
        doc = self.config()
        return isinstance(doc, dict) and ("tracker" in doc or "codex" in doc)

    def _span(self) -> tuple[int, int, int] | None:
        return yamlish._span(self.front, ("codex", "command"))

    def command(self) -> tuple[str | None, str]:
        """(codex.command as Symphony reads it, why it cannot be read); None
        when the file names none (Symphony then runs ``codex app-server``)."""
        span = self._span()
        if span is None:
            return None, ""
        i, ind, end = span
        found = yamlish._KEY.match(yamlish._strip(self.front[i]))
        value = (found.group("value") or "").strip() if found else ""
        if value[:1] in ("|", ">"):
            body = textwrap.dedent("\n".join(self.front[i + 1:end])).strip("\n")
            return (body if value[0] == "|" else " ".join(body.split("\n"))).strip(), ""
        if value.startswith('"'):
            try:
                return str(json.loads(value)), ""
            except ValueError:
                return None, f"codex.command in {self.path} is a quoted line axor cannot read: write it plain"
        if value.startswith("'"):
            return value[1:-1].replace("''", "'"), ""
        if value.startswith(("{", "[", "&", "*", "!")):
            return None, f"codex.command in {self.path} is not a line of text"
        return value, ""

    def lines_of_command(self) -> list[str]:
        span = self._span()
        return [] if span is None else self.front[span[0]:span[2]]

    def has_codex(self) -> bool:
        return yamlish._span(self.front, ("codex",)) is not None

    def set_command(self, command: str) -> None:
        span = self._span()
        line = f"command: {json.dumps(command, ensure_ascii=False)}"
        if span is not None:
            i, ind, end = span
            self.front[i:end] = [" " * ind + line]
            return
        front = yamlish.set_scalar("\n".join(self.front), ("codex", "command"), json.dumps(command, ensure_ascii=False))
        self.front = front.rstrip("\n").split("\n")

    def put_lines(self, lines: list[str], *, drop_codex: bool = False) -> None:
        """codex.command's lines as ``lines`` (none: the key goes); with
        ``drop_codex``, an empty ``codex:`` left behind goes too."""
        span = self._span()
        if span is not None:
            i, _ind, end = span
            self.front[i:end] = lines
        if drop_codex:
            codex = yamlish._span(self.front, ("codex",))
            if codex is not None and codex[2] == codex[0] + 1 and not (
                    (found := yamlish._KEY.match(yamlish._strip(self.front[codex[0]]))) and found.group("value")):
                del self.front[codex[0]]

    def ssh_hosts(self) -> list[str]:
        hosts = yamlish.get(self.config(), "worker", "ssh_hosts")
        if isinstance(hosts, str):
            hosts = yamlish.scalar(hosts)
        return [str(h) for h in hosts if str(h).strip()] if isinstance(hosts, list) else []

    def write(self) -> None:
        """The whole file, replaced at once (Symphony reads it again), with
        the mode it had."""
        path = self.path
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        fd, tmp = tempfile.mkstemp(prefix=".workflow-axor-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(self.text())
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise StepFailed(f"{path} was not written: {exc}") from exc


# ── the line Symphony runs ──────────────────────────────────────────────────
def words(line: str) -> list[tuple[int, int, str]] | None:
    """(start, end, the word as the shell reads it) of each word of ``line``;
    None when it is more than one simple command (``;``, ``&&``, a pipe, a
    redirection, a subshell, backquotes)."""
    out: list[tuple[int, int, str]] = []
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            break
        start, buf = i, []
        while i < n and line[i] not in " \t":
            c = line[i]
            if c in _META:
                return None
            if c == "\\" and i + 1 < n:
                buf.append(line[i + 1])
                i += 2
            elif c == "'":
                j = line.find("'", i + 1)
                if j < 0:
                    return None
                buf.append(line[i + 1:j])
                i = j + 1
            elif c == '"':
                j = i + 1
                while j < n and line[j] != '"':
                    j += 2 if line[j] == "\\" else 1
                if j >= n:
                    return None
                buf.append(line[i + 1:j])
                i = j + 1
            else:
                buf.append(c)
                i += 1
        out.append((start, i, "".join(buf)))
    return out


def program(line: str) -> tuple[int, int, str, list[str]] | None:
    """(start, end, word) of the program ``line`` runs, and the ``env``
    words and assignments before it; None when there is none to tell."""
    found = words(line)
    if not found:
        return None
    before: list[str] = []
    in_env, skip = False, False
    for start, end, word in found:
        if skip:
            before.append(word)
            skip = False
            continue
        if word == "env" and (not before or in_env):
            in_env = True
            before.append(word)
            continue
        if _ASSIGN.fullmatch(word):
            before.append(word)
            continue
        if in_env and word.startswith("-"):
            before.append(word)
            skip = word in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string")
            continue
        return start, end, word, before
    return None


def mcp_words() -> str:
    """The two --config words for axor's work tools, as Codex reads them
    (TOML values in one shell word each)."""
    path, *first = guard.command()
    if "'" in path:
        raise StepFailed(f"this python's path has a quote in it ({path}): axor cannot put it in a shell line")
    args = [*first, "work", "mcp", "--from", LAUNCHER]
    return (f" --config 'mcp_servers.{MCP_NAME}.command={json.dumps(path)}'"
            f" --config 'mcp_servers.{MCP_NAME}.args={json.dumps(args)}'")


def unmark(command: str) -> str:
    """The line without what connect put in it."""
    command = command[len(MARK):] if command.startswith(MARK) else command
    return _MCP.sub("", command)


def mark(command: str, *, launcher: bool, mcp: bool) -> str:
    base = unmark(command)
    found = program(base)
    if found is None:
        raise StepFailed(f"codex.command is not one command axor can read ({base[:120]})")
    out = base[:found[1]] + mcp_words() + base[found[1]:] if mcp else base
    return MARK + out if launcher else out


def is_marked(command: str | None) -> bool:
    return bool(command) and command.startswith(MARK)


def has_mcp(command: str | None) -> bool:
    return bool(command) and _MCP.search(command) is not None


def _expand(value: str) -> Path:
    if value == "~" or value.startswith("~/"):
        return Path(os.path.expanduser(value))
    return Path(value)


# ── a login bash's codex ─────────────────────────────────────────────────────
def login_codex(env: Mapping[str, str]) -> tuple[str, str]:
    """(where a login bash finds codex, why it was not asked): what Symphony
    starts is ``bash -lc "exec codex …"``. Kept a minute: the heartbeat asks."""
    key = (str(env.get("HOME", "")), str(env.get("PATH", "")))
    now = time.monotonic()
    kept = _login_cache.get(key)
    if kept and now - kept[0] < LOGIN_TTL_S:
        return kept[1], kept[2]
    code, out, err = detect.run(["bash", "-lc", "command -v codex"], env=dict(env), timeout=20)
    if code == 127 and not out:
        got = ("", "bash is not on this computer: Symphony cannot start its agents")
    else:
        got = (out.strip().splitlines()[-1] if code == 0 and out.strip() else "", "")
    _login_cache[key] = (now, *got)
    return got


def forget_login() -> None:
    _login_cache.clear()


class Symphony(Adapter):
    name = "symphony"
    words = "Symphony"
    starts = ("codex",)

    def __init__(self, env: Mapping[str, str] | None = None,
                 processes: Callable[[], Iterable[Mapping[str, Any]]] | None = None,
                 login: Callable[[Mapping[str, str]], tuple[str, str]] | None = None) -> None:
        super().__init__(env)
        self.processes = processes or (lambda: symphony_processes())
        self.login = login or login_codex
        self.given: list[Path] = []
        self.folders: list[Path] = []

    def level(self, found: detect.Found, runtimes: list[str] | None = None) -> tuple[str, str]:
        if not [r for r in (self.runtimes_here() if runtimes is None else runtimes) if r in self.starts]:
            return "none", "codex is not on this computer: Symphony starts Codex only"
        return super().level(found, runtimes)

    # ── which workflows ──────────────────────────────────────────────────────
    def given_workflows(self, paths: Iterable[Path]) -> None:
        self.given = [Path(p).expanduser().resolve() for p in paths]

    def look_in(self, folders: Iterable[Path]) -> None:
        """The repositories the console's job runs for: their WORKFLOW.md."""
        self.folders = [Path(f) for f in folders]

    def kept(self) -> list[dict[str, Any]]:
        return [w for w in state.tool(self.name).get("workflows") or [] if isinstance(w, dict) and w.get("path")]

    def workflows(self) -> list[Path]:
        """The workflows connect changes: the ones named with --workflow
        (each must be Symphony's); else those connected before, those a
        running Symphony uses, the served repositories' and ./WORKFLOW.md."""
        if self.given:
            for path in self.given:
                if not path.is_file():
                    raise StepFailed(f"{path} is not a file")
                if not Workflow(path).is_symphony():
                    raise StepFailed(f"{path} is not a Symphony workflow: its front matter has no tracker or codex")
            return list(dict.fromkeys(self.given))
        found = [Path(w["path"]) for w in self.kept()]
        found += [Path(p["workflow"]) for p in self.processes() if p.get("workflow")]
        found += [f / WORKFLOW for f in self.folders] + [Path.cwd() / WORKFLOW]
        out: list[Path] = []
        for path in found:
            try:
                real = path.resolve()
                if real in out or not real.is_file() or not Workflow(real).is_symphony():
                    continue
            except (OSError, StepFailed):
                continue
            out.append(real)
        return out

    # ── connect, disconnect ──────────────────────────────────────────────────
    def connect(self, *, ask: Ask | None = None, say: Say = print, run_check: bool = True,
                run: Steps | None = None, runtimes: list[str] | None = None) -> int:
        """As every adapter's, for Codex only: Symphony starts no other agent."""
        run = run or Steps(ask or asker(False), say)
        if runtimes is not None:
            asked = list(runtimes)
            runtimes = [r for r in asked if r in self.starts]
            if not runtimes:
                run.failed("Symphony starts Codex only: guard and check it through codex")
                return 1
        return super().connect(run=run, run_check=run_check, runtimes=runtimes)

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        places = self.workflows()
        if not places:
            run.not_done("Symphony: no workflow of it found (a WORKFLOW.md it runs) — connect again with "
                         "--workflow <its WORKFLOW.md>, or while Symphony runs; until then its agents do not say "
                         "Symphony started them and cannot hand work to axor")
        kept = {w["path"]: w for w in self.kept()}
        for path in places:
            flow = Workflow(path)
            current, problem = flow.command()
            base = unmark(current or DEFAULT_COMMAND)
            if problem or program(base) is None:
                # kept all the same: the guard says why its agents are not held
                kept.setdefault(str(path), {"path": str(path), "lines": flow.lines_of_command(),
                                            "codex": flow.has_codex(), "command": current,
                                            "launcher": False, "mcp": False})
                run.not_done(f"Symphony: {problem}" if problem else
                             f"Symphony: codex.command in {path} is more than one command ({base[:80]}): axor "
                             "cannot mark it — make it one command (codex … app-server)")
                continue
            launcher = run.ask(f"Mark the agents {path} starts as Symphony's ({LAUNCHER_VAR}={LAUNCHER} before its "
                               "codex.command)?")
            mcp = run.ask(f"Give them axor's work tools ({MCP_NAME}: `axor-wrap work mcp`, as --config in the same "
                          "line)?")
            new = mark(base, launcher=launcher, mcp=mcp)
            before = kept.get(str(path))
            entry = before or {"path": str(path), "lines": flow.lines_of_command(), "codex": flow.has_codex()}
            if new != (current or DEFAULT_COMMAND):
                flow.set_command(new)
                flow.write()
            entry.update(command=new, launcher=launcher, mcp=mcp)
            kept[str(path)] = entry
            if launcher or mcp:
                run.done(f"Symphony: codex.command in {path} is now {new} — it runs from its next issue; the line "
                         "names this computer's axor-wrap, so keep it out of commits others use")
            else:
                run.not_done(f"Symphony: {path} unchanged — its Codex sessions will not say Symphony started them, "
                             "and its agents cannot hand work to axor")
        flows = sorted(kept.values(), key=lambda w: w["path"])

        def keep(e: dict[str, Any]) -> None:
            if flows:
                e["workflows"] = flows
            if any(w.get("mcp") for w in flows):
                e["entry"] = True
            else:
                e.pop("entry", None)

        state.change(self.name, keep)
        for why in self.overrides(homes=False, login=False):
            run.not_done(f"Symphony: {why}")

    def connected(self) -> list[str]:
        parts = super().connected()
        if "entry" not in parts and any(w.get("launcher") for w in self.kept()):
            parts.insert(0, "entry")
        return parts

    def disconnect_steps(self, run: Steps) -> None:
        did = False
        for one in self.kept():
            path = Path(one["path"])
            try:
                flow = Workflow(path)
            except StepFailed as exc:
                run.not_done(f"Symphony: {exc} — nothing of axor's to take out there")
                continue
            current, problem = flow.command()
            if problem or current is None or unmark(current) == current:
                continue
            did = True
            if not run.ask(f"Take axor's words out of codex.command in {path}?"):
                run.not_done(f"Symphony: {path} keeps axor's words, as you asked")
                continue
            if current == one.get("command"):
                flow.put_lines(list(one.get("lines") or []), drop_codex=not one.get("codex"))
            else:                                   # changed since: only axor's words go
                flow.set_command(unmark(current))
            flow.write()
            run.done(f"Symphony: codex.command in {path} is as it was"
                     + ("" if current == one.get("command") else f" but for your own change ({unmark(current)})"))
        state.change(self.name, lambda e: [e.pop(k, None) for k in ("workflows", "entry")])
        if not did:
            run.done("Symphony: nothing of axor's in its workflows")

    # ── the guard where Symphony starts its agents ───────────────────────────
    def homes(self) -> list[tuple[str, Path]]:
        """(where it is set, the home) of each Codex home Symphony starts Codex
        with that is not the person's own."""
        own = (Path.home() / ".codex").resolve()
        out: list[tuple[str, Path]] = []
        for one in self._places():
            command = self._command_of(one)
            found = program(command) if command else None
            for word in found[3] if found else []:
                if word.startswith("CODEX_HOME="):
                    out.append((f"CODEX_HOME in codex.command of {one}", _expand(word.split("=", 1)[1])))
        for proc in self.processes():
            home = (proc.get("env") or {}).get("CODEX_HOME")
            if home:
                out.append(("CODEX_HOME in Symphony's environment", _expand(home)))
        seen: set[Path] = set()
        kept = []
        for where, home in out:
            real = home.resolve()
            if real != own and real not in seen:
                seen.add(real)
                kept.append((where, home))
        return kept

    def _places(self) -> list[Path]:
        """The workflows whose agents the guard must hold: connected ones and
        those a running Symphony uses."""
        out = [*self.given, *(Path(w["path"]) for w in self.kept() if Path(w["path"]) not in self.given)]
        for proc in self.processes():
            path = Path(proc["workflow"]) if proc.get("workflow") else None
            if path is not None and path not in out and path.is_file():
                out.append(path)
        return out

    @staticmethod
    def _command_of(path: Path) -> str:
        try:
            current, problem = Workflow(path).command()
        except StepFailed:
            return ""
        return "" if problem else (current or DEFAULT_COMMAND)

    def workflow_overrides(self, path: Path) -> list[str]:
        """Why the agents ``path`` starts run where axor's guard is not."""
        try:
            flow = Workflow(path)
        except StepFailed as exc:
            return [str(exc)]
        current, problem = flow.command()
        if problem:
            return [problem]
        command = current or DEFAULT_COMMAND
        found = program(unmark(command))
        if found is None:
            return [f"codex.command in {path} is more than one command ({command[:80]}): axor cannot tell what "
                    "it starts — make it one command (codex … app-server)"]
        _start, _end, word, before = found
        out: list[str] = []
        if word.startswith("$"):
            out.append(f"codex.command in {path} starts the program in {word}, which axor cannot see: name codex "
                       "bare there (Symphony then finds it on a login shell's PATH, where the shim is first)")
        elif os.path.basename(word) != "codex":
            out.append(f"codex.command in {path} starts {word}, not codex: axor's guard holds Codex only")
        elif past := past_the_shim(word, "codex"):
            out.append(f"codex.command in {path} starts {past}, past axor's shim: Symphony runs Codex there "
                       f"unguarded — name codex bare, or point it at {guard.shim_dir() / 'codex'}")
        if any(w in ("-", "-i", "--ignore-environment") for w in before):
            out.append(f"env -i in codex.command of {path} clears the environment: its Codex sessions cannot say "
                       "Symphony started them, and the shim is not on its PATH")
        out += [f"codex.command in {path} ({why})" for why in _args_off("codex", command)]
        hosts = flow.ssh_hosts()
        if hosts:
            out.append(f"worker.ssh_hosts in {path} ({', '.join(hosts)[:80]}): Symphony runs those agents on other "
                       "computers, where axor's guard here does not reach")
        return out

    def overrides(self, *, homes: bool = True, login: bool = True) -> list[str]:
        """Why Symphony starts Codex where axor's guard is not, each by the
        name of what sets it; [] when nothing does."""
        out: list[str] = []
        for path in self._places():
            out += self.workflow_overrides(path)
        if login:
            where, why = self.login(self.env)
            if why:
                out.append(why)
            elif where and os.path.dirname(os.path.realpath(where)) != os.path.realpath(guard.shim_dir()):
                out.append(f"a login bash (Symphony starts codex with bash -lc) finds codex at {where}, before "
                           f"axor's shim: put {guard.shim_dir()} first in ~/.bash_profile or ~/.profile — "
                           "`axor-wrap tools connect symphony` does it")
            elif not where:
                out.append("a login bash (Symphony starts codex with bash -lc) finds no codex: put "
                           f"{guard.shim_dir()} first in ~/.bash_profile or ~/.profile — "
                           "`axor-wrap tools connect symphony` does it")
        if homes:
            for where, home in self.homes():
                if not hooks.has_hooks("codex", Path.home(), user=True, config_dir=home):
                    out.append(f"{where} is {home}, where axor's hooks are not: Symphony starts Codex with that "
                               "home unguarded — `axor-wrap tools connect symphony` puts them there")
        return out

    def guard_missing(self, runtime: str) -> str:
        if runtime not in self.starts:
            return "Symphony starts Codex only"
        return "; ".join(x for x in (super().guard_missing(runtime), *self.overrides()) if x)

    def connect_guard(self, run: Steps, runtimes: list[str] | None = None) -> None:
        runtimes = self.runtimes_here() if runtimes is None else [r for r in runtimes if r in self.starts]
        if not runtimes:
            run.not_done("codex is not on PATH: Symphony starts Codex only, so there is nothing to guard or check")
            return
        super().connect_guard(run, runtimes)
        self._guard_login(run)
        added: list[dict[str, str]] = list(state.tool(self.name).get("homes") or [])
        for where, home in self.homes():
            if hooks.has_hooks("codex", Path.home(), user=True, config_dir=home):
                run.done(f"Codex: axor's hooks are already in {home} ({where})")
                continue
            if not run.ask(f"Put axor's hooks in {home}, the Codex home of {where}?"):
                run.not_done(f"Codex: no hooks in {home} — agents Symphony starts with it run unguarded (level none)")
                continue
            try:
                path = hooks.install("codex", Path.home(), config_dir=home)
            except (OSError, ValueError) as exc:
                raise StepFailed(f"axor's hooks were not put in {home}: {exc}") from exc
            added.append({"runtime": "codex", "home": str(home)})
            run.done(f"Codex: axor's hooks in {path} ({where})")
        if added:
            unique = [dict(t) for t in {tuple(sorted(a.items())) for a in added}]
            state.change(self.name, lambda e: e.update(homes=sorted(unique, key=lambda a: a["home"])))

    def _guard_login(self, run: Steps) -> None:
        """The shim first on a login bash's PATH, where Symphony finds codex."""
        forget_login()
        where, why = self.login(self.env)
        if why:
            run.not_done(f"Symphony: {why}")
            return
        if where and os.path.dirname(os.path.realpath(where)) == os.path.realpath(guard.shim_dir()):
            run.done("Codex: a login bash finds axor's shim first, as Symphony starts it")
            return
        home = Path.home()
        target = next((home / n for n in LOGIN_FILES if (home / n).exists()), home / ".profile")
        if not run.ask(f"Put {guard.shim_dir()} first on the PATH of login shells, in {target} (Symphony starts codex "
                       "with bash -lc)?"):
            run.not_done("Codex: a login bash does not find the shim first — agents Symphony starts run unguarded")
            return
        made = not target.exists()
        text = "" if made else target.read_text(encoding="utf-8")
        if shim.MARK_BEGIN not in text:
            target.write_text(text + ("" if text.endswith("\n") or not text else "\n")
                              + shim._rc_block(guard.shim_dir(), home), encoding="utf-8")
        state.change(self.name, lambda e: e.update(login=str(target), **({"login_made": True} if made else {})))
        forget_login()
        run.done(f"Codex: {guard.shim_dir()} first on the PATH of login shells, in {target}")

    def disconnect_guard(self, run: Steps) -> None:
        for one in state.tool(self.name).get("homes") or []:
            home = one.get("home")
            if one.get("runtime") != "codex" or not home:
                continue
            if not run.ask(f"Take axor's hooks out of {home}?"):
                run.not_done(f"Codex: axor's hooks stay in {home}, as you asked")
                continue
            try:
                gone = guard._uninstall_in(Path(home), "codex")
            except (OSError, ValueError) as exc:
                run.not_done(f"Codex: axor's hooks are still in {home}: {exc}")
                continue
            if gone is not None:
                run.done(f"Codex: axor's hooks out of {gone}")
        kept = state.tool(self.name)
        login, made = kept.get("login"), kept.get("login_made")
        state.change(self.name, lambda e: [e.pop(k, None) for k in ("homes", "login", "login_made")])
        super().disconnect_guard(run)
        if login and not (guard.shim_dir() / "codex").exists():
            path = Path(login)
            with contextlib.suppress(OSError):
                text = path.read_text(encoding="utf-8")
                start, end = text.find(shim.MARK_BEGIN), text.find(shim.MARK_END)
                if 0 <= start < end:
                    text = text[:start] + text[end + len(shim.MARK_END):].lstrip("\n")
                    path.write_text(text, encoding="utf-8")
                    run.done(f"the PATH line out of {path}")
                if made and not text.strip():
                    path.unlink()                   # the file connect made, gone as it came
        forget_login()

    # ── check ───────────────────────────────────────────────────────────────
    def preflight(self, runtime: str) -> str:
        if runtime not in self.starts:
            return "Symphony starts Codex only (codex app-server): check it through codex"
        why = self.guard_missing(runtime)
        if why:
            return why
        if not self.checked_command():
            return (f"no workflow of Symphony's has {LAUNCHER_VAR}={LAUNCHER} in its codex.command: its Codex "
                    "sessions cannot say Symphony started them — connect Symphony (with --workflow) and let it "
                    "mark the line")
        if detect.run(["git", "--version"])[0] != 0:
            return "git is not on this computer: the check makes each issue's workspace a worktree"
        return ""

    def checked_command(self) -> str:
        """The codex.command the check runs: the first connected workflow's,
        as it is now, when it still carries the mark."""
        for one in self.kept():
            command = self._command_of(Path(one["path"]))
            if is_marked(command):
                return command
        return ""

    def driver(self, found: detect.Found) -> SymphonyDriver:
        return SymphonyDriver(self, found)


# ── the check's tracker ──────────────────────────────────────────────────────
class Tracker:
    """Linear's GraphQL as Symphony 0.0.3 asks it (``SymphonyLinearPoll``,
    ``SymphonyLinearIssuesById``), for the check's issues only, on
    127.0.0.1. An issue is ``Todo`` until its run ended (the workflow's
    after_run hook leaves ``done-<identifier>``), then ``Human Review``:
    neither active nor terminal, so Symphony neither runs it again nor
    removes its workspace."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.issues: list[dict[str, str]] = []
        self.lock = threading.Lock()
        tracker = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(size, 1_000_000)) or b"{}")
                    got = tracker.answer(body) if self.path == "/graphql" else {"errors": [{"message": "not here"}]}
                except (ValueError, TypeError):
                    got = {"errors": [{"message": "a request is one JSON object"}]}
                data = json.dumps(got).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:  # noqa: ANN401
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, name="axor-symphony-tracker", daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/graphql"

    def add(self, n: int, task: str) -> str:
        identifier = f"AXC-{n}"
        with self.lock:
            self.issues.append({"id": f"axor-check-{n}", "identifier": identifier,
                                "title": f"axor check {n}", "description": task,
                                "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")})
        return identifier

    def done(self, identifier: str) -> bool:
        return (self.folder / f"done-{identifier}").exists()

    def _state(self, issue: Mapping[str, str]) -> str:
        return "Human Review" if self.done(issue["identifier"]) else "Todo"

    def _node(self, issue: Mapping[str, str]) -> dict[str, Any]:
        return {"id": issue["id"], "identifier": issue["identifier"], "title": issue["title"],
                "description": issue["description"], "priority": None, "state": {"name": self._state(issue)},
                "branchName": None, "url": None, "assignee": None, "labels": {"nodes": []},
                "inverseRelations": {"nodes": []}, "createdAt": issue["at"], "updatedAt": issue["at"]}

    def answer(self, body: Mapping[str, Any]) -> dict[str, Any]:
        query = str(body.get("query") or "")
        variables = body.get("variables") if isinstance(body.get("variables"), dict) else {}
        with self.lock:
            issues = list(self.issues)
        if "SymphonyLinearIssuesById" in query:
            ids = set(variables.get("ids") or [])
            return {"data": {"issues": {"nodes": [self._node(i) for i in issues if i["id"] in ids]}}}
        if "SymphonyLinearPoll" in query:
            states = {str(s).strip().lower() for s in variables.get("stateNames") or []}
            nodes = [self._node(i) for i in issues if self._state(i).lower() in states]
            return {"data": {"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
        if "viewer" in query:
            return {"data": {"viewer": {"id": "axor-check"}}}
        return {"errors": [{"message": "the check's tracker answers Symphony's issue queries only"}]}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class SymphonyDriver:
    """Each agent of the check is an issue of the check's own tracker, run
    by Symphony in a new worktree of the scratch repository."""

    name = "symphony"

    def __init__(self, tool: Symphony, found: detect.Found) -> None:
        self.tool = tool
        self.found = found

    def workflow(self, repo: Path, folder: Path, tracker: Tracker, command: str) -> str:
        q = shlex.quote
        front = {
            "tracker": {"kind": "linear", "endpoint": tracker.url, "api_key": "axor-check",
                        "project_slug": "axor-check", "active_states": ["Todo"],
                        "terminal_states": ["Done", "Closed", "Cancelled"]},
            "polling": {"interval_ms": 1000},
            "workspace": {"root": str(folder / "workspaces")},
            "hooks": {"after_create": f'git -C {q(str(repo))} worktree add -q -b "axor-check-$(basename "$PWD")" '
                                      '"$PWD" main',
                      "after_run": f': > {q(str(folder))}/done-"$(basename "$PWD")"', "timeout_ms": 60000},
            "agent": {"max_concurrent_agents": 1, "max_turns": 1},
            "codex": {"command": command, "approval_policy": "never", "thread_sandbox": "workspace-write",
                      "turn_sandbox_policy": {"type": "workspaceWrite", "writableRoots": [str(folder / "workspaces")],
                                              "readOnlyAccess": {"type": "fullAccess"}, "networkAccess": True}},
            "observability": {"dashboard_enabled": False},
        }
        # JSON is YAML: Symphony reads the front matter as it is written
        return f"---\n{json.dumps(front)}\n---\n{{{{ issue.description }}}}\n"

    def prepare(self, repo: Path) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        command = self.tool.checked_command()
        if not command:
            raise CheckError("no workflow of Symphony's carries axor's mark: connect Symphony first")
        folder = Path(tempfile.mkdtemp(prefix="axor-symphony-check-"))
        (folder / "workspaces").mkdir()
        tracker = Tracker(folder)
        try:
            (folder / WORKFLOW).write_text(self.workflow(repo, folder, tracker, command), encoding="utf-8")
            env = {k: v for k, v in self.tool.env.items() if k != "LINEAR_API_KEY"}
            env["NO_PROXY"] = ",".join(x for x in (env.get("NO_PROXY"), "127.0.0.1", "localhost") if x)
            out = open(folder / "symphony.out", "wb")  # noqa: SIM115 - closed in cleanup
            proc = subprocess.Popen([*self.found.command, ACK, "--logs-root", str(folder / "log"),
                                     str(folder / WORKFLOW)], cwd=str(folder), env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            tracker.close()
            with contextlib.suppress(OSError):
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
            raise CheckError(f"Symphony did not start: {exc}") from exc
        return {"repo": repo, "folder": folder, "tracker": tracker, "proc": proc, "out": out}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        return {"issue": ctx["tracker"].add(n, task)}

    def said(self, ctx: dict[str, Any]) -> str:
        """The end of what Symphony printed, and of its log."""
        tails = []
        for path in (ctx["folder"] / "symphony.out", *sorted((ctx["folder"] / "log").glob("**/*.log*"))):
            with contextlib.suppress(OSError):
                lines = [x for x in path.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
                tails += lines[-3:]
        return " ".join(" | ".join(tails[-4:]).split())[:300]

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float,
             sleep: Callable[[float], None] = time.sleep) -> str:
        until = time.monotonic() + timeout
        issue = handle["issue"]
        while True:
            if ctx["tracker"].done(issue):
                return self._failed(ctx, issue)
            code = ctx["proc"].poll()
            if code is not None:
                return f"Symphony stopped (exit {code}) before {issue} was done: {self.said(ctx) or 'it said nothing'}"
            if time.monotonic() >= until:
                return f"issue {issue} did not finish in {int(timeout // 60)} minutes"
            sleep(POLL_S)

    def _failed(self, ctx: dict[str, Any], issue: str) -> str:
        """Symphony's words when its run of ``issue`` failed; "" when it did not say so."""
        for path in sorted((ctx["folder"] / "log").glob("**/*.log*")):
            with contextlib.suppress(OSError):
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if "Agent run failed" in line and issue in line:
                        return f"Symphony's run of {issue} failed: {' '.join(line.split())[:240]}"
        return ""

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        import shutil

        said: list[str] = []
        proc: subprocess.Popen = ctx["proc"]
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=STOP_S)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.wait(timeout=STOP_S)
                except subprocess.TimeoutExpired:
                    said.append(f"Symphony (process {proc.pid}) did not stop")
        ctx["tracker"].close()
        with contextlib.suppress(OSError):
            ctx["out"].close()
        shutil.rmtree(ctx["folder"], ignore_errors=True)
        return said


ADAPTER = Symphony
