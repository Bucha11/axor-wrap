"""Claude Squad (smtg-ai/claude-squad), tested with 1.0.20 at commit 070eb938.

Claude Squad is a terminal app (Go) that runs each agent as a program in a
tmux session of its own (``claudesquad_<title>``), in a git worktree under
``~/.claude-squad/worktrees``. It has no plugins, no MCP or ACP settings of
its own and no command that starts a task: what it reads is
``~/.claude-squad/config.json``, whose ``default_program`` and ``profiles``
are the command lines it runs, through tmux's shell. On its first start it
writes there the path ``which claude`` found, which is past axor's shim on
most computers. So it hands work to axor as Orca and bb do, through the
agents it starts, and ``connect`` does, each step asked:

- gives those agents axor's work tools: ``--mcp-config <~/.axor/claudesquad/
  mcp.json>`` (Claude Code) or ``-c mcp_servers.axor_work…`` (Codex) at the
  end of each program that runs ``claude`` or ``codex``, so what they hand
  over is from ``claudesquad``;
- axor's guard for the agent CLIs here, and in a Claude or Codex home a
  program or tmux's server names (``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``);
- points each such program at the shim (``~/.axor/bin/claude``), once the
  shim is there: Claude Squad runs it by the path it has.

Its agents need no mark: tmux sets ``TMUX`` and ``PWD`` (the worktree) for
the program, and a worktree under ``~/.claude-squad/worktrees`` is Claude
Squad's (axor_wrap.agents.events.launcher_of). They load the person's user
settings, so axor's hooks run. A program past the shim, launch arguments that
switch hooks off, a ``PATH`` of tmux's server that finds the agent first,
a home without axor's hooks, and sessions made before with such a program
are said by name.

The check runs Claude Squad itself in a tmux session of its own in the
scratch repository (``<cs> -p "<its program> <no-ask flag>"``), makes each
agent there as a person does (``n``, a title, Enter), types the task into the
agent's pane as Claude Squad's own prompt does, and quits it after; the
sessions it saved for the check are taken out of its state.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import install as hooks
from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps
from axor_wrap.tools.t3code import _args_off

TESTED = detect.TESTED["claudesquad"]
COMMIT = "070eb938"
LAUNCHER = "claudesquad"
MCP_NAME = "axor_work"
TMUX_PREFIX = "claudesquad_"            # tmux.TmuxPrefix
BINARIES = {"claude": "claude-code", "codex": "codex"}
# what keeps the check's agents from asking: hooks still run in both
NO_ASK = {"claude-code": "--dangerously-skip-permissions", "codex": "--dangerously-bypass-approvals-and-sandbox"}
# what an agent's pane shows while it waits for a person (tmux.go HasUpdated, Claude Code's prompt)
ASKS = ("No, and tell Claude what to do differently", "Do you want to proceed?", "Yes, allow once")
HOME_VARS = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VERSION_LINE = re.compile(r"\bversion\s+v?(\d+\.\d+\.\d+\S*)")
POLL_S = 5.0
PACE = 1.0                      # every pause of the check, times this (tests make it short)
STILL = 3                       # polls without a change: the agent is done
START_S = 120.0


# ── what Claude Squad is here ───────────────────────────────────────────────
def _nap(seconds: float) -> None:
    time.sleep(seconds * PACE)


def cs_home() -> Path:
    """Claude Squad's folder: ``~/.claude-squad`` (config.GetConfigDir)."""
    return Path.home() / ".claude-squad"


def config_path() -> Path:
    return cs_home() / "config.json"


def state_path() -> Path:
    return cs_home() / "state.json"


def commands(env: Mapping[str, str]) -> list[str]:
    """Where Claude Squad's binary may be: ``claude-squad`` (Homebrew), ``cs``
    (its install.sh), on PATH or in ``~/.local/bin``."""
    out = []
    for name in ("claude-squad", "cs"):
        found = shutil.which(name, path=env.get("PATH"))
        if found:
            out.append(found)
    local = Path(env.get("HOME") or Path.home()) / ".local" / "bin"
    for name in ("cs", "cs.exe", "claude-squad"):
        path = local / name
        if path.is_file() and os.access(path, os.X_OK):
            out.append(str(path))
    return list(dict.fromkeys(out))


def find(env: Mapping[str, str] | None = None) -> detect.Found | None:
    """Claude Squad says ``cs version 1.0.20`` and its releases' URL; another
    program named ``cs`` is not it. Not on Windows: it runs its agents in tmux."""
    if sys.platform.startswith("win"):
        return None
    env = os.environ if env is None else env
    for command in commands(env):
        code, out, err = detect.run([command, "version"], env=env)
        said = f"{out}\n{err}"
        if code != 0 or "claude-squad" not in said:
            continue
        got = _VERSION_LINE.search(said)
        version = detect.version_in(got.group(1)) if got else ""
        note = "" if version else "Claude Squad did not say its version"
        return detect.Found("claudesquad", (command,), version, version in TESTED, note)
    return None


# ── a program, as Claude Squad runs it (tmux new-session … <program>) ───────
def words_of(line: str) -> list[tuple[int, int, str]]:
    """Each shell word of ``line``: (start, end, its value unquoted). A line
    the shell would not take is one word."""
    out: list[tuple[int, int, str]] = []
    i, n = 0, len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break
        start, quote = i, ""
        while i < n and (quote or not line[i].isspace()):
            c = line[i]
            if quote:
                if c == quote:
                    quote = ""
                elif c == "\\" and quote == '"':
                    i += 1
            elif c in "'\"":
                quote = c
            elif c == "\\":
                i += 1
            i += 1
        raw = line[start:i]
        try:
            value = " ".join(shlex.split(raw)) if raw else ""
        except ValueError:
            return [(0, n, line)]
        out.append((start, min(i, n), value))
    return out


def parts(program: str) -> tuple[dict[str, str], tuple[int, int, str] | None, list[str]]:
    """The variables a program sets before its command, the command's word,
    and the words after it."""
    variables: dict[str, str] = {}
    words = words_of(program)
    for k, (start, end, value) in enumerate(words):
        if _ASSIGN.match(value):
            name, _, val = value.partition("=")
            variables[name] = val
            continue
        if value == "env":
            continue
        return variables, (start, end, value), [w[2] for w in words[k + 1:]]
    return variables, None, []


def runtime_of(program: str) -> str:
    """claude-code or codex when the program runs that agent CLI, else ""."""
    _, binary, _ = parts(program)
    if binary is None:
        return ""
    name = os.path.basename(binary[2].replace("\\", "/"))
    return BINARIES.get(name.removesuffix(".exe"), "")


def mcp_file() -> Path:
    return state.folder() / LAUNCHER / "mcp.json"


def work_args(runtime: str) -> list[str]:
    """What gives the agent axor's work tools, from Claude Squad."""
    program, *first = guard.command()
    args = [*first, "work", "mcp", "--from", LAUNCHER]
    if runtime == "claude-code":
        return ["--mcp-config", str(mcp_file())]
    return ["-c", f"mcp_servers.{MCP_NAME}.command={json.dumps(program)}",
            "-c", f"mcp_servers.{MCP_NAME}.args={json.dumps(args)}"]


def write_mcp_file() -> Path:
    program, *first = guard.command()
    path = mcp_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {MCP_NAME: {
        "type": "stdio", "command": program, "args": [*first, "work", "mcp", "--from", LAUNCHER]}}},
        indent=2) + "\n", encoding="utf-8")
    return path


def shim_of(runtime: str) -> Path:
    return guard.shim_dir() / guard.AGENT_BINARIES[runtime]


def compose(was: str, *, work: bool, shim: bool) -> str:
    """The program as axor makes it from what it was: the shim's path in
    place of the agent's, the work tools at the end. Words of the person's
    are kept as they wrote them."""
    runtime = runtime_of(was)
    if not runtime or not (work or shim):
        return was
    _, binary, _ = parts(was)
    line = was.rstrip()
    if shim and binary is not None:
        line = line[:binary[0]] + shlex.quote(str(shim_of(runtime))) + line[binary[1]:]
    if work:
        line = f"{line} {shlex.join(work_args(runtime))}"
    return line


def strip(program: str, binary_was: str = "") -> str:
    """axor's words out of a program the person changed since: the work
    tools, and the shim's path back to ``binary_was``."""
    runtime = runtime_of(program)
    words = words_of(program)
    drop: set[int] = set()
    for k, (_, _, value) in enumerate(words):
        if value == "--mcp-config" and k + 1 < len(words) and words[k + 1][2] == str(mcp_file()):
            drop |= {k, k + 1}
        if value == "-c" and k + 1 < len(words) and words[k + 1][2].startswith(f"mcp_servers.{MCP_NAME}."):
            drop |= {k, k + 1}
    line = program
    for k in sorted(drop, reverse=True):
        start, end, _ = words[k]
        line = line[:start].rstrip() + (" " if line[end:].strip() else "") + line[end:].lstrip()
    _, binary, _ = parts(line)
    if runtime and binary is not None and binary_was and binary[2] == str(shim_of(runtime)):
        line = line[:binary[0]] + binary_was + line[binary[1]:]
    return line.strip()


def places(config: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """(where, words, program) of each command line Claude Squad runs: its
    default program (unless it names a profile) and each profile's."""
    out = []
    profiles = config.get("profiles") if isinstance(config.get("profiles"), list) else []
    names = {p.get("name") for p in profiles if isinstance(p, dict)}
    default = config.get("default_program")
    if isinstance(default, str) and default.strip() and default not in names:
        out.append(("default_program", "default program", default))
    for p in profiles:
        if isinstance(p, dict) and isinstance(p.get("program"), str) and isinstance(p.get("name"), str):
            out.append((f"profiles.{p['name']}", f"profile {p['name']}", p["program"]))
    return out


def get_place(config: Mapping[str, Any], where: str) -> str | None:
    if where == "default_program":
        value = config.get("default_program")
        return value if isinstance(value, str) else None
    name = where.removeprefix("profiles.")
    for p in config.get("profiles") or []:
        if isinstance(p, dict) and p.get("name") == name and isinstance(p.get("program"), str):
            return p["program"]
    return None


def set_place(config: dict[str, Any], where: str, program: str) -> None:
    if where == "default_program":
        config["default_program"] = program
        return
    name = where.removeprefix("profiles.")
    for p in config.get("profiles") or []:
        if isinstance(p, dict) and p.get("name") == name:
            p["program"] = program


def _expand(value: str) -> str:
    return str(Path(value).expanduser()) if value.startswith("~") else value


def cs_processes(found: detect.Found | None, proc: Path = Path("/proc")) -> list[int]:
    """This user's Claude Squad processes (its app, its auto-yes daemon),
    where this system shows them (Linux /proc)."""
    if found is None or not proc.is_dir():
        return []
    want = os.path.realpath(found.command[0])
    uid = os.getuid() if hasattr(os, "getuid") else None
    out = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if uid is not None and entry.stat().st_uid != uid:
                continue
            exe = os.path.realpath(entry / "exe")
        except OSError:
            continue
        if exe == want:
            out.append(int(entry.name))
    return out


def daemon_pid() -> int:
    """The pid in Claude Squad's ``daemon.pid`` when that process runs; 0 when not."""
    try:
        pid = int((cs_home() / "daemon.pid").read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0
    if pid <= 0:
        return 0
    if os.name == "nt":
        return pid                  # os.kill would end it there: the file is taken at its word
    try:
        os.kill(pid, 0)
    except (OSError, SystemError):
        return 0
    return pid


# ── the adapter ─────────────────────────────────────────────────────────────
class ClaudeSquad(Adapter):
    name = "claudesquad"
    words = "Claude Squad"

    def __init__(self, env: Mapping[str, str] | None = None,
                 processes: Callable[[detect.Found | None], Iterable[int]] | None = None) -> None:
        super().__init__(env)
        self.processes = processes or cs_processes

    def found(self) -> detect.Found | None:
        return find(self.env)

    # ── tmux, Claude Squad's settings ────────────────────────────────────────
    def tmux(self, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
        exe = shutil.which("tmux", path=self.env.get("PATH"))
        if not exe:
            return 127, "", "tmux is not on PATH"
        env = {k: v for k, v in self.env.items() if k not in ("TMUX", "TMUX_PANE")}
        return detect.run([exe, *args], env=env, timeout=timeout)

    def tmux_env(self) -> dict[str, str]:
        """tmux's server's global environment, which every session Claude
        Squad makes starts with; {} when no server runs."""
        code, out, _ = self.tmux("show-environment", "-g")
        if code != 0:
            return {}
        got = {}
        for line in out.splitlines():
            name, sep, value = line.partition("=")
            if sep and not name.startswith("-"):
                got[name] = value
        return got

    def read_config(self) -> dict[str, Any] | None:
        """Claude Squad's settings; None when it has written none yet. A file
        that is not a JSON object stops the step (Claude Squad runs on its
        defaults then, and axor writes nothing over it)."""
        path = config_path()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StepFailed(f"Claude Squad's settings ({path}) were not read: {exc}") from exc
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise StepFailed(f"Claude Squad's settings ({path}) are not valid JSON: it runs on its defaults "
                             "until you fix the file; fix it first") from exc
        if not isinstance(data, dict):
            raise StepFailed(f"Claude Squad's settings ({path}) are not a JSON object: fix the file first")
        return data

    def write_json(self, path: Path, data: Any) -> None:  # noqa: ANN401 - a JSON value
        """The whole file, replaced at once, with the mode it had (0644 when
        new, as Claude Squad writes it)."""
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
        fd, tmp = tempfile.mkstemp(prefix=".axor-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise StepFailed(f"{path} was not written: {exc}") from exc

    def agent_places(self, config: Mapping[str, Any] | None) -> list[tuple[str, str, str, str]]:
        """(where, words, program, runtime) of each program that runs claude or codex."""
        return [(w, words, p, r) for w, words, p in places(config or {}) if (r := runtime_of(p))]

    def _change(self, where: str, *, work: bool | None = None, shim: bool | None = None) -> str:
        """Sets axor's parts of one program; the program now."""
        config = self.read_config()
        if config is None:
            raise StepFailed(f"Claude Squad's settings ({config_path()}) are gone")
        programs = dict(state.tool(self.name).get("programs") or {})
        current = get_place(config, where)
        if current is None:
            raise StepFailed(f"{where} is no longer in {config_path()}")
        mine = programs.get(where) or {}
        if mine and current != compose(mine["was"], work=mine.get("work", False), shim=mine.get("shim", False)):
            mine = {}                       # the person changed it since: what it is now is theirs
        if not mine:
            mine = {"was": current, "work": False, "shim": False}
        if work is not None:
            mine["work"] = work
        if shim is not None:
            mine["shim"] = shim
        now = compose(mine["was"], work=mine["work"], shim=mine["shim"])
        set_place(config, where, now)
        self.write_json(config_path(), config)
        programs[where] = mine
        state.change(self.name, lambda e: e.update(programs=programs))
        return now

    # ── connect, disconnect ──────────────────────────────────────────────────
    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        config = self.read_config()
        if config is None:
            run.not_done(f"Claude Squad has not written its settings yet ({config_path()}): start it once in a "
                         "repository and quit, then connect again — its agents get no work tools until then")
            return
        mine = self.agent_places(config)
        if not mine:
            run.not_done("none of Claude Squad's programs runs claude or codex: no work tools to add, "
                         "and axor guards no other program")
        else:
            listed = ", ".join(words for _, words, _, _ in mine)
            if run.ask(f"Give the agents Claude Squad starts axor's work tools ({MCP_NAME}: `axor-wrap work mcp`), "
                       f"at the end of Claude Squad's {listed} in {config_path()}?"):
                write_mcp_file()
                for where, _, _, _ in mine:
                    self._change(where, work=True)
                state.change(self.name, lambda e: e.update(entry=True))
                run.done(f"Claude Squad: its {listed} give their agents axor's work tools ({MCP_NAME}: axor_submit, "
                         "axor_wait, …) in sessions made from now on")
                if any(program.strip() == "claude" for _, _, program, _ in mine):
                    run.not_done("Claude Squad's auto-yes knows Claude's prompts only when its program is exactly "
                                 "`claude`: with axor's words added, auto-yes no longer answers them")
            else:
                run.not_done("Claude Squad: no work tools — its agents cannot hand work to axor")
        for _, words, _, runtime in self.agent_places(config):
            if runtime not in guard.runtimes_here():
                run.not_done(f"Claude Squad: its {words} runs {guard.WORDS[runtime]}, which is not on this computer")
        for words, program in ((w, p) for _, w, p in places(config) if not runtime_of(p)):
            run.not_done(f"Claude Squad: its {words} runs {program.split()[0] if program.split() else '(nothing)'}, "
                         "which axor does not guard: its sessions run unguarded")

    def connect_guard(self, run: Steps, runtimes: list[str] | None = None) -> None:
        super().connect_guard(run, runtimes)
        runtimes = guard.runtimes_here() if runtimes is None else runtimes
        added: list[dict[str, str]] = list(state.tool(self.name).get("homes") or [])
        for runtime in runtimes:
            for where, home in self.homes(runtime):
                if hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    run.done(f"{guard.WORDS[runtime]}: axor's hooks are already in {home} ({where})")
                    continue
                if not run.ask(f"Put axor's hooks in {home}, the {guard.WORDS[runtime]} home of {where}?"):
                    run.not_done(f"{guard.WORDS[runtime]}: no hooks in {home} — agents Claude Squad starts with it "
                                 "run unguarded (level none)")
                    continue
                try:
                    path = hooks.install(runtime, Path.home(), config_dir=home)
                except (OSError, ValueError) as exc:
                    raise StepFailed(f"axor's hooks were not put in {home}: {exc}") from exc
                added.append({"runtime": runtime, "home": str(home)})
                run.done(f"{guard.WORDS[runtime]}: axor's hooks in {path} ({where})")
        if added:
            unique = [dict(t) for t in {tuple(sorted(a.items())) for a in added}]
            state.change(self.name, lambda e: e.update(homes=sorted(unique, key=lambda a: a["home"])))
        self.point_at_shim(run, runtimes)

    def point_at_shim(self, run: Steps, runtimes: list[str]) -> None:
        """Each program that runs claude or codex past the shim runs the
        shim's path instead, once the shim is there."""
        config = self.read_config()
        if config is None:
            return
        for where, words, program, runtime in self.agent_places(config):
            if runtime not in runtimes:
                continue
            past = self.past_the_shim(program, runtime)
            if not past:
                continue
            shim = shim_of(runtime)
            if not shim.exists():
                run.not_done(f"Claude Squad: its {words} runs {past}, past axor's shim, and the shim is not installed")
                continue
            if not run.ask(f"Point Claude Squad's {words} at axor's shim ({shim} instead of {past})?"):
                run.not_done(f"Claude Squad: its {words} runs {past}, past axor's shim — its "
                             f"{guard.WORDS[runtime]} sessions run unguarded (level none)")
                continue
            self._change(where, shim=True)
            run.done(f"Claude Squad: its {words} runs {guard.WORDS[runtime]} through axor's shim ({shim})")
        run.say("restart Claude Squad: it reads its settings when it starts; sessions made before keep the "
                "program they were made with")

    def disconnect_steps(self, run: Steps) -> None:
        programs = dict(state.tool(self.name).get("programs") or {})
        config = self.read_config() if programs else None
        did = False
        if config is not None:
            changed = False
            for where, mine in programs.items():
                current = get_place(config, where)
                if current is None:
                    continue
                ours = compose(mine["was"], work=mine.get("work", False), shim=mine.get("shim", False))
                if current == mine["was"]:
                    continue
                did = True
                if not run.ask(f"Take axor's words out of Claude Squad's {where} in {config_path()}?"):
                    run.not_done(f"Claude Squad: {where} keeps axor's words, as you asked")
                    continue
                if current == ours:
                    set_place(config, where, mine["was"])
                    run.done(f"Claude Squad: {where} is as it was before axor")
                else:
                    _, binary, _ = parts(mine["was"])
                    set_place(config, where, strip(current, mine["was"][binary[0]:binary[1]] if binary else ""))
                    run.done(f"Claude Squad: {where} was changed since; axor's words are out of it")
                changed = True
            if changed:
                self.write_json(config_path(), config)
        with contextlib.suppress(FileNotFoundError):
            mcp_file().unlink()
        state.change(self.name, lambda e: [e.pop(k, None) for k in ("programs", "entry")])
        if not did:
            run.done("Claude Squad: nothing of axor's in its settings")
        run.say("restart Claude Squad for its new sessions to run without axor's words")

    def disconnect_guard(self, run: Steps) -> None:
        for one in state.tool(self.name).get("homes") or []:
            runtime, home = one.get("runtime"), one.get("home")
            if runtime not in guard.RUNTIMES or not home:
                continue
            if not run.ask(f"Take axor's hooks out of {home}?"):
                run.not_done(f"{guard.WORDS[runtime]}: axor's hooks stay in {home}, as you asked")
                continue
            try:
                gone = guard._uninstall_in(Path(home), runtime)
            except (OSError, ValueError) as exc:
                run.not_done(f"{guard.WORDS[runtime]}: axor's hooks are still in {home}: {exc}")
                continue
            if gone is not None:
                run.done(f"{guard.WORDS[runtime]}: axor's hooks out of {gone}")
        state.change(self.name, lambda e: e.pop("homes", None))
        super().disconnect_guard(run)

    # ── the guard where Claude Squad starts its agents ──────────────────────
    def past_the_shim(self, program: str, runtime: str, tmux_env: Mapping[str, str] | None = None) -> str:
        """The agent ``program`` runs when it is not axor's shim; ""
        when it is."""
        variables, binary, _ = parts(program)
        if binary is None:
            return ""
        said = _expand(binary[2])
        shim = os.path.realpath(guard.shim_dir())
        if "/" in said or os.sep in said:
            return "" if os.path.dirname(os.path.realpath(said)) == shim else said
        env = self.tmux_env() if tmux_env is None else tmux_env
        path = variables.get("PATH") or env.get("PATH") or self.env.get("PATH", "")
        first = shutil.which(said, path=path)
        if first and os.path.dirname(os.path.realpath(first)) == shim:
            return ""
        return first or said

    def homes(self, runtime: str) -> list[tuple[str, Path]]:
        """(where it is set, the home) of each Claude or Codex home Claude
        Squad starts ``runtime`` with that is not the person's own."""
        try:
            config = self.read_config()
        except StepFailed:
            config = None
        name = HOME_VARS[runtime]
        own = (Path.home() / (".claude" if runtime == "claude-code" else ".codex")).resolve()
        out: list[tuple[str, Path]] = []
        env = self.tmux_env()
        if env.get(name):
            out.append((f"{name} in tmux's server environment", Path(_expand(env[name]))))
        for _, words, program, rt in self.agent_places(config):
            variables, _, _ = parts(program)
            if rt == runtime and variables.get(name):
                out.append((f"{name} in Claude Squad's {words}", Path(_expand(variables[name]))))
        seen: set[Path] = set()
        kept = []
        for where, home in out:
            real = home.resolve()
            if real == own or real in seen:
                continue
            seen.add(real)
            kept.append((where, home))
        return kept

    def overrides(self, runtime: str, *, homes: bool = True) -> list[str]:
        """Why Claude Squad starts ``runtime`` where axor's guard is not, each
        by the name of what sets it; [] when nothing does."""
        try:
            config = self.read_config()
        except StepFailed as exc:
            return [str(exc)]
        words_rt = guard.WORDS[runtime]
        binary = guard.AGENT_BINARIES[runtime]
        env = self.tmux_env()
        out: list[str] = []
        if config is None:
            first = self.past_the_shim(binary, runtime, env)
            if first:
                out.append(f"Claude Squad has not written its settings yet: on its first start it writes the path "
                           f"of {binary} it finds ({first}, past axor's shim) — start it once, then "
                           "`axor-wrap tools connect claudesquad`")
        for _, words, program, rt in self.agent_places(config):
            if rt != runtime:
                continue
            past = self.past_the_shim(program, runtime, env)
            _, bin_word, args = parts(program)
            if past and bin_word is not None and ("/" in bin_word[2] or os.sep in bin_word[2]):
                out.append(f"Claude Squad's {words} runs {past}, past axor's shim: its {words_rt} sessions run "
                           f"unguarded — `axor-wrap tools connect claudesquad` points it at {shim_of(runtime)}")
            elif past:
                where = "tmux's server PATH" if env.get("PATH") else "PATH"
                out.append(f"{where} finds {binary} at {past} before axor's shim, and Claude Squad's {words} runs "
                           f"it by name: put {guard.shim_dir()} first there (tmux keeps the PATH it started with: "
                           "`tmux kill-server` ends its sessions) or let connect point it at the shim")
            out += [f"the arguments of Claude Squad's {words} ({why})" for why in _args_off(runtime, shlex.join(args))]
        for title, program in self.sessions():
            if runtime_of(program) != runtime:
                continue
            past = self.past_the_shim(program, runtime, env)
            _, _, args = parts(program)
            why = [f"runs {past}, past axor's shim"] if past else []
            why += _args_off(runtime, shlex.join(args))
            if why:
                out.append(f"Claude Squad's session {title} (made before) {'; '.join(why)}: kill it there (D) "
                           "and make it again")
        if homes:
            for where, home in self.homes(runtime):
                if not hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    out.append(f"{where} is {home}, where axor's hooks are not: Claude Squad starts {words_rt} with "
                               "that home unguarded — `axor-wrap tools connect claudesquad` puts them there")
        return out

    def sessions(self) -> list[tuple[str, str]]:
        """(title, program) of each session Claude Squad keeps (state.json)."""
        try:
            data = json.loads(state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = data.get("instances") if isinstance(data, dict) else None
        if isinstance(items, str):
            with contextlib.suppress(ValueError):
                items = json.loads(items)
        return [(str(i.get("title") or "?"), i["program"]) for i in items or []
                if isinstance(i, dict) and isinstance(i.get("program"), str)]

    def guard_missing(self, runtime: str) -> str:
        return "; ".join(x for x in (super().guard_missing(runtime), *self.overrides(runtime)) if x)

    # ── check ───────────────────────────────────────────────────────────────
    def check_program(self, runtime: str) -> str:
        """The program the check runs for ``runtime``: Claude Squad's own for
        it, with the agent's no-ask flag; "" when it has none."""
        try:
            config = self.read_config()
        except StepFailed:
            return ""
        for _, _, program, rt in self.agent_places(config):
            if rt == runtime:
                return f"{program.rstrip()} {NO_ASK[runtime]}"
        return ""

    def preflight(self, runtime: str) -> str:
        why = self.guard_missing(runtime)
        if why:
            return why
        if not shutil.which("tmux", path=self.env.get("PATH")):
            return "tmux is not on PATH: Claude Squad runs its agents in tmux"
        if not self.check_program(runtime):
            return (f"none of Claude Squad's programs runs {guard.AGENT_BINARIES[runtime]}: it starts no "
                    f"{guard.WORDS[runtime]} here (add a profile for it in {config_path()})")
        running = sorted(set(self.processes(self.found())) | ({daemon_pid()} - {0}))
        if running:
            return (f"Claude Squad is running here (pid {', '.join(map(str, running))}): the check runs it itself "
                    "and it keeps one list of sessions — quit it (and its auto-yes daemon) first")
        return ""

    def driver(self, found: detect.Found) -> ClaudeSquadDriver:
        return ClaudeSquadDriver(self, found)


class ClaudeSquadDriver:
    """Each agent of the check is a Claude Squad session, made in Claude
    Squad itself, which runs in a tmux session of the check's."""

    name = "claudesquad"

    def __init__(self, cs: ClaudeSquad, found: detect.Found) -> None:
        self.cs = cs
        self.found = found

    def _pane(self, session: str) -> str | None:
        code, out, _ = self.cs.tmux("capture-pane", "-p", "-t", session)
        return out if code == 0 else None

    def _alive(self, session: str) -> bool:
        return self.cs.tmux("has-session", "-t", session)[0] == 0

    def _keys(self, session: str, *keys: str, literal: bool = False) -> None:
        self.cs.tmux("send-keys", "-t", session, *(["-l"] if literal else []), *keys)

    def _settle(self, session: str, until: float) -> str | None:
        """The pane once it shows something and stops changing; None when
        the session ended or the time ran out."""
        last = None
        while time.monotonic() < until:
            now = self._pane(session)
            if now is None:
                return None
            if now.strip() and now == last:
                return now
            last = now
            _nap(min(POLL_S, 1.0))
        return None

    def prepare(self, repo: Path) -> dict[str, Any]:
        return {"repo": repo, "tui": "", "titles": [], "daemon": daemon_pid()}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        if not ctx["tui"]:
            program = self.cs.check_program(runtime)
            tui = f"axor-check-{secrets.token_hex(4)}"
            code, out, err = self.cs.tmux("new-session", "-d", "-s", tui, "-x", "200", "-y", "50",
                                          "-c", str(ctx["repo"]),
                                          shlex.join([*self.found.command, "-p", program]))
            if code != 0:
                raise CheckError(f"Claude Squad did not start in tmux: {_said(out, err, code)}")
            ctx["tui"] = tui
            if self._settle(tui, time.monotonic() + START_S) is None:
                raise CheckError("Claude Squad did not show its list: " + (self._pane(tui) or "it ended").strip()[-300:])
        # a title of letters and digits none of which is a key of its list (n, D, c, r, p, q, k, j, o, y…)
        title = f"axe{n}x{secrets.randbelow(10 ** 6):06d}"
        self._keys(ctx["tui"], "Escape")            # a help screen it shows once goes with any key
        _nap(0.5)
        self._keys(ctx["tui"], "n")
        _nap(1.0)
        self._keys(ctx["tui"], title, literal=True)
        _nap(0.5)
        self._keys(ctx["tui"], "Enter")
        ctx["titles"].append(title)
        session = TMUX_PREFIX + title
        until = time.monotonic() + START_S
        while not self._alive(session):
            if time.monotonic() >= until:
                raise CheckError(f"Claude Squad did not start agent {n}: "
                                 + (self._pane(ctx["tui"]) or "it ended").strip()[-300:])
            _nap(1.0)
        before = self._settle(session, time.monotonic() + START_S)
        if before is None:
            raise CheckError(f"agent {n} of Claude Squad did not come up in its session")
        # as Claude Squad's own prompt does (instance.SendPrompt): the keys, a pause, Enter
        self._keys(session, " ".join(task.split()), literal=True)
        _nap(0.3)
        self._keys(session, "Enter")
        return {"session": session, "title": title, "before": before}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float) -> str:
        until = time.monotonic() + timeout
        last, still, moved = handle.get("before"), 0, False
        while True:
            now = self._pane(handle["session"])
            if now is None:
                return ""                           # the agent's program ended
            if any(a in now for a in ASKS):
                return (f"agent {handle['title']} waits for an answer in Claude Squad: the check asks nothing, so "
                        "something else asked (your managed policy may keep the agent asking)")
            if now != last:
                moved, still, last = True, 0, now
            elif moved:
                still += 1
                if still >= STILL:
                    return ""
            if time.monotonic() >= until:
                return f"agent {handle['title']} did not finish in {int(timeout // 60)} minutes"
            _nap(POLL_S)

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said: list[str] = []
        tui = ctx.get("tui")
        if tui and self._alive(tui):
            self._keys(tui, "Escape")
            _nap(0.3)
            self._keys(tui, "q")                    # it saves its sessions as it quits
            until = time.monotonic() + 15
            while self._alive(tui) and time.monotonic() < until:
                _nap(0.5)
            if self._alive(tui):
                self.cs.tmux("kill-session", "-t", tui)
                said.append("Claude Squad did not quit when asked: its tmux session was ended")
        for title in ctx.get("titles") or []:
            if self._alive(TMUX_PREFIX + title):
                self.cs.tmux("kill-session", "-t", TMUX_PREFIX + title)
        pid = daemon_pid()
        if pid and pid != ctx.get("daemon"):
            # it quit into its auto-yes daemon (auto_yes in its settings), which holds the check's sessions
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
            with contextlib.suppress(OSError):
                (cs_home() / "daemon.pid").unlink()
        titles = set(ctx.get("titles") or [])
        if titles and state_path().exists():
            try:
                data = json.loads(state_path().read_text(encoding="utf-8"))
                items = data.get("instances")
                raw = isinstance(items, str)
                listed = json.loads(items) if raw else items
                if isinstance(listed, list):
                    kept = [i for i in listed if not (isinstance(i, dict) and i.get("title") in titles)]
                    if len(kept) != len(listed):
                        data["instances"] = json.dumps(kept) if raw else kept
                        self.cs.write_json(state_path(), data)
            except (OSError, ValueError, AttributeError, StepFailed) as exc:
                said.append(f"the check's sessions stay in Claude Squad's list ({state_path()}): {exc}")
        return said


def _said(out: str, err: str, code: int) -> str:
    return " ".join((err.strip() or out.strip() or f"exited {code}").split())[:300]


ADAPTER = ClaudeSquad
