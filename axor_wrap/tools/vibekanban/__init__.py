"""Vibe Kanban (BloopAI/vibe-kanban), tested with 0.1.48 at commit 09576b3e.

Vibe Kanban is a kanban board that runs coding agents, each in a git worktree
of its own (``/var/tmp/vibe-kanban/worktrees`` on Linux, the temp folder
elsewhere, or ``<workspace dir>/.vibe-kanban-workspaces``). It is a local
server (``npx vibe-kanban``) with a REST API on 127.0.0.1; the port is in
``<temp>/vibe-kanban/vibe-kanban.port``. It has no plugins, and it adds
custom ACP agents only from the public ACP registry, so axor cannot be one of
its agents. What it offers, and what ``connect`` uses, is its profiles: one
settings block per agent and variant (``CLAUDE_CODE:DEFAULT``, ``CODEX:PLAN``
…), kept in ``profiles.json`` of its data folder, with a base command, extra
arguments and an environment of their own.

- It starts Claude Code as ``npx -y @anthropic-ai/claude-code@latest -p
  --output-format=stream-json …`` and Codex as ``npx -y @openai/codex@<pin>
  app-server``: copies from npm, past axor's shim. Their user settings, where
  axor's hooks are, still load (no ``--setting-sources``), but the shim's
  "hooks stay on" in a repository that switches them off does not hold, and
  which binary runs is not the person's own. ``connect`` sets each Claude and
  Codex profile's ``base_command_override`` to axor's shim, so Vibe Kanban
  starts the person's own ``claude`` and ``codex`` through it.
- The work tools: Claude's profiles get ``--mcp-config=<file>`` (a file under
  ``~/.axor/vibekanban``, the server ``axor_work`` = ``axor-wrap work mcp
  --from vibekanban``), Codex's two ``-c mcp_servers.axor_work.…`` overrides.
  Only agents Vibe Kanban starts get them, so any of them can hand work to
  axor (it is a caller of axor, not an engine: it starts the same CLIs axor
  starts).
- Its agents say they are Vibe Kanban's on their own: it puts
  ``VK_WORKSPACE_ID`` into every agent process it starts.

While Vibe Kanban runs, the profiles are read and written through its own API
(``GET``/``PUT /api/profiles``), which keeps the file and reloads them at
once; else the file is written whole and atomically, with its mode, and Vibe
Kanban reads it when it starts.

The check runs its agents as Vibe Kanban workspaces of a scratch repository
it registers (``POST /api/repos``, ``POST /api/workspaces/start`` with
permission ``AUTO``), waits for each run (``GET /api/execution-processes/<id>``)
and removes the workspaces with their branches and the repository after.
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

from axor_wrap.agents import install as hooks
from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps
from axor_wrap.tools.t3code import _args_off

TESTED = detect.TESTED["vibekanban"]
LAUNCHER = "vibekanban"
MARK = "VK_WORKSPACE_ID"             # Vibe Kanban sets it on every agent it starts
MCP_NAME = "axor_work"
EXECUTORS = {"claude-code": "CLAUDE_CODE", "codex": "CODEX"}
RUNTIME_OF = {v: k for k, v in EXECUTORS.items()}
# its built-in profiles at the tested commit (crates/executors/default_profiles.json)
DEFAULTS = {"CLAUDE_CODE": {"DEFAULT": {"CLAUDE_CODE": {"dangerously_skip_permissions": True}}},
            "CODEX": {"DEFAULT": {"CODEX": {"sandbox": "danger-full-access"}}}}
# how it starts each one when nothing overrides it
STARTS = {"claude-code": "npx -y @anthropic-ai/claude-code@latest",
          "codex": "npx -y @openai/codex@0.132.0"}
ROUTER = "npx -y @musistudio/claude-code-router@1.0.66 code"
MODELS = {"claude-code": "haiku", "codex": None}     # the smallest it offers; Codex: its default
NOT_VARIANT = "recently_used_models"
HOME_VARS = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
POLL_S = 5.0
TIMEOUT_S = 15.0


class VkError(Exception):
    """Vibe Kanban's server did not do what it was asked: said as it is."""


# ── where its files are ───────────────────────────────────────────────────────
def data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Its data folder, as ``ProjectDirs::from("ai", "bloop", "vibe-kanban")``
    names it: ``$XDG_DATA_HOME/vibe-kanban`` (``~/.local/share``) on Linux,
    ``~/Library/Application Support/ai.bloop.vibe-kanban`` on macOS,
    ``%APPDATA%\\bloop\\vibe-kanban\\data`` on Windows."""
    env = os.environ if env is None else env
    home = Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())
    if os.name == "nt":
        appdata = (env.get("APPDATA") or "").strip()
        return (Path(appdata) if appdata else home / "AppData" / "Roaming") / "bloop" / "vibe-kanban" / "data"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "ai.bloop.vibe-kanban"
    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    return (Path(xdg) if xdg and os.path.isabs(xdg) else home / ".local" / "share") / "vibe-kanban"


def profiles_path(env: Mapping[str, str] | None = None) -> Path:
    return data_dir(env) / "profiles.json"


def temp_dir(env: Mapping[str, str] | None = None) -> Path:
    """The temp folder as Rust's ``env::temp_dir`` finds it."""
    env = os.environ if env is None else env
    names = ("TMP", "TEMP") if os.name == "nt" else ("TMPDIR",)
    for name in names:
        if (env.get(name) or "").strip():
            return Path(env[name])
    return Path(tempfile.gettempdir())


def port_file(env: Mapping[str, str] | None = None) -> Path:
    return temp_dir(env) / "vibe-kanban" / "vibe-kanban.port"


def cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """Where ``npx vibe-kanban`` keeps the binaries it downloads, one folder
    a release (``v0.1.48-<time>``)."""
    env = os.environ if env is None else env
    return Path(env.get("HOME") or env.get("USERPROFILE") or Path.home()) / ".vibe-kanban" / "bin"


# ── its command lines ─────────────────────────────────────────────────────────
def quote(word: str) -> str:
    """One word as Vibe Kanban splits its command lines again: shlex on
    Linux and macOS, the Windows rules (winsplit) there."""
    if os.name == "nt":
        return subprocess.list2cmdline([word])
    return shlex.quote(word)


def split(line: str) -> list[str]:
    if os.name == "nt":
        return winsplit(line)
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def winsplit(line: str) -> list[str]:
    """A command line split as Windows programs split theirs (and winsplit):
    backslashes are literal unless before a quote, ``""`` in quotes is one."""
    out: list[str] = []
    word: list[str] = []
    quoted = started = False
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c == "\\":
            j = i
            while j < n and line[j] == "\\":
                j += 1
            if j < n and line[j] == '"':
                word.append("\\" * ((j - i) // 2))
                if (j - i) % 2:
                    word.append('"')
                    j += 1
            else:
                word.append("\\" * (j - i))
            started, i = True, j
            continue
        if c == '"':
            if quoted and i + 1 < n and line[i + 1] == '"':
                word.append('"')
                i += 2
                continue
            quoted, started, i = not quoted, True, i + 1
            continue
        if c in " \t" and not quoted:
            if started:
                out.append("".join(word))
                word, started = [], False
            i += 1
            continue
        word.append(c)
        started, i = True, i + 1
    if started:
        out.append("".join(word))
    return out


def shim_program(runtime: str) -> Path:
    """axor's shim for ``runtime``, as Vibe Kanban starts it by its full path."""
    binary = guard.AGENT_BINARIES[runtime]
    folder = guard.shim_dir()
    for name in (binary, f"{binary}.exe", f"{binary}.cmd"):
        if (folder / name).is_file():
            return folder / name
    return folder / (f"{binary}.exe" if os.name == "nt" else binary)


def _is_shim(base: str, runtime: str) -> bool:
    words = split(base)
    if not words:
        return False
    shim = os.path.realpath(guard.shim_dir())
    program = os.path.expanduser(words[0])
    return os.path.isabs(program) and os.path.dirname(os.path.realpath(program)) == shim and \
        os.path.splitext(os.path.basename(program))[0] == guard.AGENT_BINARIES[runtime]


def mcp_file() -> Path:
    return state.folder().parent / "vibekanban" / "mcp.json"


def _toml(value: Any) -> str:  # noqa: ANN401 - a string or a list of them
    return json.dumps(value)           # a JSON string or list of strings is TOML as well


def our_params(runtime: str) -> list[str]:
    """What connect adds to a profile's ``additional_params``, each one
    word as Vibe Kanban splits them."""
    program, *first = guard.command()
    args = [*first, "work", "mcp", "--from", LAUNCHER]
    if runtime == "claude-code":
        return [quote(f"--mcp-config={mcp_file()}")]
    return ["-c", quote(f"mcp_servers.{MCP_NAME}.command={_toml(program)}"),
            "-c", quote(f"mcp_servers.{MCP_NAME}.args={_toml(args)}")]


def strip_ours(params: Iterable[Any]) -> list[str]:
    """The person's own ``additional_params``, axor's taken out."""
    out: list[str] = []
    words = [str(p) for p in params]
    i = 0
    while i < len(words):
        word = words[i]
        said = " ".join(split(word))
        if "--mcp-config=" in said and said.endswith(os.path.join("vibekanban", "mcp.json")):
            i += 1
            continue
        if word == "-c" and i + 1 < len(words) and f"mcp_servers.{MCP_NAME}." in words[i + 1]:
            i += 2
            continue
        out.append(word)
        i += 1
    return out


# ── its processes ─────────────────────────────────────────────────────────────
def vk_environs(proc: Path = Path("/proc")) -> list[dict[str, str]]:
    """The environments of this user's Vibe Kanban servers, where this
    system shows them (Linux /proc): what they set, every agent gets."""
    out: list[dict[str, str]] = []
    if not proc.is_dir():
        return out
    uid = os.getuid() if hasattr(os, "getuid") else None
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if uid is not None and entry.stat().st_uid != uid:
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            first = argv[0].decode("utf-8", "replace") if argv else ""
            if not (os.path.basename(first).startswith("vibe-kanban") or "/.vibe-kanban/bin/" in first):
                continue
            raw = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        env = {}
        for item in raw:
            name, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and name in HOME_VARS.values():
                env[name] = value
        out.append(env)
    return out


def _variants(profile: Mapping[str, Any]) -> list[str]:
    return [k for k, v in profile.items() if k != NOT_VARIANT and isinstance(v, dict)]


def _settings(profile: Mapping[str, Any], variant: str, executor: str) -> dict[str, Any]:
    one = profile.get(variant)
    inner = one.get(executor) if isinstance(one, dict) else None
    return inner if isinstance(inner, dict) else {}


def merged(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Its built-in profiles with the file's: a variant in the file stands in
    place of the built-in one, as Vibe Kanban merges them."""
    out: dict[str, Any] = json.loads(json.dumps(DEFAULTS))
    for executor, profile in overrides.items():
        if not isinstance(profile, dict):
            continue
        here = out.setdefault(executor, {})
        for key, value in profile.items():
            here[key] = value
    return out


class VibeKanban(Adapter):
    name = "vibekanban"
    words = "Vibe Kanban"

    def __init__(self, env: Mapping[str, str] | None = None,
                 environs: Callable[[], Iterable[Mapping[str, str]]] | None = None) -> None:
        super().__init__(env)
        self.environs = environs or (lambda: vk_environs())

    # ── its server ───────────────────────────────────────────────────────────
    def server_url(self) -> str:
        """Its API, as its own MCP server finds it: ``$VIBE_BACKEND_URL``, else
        the port file; "" when it is not running here."""
        said = (self.env.get("VIBE_BACKEND_URL") or "").strip().rstrip("/")
        if said:
            return said
        try:
            text = port_file(self.env).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        try:
            got = json.loads(text)
            port = int(got["main_port"]) if isinstance(got, dict) else int(got)
        except (ValueError, KeyError, TypeError):
            return ""
        return f"http://127.0.0.1:{port}" if 0 < port < 65536 else ""

    def api(self, method: str, path: str, body: Any = None, *,  # noqa: ANN401 - its JSON
            timeout: float = TIMEOUT_S, url: str | None = None) -> Any:  # noqa: ANN401
        base = url if url is not None else self.server_url()
        if not base:
            raise VkError("Vibe Kanban is not running here: start it (npx vibe-kanban) and try again")
        data = None if body is None else (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
        req = urlrequest.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
        opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urlerror.HTTPError as exc:
            raw = exc.read()
            got = _json(raw.decode("utf-8", "replace"))
            raise VkError(f"Vibe Kanban answered {exc.code} to {method} {path}: "
                          f"{got.get('message') or raw[:200].decode('utf-8', 'replace')}") from exc
        except (urlerror.URLError, OSError, TimeoutError) as exc:
            raise VkError(f"Vibe Kanban's server at {base} did not answer ({exc}): is it running?") from exc
        got = _json(raw.decode("utf-8", "replace"))
        if got.get("success") is not True:
            raise VkError(f"Vibe Kanban refused {method} {path}: {got.get('message') or 'no reason given'}")
        return got.get("data")

    def running(self) -> bool:
        if not self.server_url():
            return False
        try:
            self.api("GET", "/api/health", timeout=5)
        except VkError:
            return False
        return True

    # ── its profiles ─────────────────────────────────────────────────────────
    def profiles_file(self) -> Path:
        return profiles_path(self.env)

    def read_file(self) -> dict[str, Any]:
        path = self.profiles_file()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"executors": {}}
        except OSError as exc:
            raise StepFailed(f"Vibe Kanban's profiles ({path}) were not read: {exc}") from exc
        try:
            data = json.loads(text) if text.strip() else {"executors": {}}
        except ValueError as exc:
            raise StepFailed(f"Vibe Kanban's profiles ({path}) are not valid JSON: it runs on its own defaults "
                             "until you fix the file; fix it first") from exc
        if not isinstance(data, dict) or not isinstance(data.setdefault("executors", {}), dict):
            raise StepFailed(f"Vibe Kanban's profiles ({path}) are not what it reads (an object with executors): "
                             "fix the file first")
        return data

    def write_file(self, data: Mapping[str, Any]) -> None:
        path = self.profiles_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
        fd, tmp = tempfile.mkstemp(prefix=".profiles-axor-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise StepFailed(f"Vibe Kanban's profiles ({path}) were not written: {exc}") from exc

    def profiles(self) -> tuple[dict[str, Any], str]:
        """Its profiles as it runs them, and where they were read: from the
        server when it runs, else its file with its built-in ones."""
        if self.running():
            try:
                got = self.api("GET", "/api/profiles")
                full = json.loads(got["content"]) if isinstance(got, dict) else {}
                if isinstance(full, dict) and isinstance(full.get("executors"), dict):
                    return full["executors"], "Vibe Kanban's server"
            except (VkError, ValueError, KeyError, TypeError):
                pass
        return merged(self.read_file()["executors"]), str(self.profiles_file())

    def change_profiles(self, edit: Callable[[dict[str, Any], bool], Any]) -> Any:  # noqa: ANN401
        """``edit(executors, whole)``: the running server's profiles, whole,
        put back through its API (it keeps them and reloads); else the file's
        overrides, written back. ``whole`` says which."""
        if self.running():
            try:
                got = self.api("GET", "/api/profiles")
                full = json.loads(got["content"])
            except (VkError, ValueError, KeyError, TypeError) as exc:
                raise StepFailed(f"Vibe Kanban's profiles were not read from its server: {exc}") from exc
            if not isinstance(full, dict) or not isinstance(full.get("executors"), dict):
                raise StepFailed("Vibe Kanban's server gave its profiles in a shape axor does not know")
            out = edit(full["executors"], True)
            try:
                self.api("PUT", "/api/profiles", json.dumps(full))
            except VkError as exc:
                raise StepFailed(f"Vibe Kanban did not take the profiles: {exc}") from exc
            return out
        data = self.read_file()
        out = edit(data["executors"], False)
        self.write_file(data)
        return out

    def agent_variants(self, executors: dict[str, Any], whole: bool, runtime: str) -> list[tuple[str, dict]]:
        """(variant, its settings) of each profile of ``runtime``'s agent; in
        the file, the built-in DEFAULT is written out first when it is not
        there (a variant in the file stands in place of it)."""
        executor = EXECUTORS[runtime]
        profile = executors.get(executor)
        if not isinstance(profile, dict):
            profile = executors[executor] = {}
        if not whole and "DEFAULT" not in profile:
            profile["DEFAULT"] = json.loads(json.dumps(DEFAULTS[executor]["DEFAULT"]))
        out = []
        for variant in _variants(profile):
            one = profile[variant]
            if not isinstance(one.get(executor), dict):
                one[executor] = {}
            out.append((variant, one[executor]))
        return out

    # ── connect: the work tools ──────────────────────────────────────────────
    def write_mcp(self) -> Path:
        program, *first = guard.command()
        path = mcp_file()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(json.dumps({"mcpServers": {MCP_NAME: {
            "type": "stdio", "command": program, "args": [*first, "work", "mcp", "--from", LAUNCHER]}}},
            indent=1) + "\n", encoding="utf-8")
        return path

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        where = "its server" if self.running() else str(self.profiles_file())
        if run.ask(f"Give the agents Vibe Kanban starts axor's work tools (the MCP server {MCP_NAME}: "
                   f"`axor-wrap work mcp`, in its Claude Code and Codex profiles, through {where})?"):
            self.write_mcp()
            done: list[str] = []

            def put(executors: dict[str, Any], whole: bool) -> None:
                for runtime in guard.RUNTIMES:
                    for variant, settings in self.agent_variants(executors, whole, runtime):
                        params = settings.get("additional_params")
                        if params is not None and not isinstance(params, list):
                            raise StepFailed(f"{EXECUTORS[runtime]}:{variant}'s additional_params is not a list: "
                                             "fix it in Vibe Kanban (Settings → Agents) first")
                        settings["additional_params"] = [*strip_ours(params or []), *our_params(runtime)]
                        done.append(f"{EXECUTORS[runtime]}:{variant}")

            self.change_profiles(put)
            state.change(self.name, lambda e: e.update(entry=True))
            run.done(f"Vibe Kanban: its agents get axor's work tools ({MCP_NAME}: axor_submit, axor_wait, …) "
                     f"in the profiles {', '.join(done)}, from their next run")
        else:
            run.not_done("Vibe Kanban: no work tools — its agents cannot hand work to axor")

    # ── connect: the guard where it starts its agents ────────────────────────
    def connect_guard(self, run: Steps, runtimes: list[str] | None = None) -> None:
        super().connect_guard(run, runtimes)
        runtimes = guard.runtimes_here() if runtimes is None else runtimes
        for runtime in guard.RUNTIMES:
            if runtime not in guard.runtimes_here():
                run.not_done(f"Vibe Kanban: {guard.WORDS[runtime]} is not installed here, so it runs its own copy "
                             f"({STARTS[runtime]}), which axor does not guard — install "
                             f"{guard.AGENT_BINARIES[runtime]} and connect again")
        guarded = [r for r in runtimes if not guard.missing(r)]
        if guarded and run.ask(
                f"Have Vibe Kanban start {' and '.join(guard.WORDS[r] for r in guarded)} through axor's shim "
                f"(the base command of each of its {' and '.join(EXECUTORS[r] for r in guarded)} profiles)?"):
            pointed: dict[str, Any] = dict(state.tool(self.name).get("pointed") or {})
            changed: list[str] = []

            def point(executors: dict[str, Any], whole: bool) -> None:
                for runtime in guarded:
                    shim = quote(str(shim_program(runtime)))
                    for variant, settings in self.agent_variants(executors, whole, runtime):
                        key = f"{EXECUTORS[runtime]}:{variant}"
                        was = settings.get("base_command_override")
                        if not (isinstance(was, str) and _is_shim(was, runtime)):
                            pointed.setdefault(key, {"was": was if isinstance(was, str) else None})
                        settings["base_command_override"] = shim
                        changed.append(key)

            self.change_profiles(point)
            state.change(self.name, lambda e: e.update(pointed=pointed))
            run.done(f"Vibe Kanban: the profiles {', '.join(changed)} start the agent through axor's shim "
                     "(your own claude and codex, not a copy from npm), from their next run")
        elif guarded:
            run.not_done("Vibe Kanban: it still starts its agents from npm, past axor's shim (level none)")
        added: list[dict[str, str]] = list(state.tool(self.name).get("homes") or [])
        for runtime in runtimes:
            for where, home in self.homes(runtime):
                if hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    run.done(f"{guard.WORDS[runtime]}: axor's hooks are already in {home} ({where})")
                    continue
                if not run.ask(f"Put axor's hooks in {home}, the {guard.WORDS[runtime]} home of {where}?"):
                    run.not_done(f"{guard.WORDS[runtime]}: no hooks in {home} — agents Vibe Kanban starts with it "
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
        for runtime in runtimes:
            for why in self.overrides(runtime, homes=False):
                run.not_done(f"Vibe Kanban: {why}")

    # ── disconnect ───────────────────────────────────────────────────────────
    def disconnect_steps(self, run: Steps) -> None:
        entry = state.tool(self.name)
        try:
            executors, _where = self.profiles()
        except StepFailed:
            if entry.get("entry") or entry.get("pointed"):
                raise
            executors = {}
        ours_params = [f"{e}:{v}" for e, r in RUNTIME_OF.items() for v in _variants(executors.get(e) or {})
                       if any(p in [str(x) for x in _settings(executors[e], v, e).get("additional_params") or []]
                              for p in our_params(r))]
        pointed = dict(entry.get("pointed") or {})
        ours_base = [f"{e}:{v}" for e, r in RUNTIME_OF.items() for v in _variants(executors.get(e) or {})
                     if _is_shim(str(_settings(executors[e], v, e).get("base_command_override") or ""), r)]
        did = False
        if ours_params:
            did = True
            if run.ask(f"Take axor's work tools out of Vibe Kanban's profiles {', '.join(ours_params)}?"):
                def unparam(execs: dict[str, Any], whole: bool) -> None:
                    for executor in RUNTIME_OF:
                        profile = execs.get(executor)
                        for variant in _variants(profile or {}):
                            settings = _settings(profile, variant, executor)
                            if "additional_params" in settings:
                                left = strip_ours(settings.get("additional_params") or [])
                                if left:
                                    settings["additional_params"] = left
                                else:
                                    settings.pop("additional_params")
                    _prune(execs, whole)

                self.change_profiles(unparam)
                run.done(f"Vibe Kanban: its profiles {', '.join(ours_params)} no longer give axor's work tools")
            else:
                run.not_done("Vibe Kanban: its profiles keep axor's work tools, as you asked")
        with contextlib.suppress(OSError):
            mcp_file().unlink()
        state.change(self.name, lambda e: e.pop("entry", None))
        if ours_base:
            did = True
            if run.ask(f"Have Vibe Kanban start its agents as before (the profiles {', '.join(ours_base)})?"):
                def unpoint(execs: dict[str, Any], whole: bool) -> None:
                    for executor, runtime in RUNTIME_OF.items():
                        profile = execs.get(executor)
                        for variant in _variants(profile or {}):
                            settings = _settings(profile, variant, executor)
                            if not _is_shim(str(settings.get("base_command_override") or ""), runtime):
                                continue
                            was = (pointed.get(f"{executor}:{variant}") or {}).get("was")
                            if isinstance(was, str) and was:
                                settings["base_command_override"] = was
                            else:
                                settings.pop("base_command_override", None)
                    _prune(execs, whole)

                self.change_profiles(unpoint)
                run.done(f"Vibe Kanban: the profiles {', '.join(ours_base)} start their agents as before")
            else:
                run.not_done("Vibe Kanban: its profiles keep starting agents through axor's shim, as you asked")
        state.change(self.name, lambda e: e.pop("pointed", None))
        if not did:
            run.done("Vibe Kanban: nothing of axor's in its profiles")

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

    def connected(self) -> list[str]:
        parts = super().connected()
        if "guard" in parts and not state.tool(self.name).get("pointed"):
            parts.remove("guard")       # the hooks alone, while it still starts its agents from npm
        return parts

    # ── what takes an agent past the guard ──────────────────────────────────
    def homes(self, runtime: str) -> list[tuple[str, Path]]:
        """(where it is set, the home) of each Claude or Codex home Vibe Kanban
        starts ``runtime`` with that is not the person's own."""
        try:
            executors, _ = self.profiles()
        except StepFailed:
            executors = {}
        name = HOME_VARS[runtime]
        own = (Path.home() / (".claude" if runtime == "claude-code" else ".codex")).resolve()
        out: list[tuple[str, Path]] = [(f"{name} in Vibe Kanban's environment", Path(os.path.expanduser(e[name])))
                                       for e in self.environs() if e.get(name)]
        executor = EXECUTORS[runtime]
        profile = executors.get(executor) or {}
        for variant in _variants(profile):
            env = _settings(profile, variant, executor).get("env")
            if isinstance(env, dict) and isinstance(env.get(name), str) and env[name].strip():
                out.append((f"{name} in its profile {executor}:{variant}", Path(os.path.expanduser(env[name].strip()))))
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
        """Why Vibe Kanban starts ``runtime`` where axor's guard is not, each by
        the name of what sets it; [] when nothing does."""
        try:
            executors, where = self.profiles()
        except StepFailed as exc:
            return [str(exc)]
        executor = EXECUTORS[runtime]
        words = guard.WORDS[runtime]
        out: list[str] = []
        profile = executors.get(executor) or {}
        for variant in _variants(profile):
            settings = _settings(profile, variant, executor)
            key = f"{executor}:{variant}"
            base = settings.get("base_command_override")
            if not (isinstance(base, str) and base.strip()):
                start = ROUTER if runtime == "claude-code" and settings.get("claude_code_router") else STARTS[runtime]
                out.append(f"its profile {key} starts {words} as `{start}` (a copy from npm, past axor's shim; "
                           f"in {where}) — `axor-wrap tools connect vibekanban` points it at the shim")
            elif not _is_shim(base, runtime):
                out.append(f"its profile {key} starts {words} as `{base}`, past axor's shim (in {where}) — "
                           f"set its base command to {shim_program(runtime)}")
            params = settings.get("additional_params")
            line = " ".join(" ".join(split(str(p))) for p in params) if isinstance(params, list) else ""
            out += [f"the additional parameters of its profile {key} ({why})" for why in _args_off(runtime, line)]
        if homes:
            for at, home in self.homes(runtime):
                if not hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    out.append(f"{at} is {home}, where axor's hooks are not: Vibe Kanban starts {words} with that "
                               "home unguarded — `axor-wrap tools connect vibekanban` puts them there")
        return out

    def guard_missing(self, runtime: str) -> str:
        return "; ".join(x for x in (super().guard_missing(runtime), *self.overrides(runtime)) if x)

    # ── check ───────────────────────────────────────────────────────────────
    def preflight(self, runtime: str) -> str:
        why = self.guard_missing(runtime)
        if why:
            return why
        if not self.running():
            return "Vibe Kanban is not running here: the check runs its agents through it — start it " \
                   "(npx vibe-kanban) and check again"
        return ""

    def driver(self, found: detect.Found) -> VkDriver:
        return VkDriver(self)


class VkDriver:
    """Each agent of the check is a Vibe Kanban workspace (a worktree of its
    own) of the scratch repository, run at permission AUTO."""

    name = "vibekanban"

    def __init__(self, vk: VibeKanban) -> None:
        self.vk = vk

    def prepare(self, repo: Path) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        try:
            got = self.vk.api("POST", "/api/repos", {"path": str(repo), "display_name": "axor tool check"})
        except VkError as exc:
            raise CheckError(f"Vibe Kanban did not take the scratch repository: {exc}") from exc
        repo_id = str((got or {}).get("id") or "") if isinstance(got, dict) else ""
        if not repo_id:
            raise CheckError("Vibe Kanban took the scratch repository but did not say its id")
        return {"repo": repo, "repo_id": repo_id}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        config: dict[str, Any] = {"executor": EXECUTORS[runtime], "permission_policy": "AUTO"}
        if MODELS[runtime]:
            config["model_id"] = MODELS[runtime]
        try:
            got = self.vk.api("POST", "/api/workspaces/start", {
                "name": f"axor check {n}", "repos": [{"repo_id": ctx["repo_id"], "target_branch": "main"}],
                "executor_config": config, "prompt": task}, timeout=120)
        except VkError as exc:
            raise CheckError(f"Vibe Kanban did not start agent {n}: {exc}") from exc
        got = got if isinstance(got, dict) else {}
        workspace = str((got.get("workspace") or {}).get("id") or "")
        process = str((got.get("execution_process") or {}).get("id") or "")
        if not workspace or not process:
            raise CheckError(f"Vibe Kanban did not say the workspace and run of agent {n}")
        return {"workspace": workspace, "process": process}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float,
             sleep: Callable[[float], None] = time.sleep) -> str:
        until = time.monotonic() + timeout
        while True:
            try:
                got = self.vk.api("GET", f"/api/execution-processes/{handle['process']}")
            except VkError as exc:
                return f"the run of workspace {handle['workspace']} was not read: {exc}"
            status = str((got or {}).get("status") or "") if isinstance(got, dict) else ""
            if status == "completed":
                return ""
            if status in ("failed", "killed"):
                code = got.get("exit_code")
                return f"the run of workspace {handle['workspace']} ended {status}" + (
                    f" (exit {code})" if code is not None else "")
            if time.monotonic() >= until:
                return f"the run of workspace {handle['workspace']} did not finish in {int(timeout // 60)} minutes"
            sleep(POLL_S)

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said = []
        for h in handles:
            with contextlib.suppress(VkError):
                got = self.vk.api("GET", f"/api/execution-processes/{h['process']}")
                if isinstance(got, dict) and got.get("status") == "running":
                    self.vk.api("POST", f"/api/execution-processes/{h['process']}/stop")
            try:
                self.vk.api("DELETE", f"/api/workspaces/{h['workspace']}?delete_branches=true", timeout=60)
            except VkError as exc:
                said.append(f"the workspace {h['workspace']} stays in Vibe Kanban: {exc}")
        try:
            self.vk.api("DELETE", f"/api/repos/{ctx['repo_id']}")
        except VkError as exc:
            said.append(f"the scratch repository stays in Vibe Kanban's list: {exc}")
        return said


def _prune(executors: dict[str, Any], whole: bool) -> None:
    """In the file, a variant that is its built-in one again goes, as Vibe
    Kanban keeps only what differs from its own (``save_overrides``)."""
    if whole:
        return
    for executor in RUNTIME_OF:
        profile = executors.get(executor)
        if not isinstance(profile, dict):
            continue
        for variant in _variants(profile):
            if profile[variant] == DEFAULTS[executor].get(variant):
                profile.pop(variant)
        if not profile:
            executors.pop(executor)


def _json(text: str) -> dict[str, Any]:
    try:
        got = json.loads(text)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


ADAPTER = VibeKanban
