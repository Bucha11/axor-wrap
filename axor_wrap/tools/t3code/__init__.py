"""T3 Code (pingdotgg/t3code), tested with 0.1.17 at commit a9964d7d (outside-tools §6.4).

T3 Code has no plugin system. What it offers, and what ``connect`` uses, is
its settings file (``<t3 home>/userdata/settings.json``; ``~/.t3`` unless
``T3CODE_HOME``), which the running server reads again as soon as it changes:

- ``providerInstances.axor``: a local ACP command (driver ``acpRegistry``,
  ``source: local``) that is ``axor-wrap work acp --from t3code``. T3 Code
  lists it as the provider "axor" beside Claude and Codex; a thread on it is
  an item of the factory of its folder's repository, from ``t3code``.
- ``mcpServers.axor_work``: ``axor-wrap work mcp --from t3code``. T3 Code
  adds its MCP servers to every agent session it starts, so any of its agents
  can hand work over with ``axor_submit``.
- ``AXOR_LAUNCHER=t3code`` in the environment of its Claude and Codex
  providers. Its agents carry ``T3CODE_THREAD_ID`` already, but Codex's
  app-server serves many threads and has it only in its shells: without the
  mark, a Codex session T3 Code started would not say so.

Then axor's guard for the agent CLIs here, as for Orca and bb, and in each
Claude or Codex home a T3 Code provider is pointed at. T3 Code starts Claude
Code through the Agent SDK (``settingSources`` left to the SDK, which loads
user, project and local as the CLI does) and ``codex app-server``, both by
the bare name found on the PATH of the person's login shell, where the shim
is first. A provider's ``binaryPath`` that points elsewhere, a Claude or Codex
home without axor's hooks, a launch argument that switches hooks off, a
``PATH`` of its own, T3 Code's own Codex runtime (``setupMode: managed``), or
the same in T3 Code's environment (its processes, ``service.env``) is said
by name.

The check runs its agents as T3 Code threads (``t3 thread start --worktree``)
in a scratch project, at full access for that project only, and removes the
project with its threads and the project's setting after.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import install as hooks
from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps

TESTED = detect.TESTED["t3code"]
LAUNCHER = "t3code"
ACP_ID = "axor"                    # the provider instance's id in T3 Code
MCP_NAME = "axor_work"
LAUNCHER_VAR = "AXOR_LAUNCHER"
# T3 Code's drivers of the agent CLIs axor guards, and its default instance of each
DRIVERS = {"claude-code": "claudeAgent", "codex": "codex"}
RUNTIME_OF = {v: k for k, v in DRIVERS.items()}
# the smallest models T3 Code 0.1.17 names (DEFAULT_TEXT_GENERATION_MODEL_BY_PROVIDER)
MODELS = {"claude-code": "claude-haiku-5-5", "codex": "gpt-6-luna"}
# what T3 Code's server environment may set that changes where an agent's guard is
ENV_NAMES = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "T3CODE_CODEX_LAUNCH_ARGS")
_ADDED = re.compile(r"\b(?:Added|Unarchived) project (\S+)")
POLL_S = 5.0
ENDED = {"completed", "failed", "cancelled", "interrupted", "rolled_back", "idle"}


def _expand(value: str, home: str | None = None) -> str:
    home = home or str(Path.home())
    if value == "~":
        return home
    if value.startswith(("~/", "~\\")):
        return os.path.join(home, value[2:])
    return value


def t3_home(env: Mapping[str, str] | None = None) -> Path:
    """T3 Code's home: ``$T3CODE_HOME``, else ``~/.t3``."""
    env = os.environ if env is None else env
    said = (env.get("T3CODE_HOME") or "").strip()
    return Path(_expand(said)).resolve() if said else Path.home() / ".t3"


def settings_path(env: Mapping[str, str] | None = None) -> Path:
    return t3_home(env) / "userdata" / "settings.json"


def service_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``<t3 home>/service.env`` as T3 Code's service launcher reads it:
    KEY=VALUE lines, literal values, quotes taken off."""
    out: dict[str, str] = {}
    try:
        text = (t3_home(env) / "service.env").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in ENV_NAMES:
            out[name] = value
    return out


def t3_environs(proc: Path = Path("/proc")) -> list[dict[str, str]]:
    """The environments of this user's T3 Code processes (its desktop app,
    its server, its service), where this system shows them (Linux /proc)."""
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
            if not _is_t3(argv):
                continue
            raw = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        env = {}
        for item in raw:
            name, sep, value = item.decode("utf-8", "replace").partition("=")
            if sep and name in ENV_NAMES:
                env[name] = value
        out.append(env)
    return out


def _is_t3(argv: list[bytes]) -> bool:
    words = [a.decode("utf-8", "replace") for a in argv[:3] if a]
    names = [os.path.basename(w) for w in words]
    return any(n in ("t3", "t3.exe", "t3code", "t3-code", "T3 Code", "T3-Code") for n in names) or any(
        "/.t3/" in w or "@t3tools" in w or "t3code" in w.lower() for w in words)


def _ours(command: str, args: Iterable[Any], sub: str) -> bool:
    words = [str(command), *(str(a) for a in args)]
    line = " ".join(words)
    return ("axor_wrap.cli" in line or os.path.basename(str(command)).startswith("axor-wrap")) and \
        f"work {sub}" in line


def past_the_shim(value: str, binary: str) -> str:
    """The program ``value`` names when it is not axor's shim; "" when it is,
    or names the agent bare (T3 Code finds it on PATH, where the shim is first)."""
    first = value.strip()
    if not first:
        return ""
    if os.sep not in first and "/" not in first and not first.startswith("~"):
        return ""
    path = _expand(first)
    shim = os.path.realpath(guard.shim_dir())
    if os.path.dirname(os.path.realpath(path)) == shim or os.path.dirname(os.path.abspath(path)) == shim:
        return ""
    return path


def _instance_env(instance: Mapping[str, Any]) -> dict[str, str]:
    out = {}
    for variable in instance.get("environment") or []:
        if isinstance(variable, dict) and isinstance(variable.get("name"), str):
            value = variable.get("value")
            out[variable["name"]] = value if isinstance(value, str) else ""
    return out


def _enabled(instance: Mapping[str, Any]) -> bool:
    config = instance.get("config") if isinstance(instance.get("config"), dict) else {}
    return instance.get("enabled") is not False and config.get("enabled") is not False


class T3Code(Adapter):
    name = "t3code"
    words = "T3 Code"

    def __init__(self, env: Mapping[str, str] | None = None,
                 environs: Callable[[], Iterable[Mapping[str, str]]] | None = None) -> None:
        super().__init__(env)
        self.environs = environs or (lambda: t3_environs())

    # ── T3 Code's CLI and its settings ───────────────────────────────────────
    def command(self) -> tuple[str, ...]:
        found = detect.t3_command(self.env)
        if not found:
            raise StepFailed("T3 Code's CLI t3 is not on PATH (install it from T3 Code: `t3 install`)")
        return found

    def t3_run(self, *args: str, timeout: float = 60.0, stdin: str | None = None,
               cwd: str | None = None) -> tuple[int, str, str]:
        return detect.run([*self.command(), *args], env={**self.env, "NO_COLOR": "1"}, timeout=timeout,
                          stdin=stdin, cwd=cwd)

    def settings_file(self) -> Path:
        return settings_path(self.env)

    def read_settings(self) -> dict[str, Any]:
        """T3 Code's settings as its file has them; {} when there is none yet.
        A file that is not a JSON object stops the step: T3 Code runs on its
        defaults until it is fixed, and axor writes nothing over it."""
        path = self.settings_file()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise StepFailed(f"T3 Code's settings ({path}) were not read: {exc}") from exc
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise StepFailed(f"T3 Code's settings ({path}) are not valid JSON: T3 Code runs on its defaults "
                             "until you fix the file; fix it first") from exc
        if not isinstance(data, dict):
            raise StepFailed(f"T3 Code's settings ({path}) are not a JSON object: fix the file first")
        return data

    def write_settings(self, data: Mapping[str, Any]) -> None:
        """The whole file, replaced at once (T3 Code reads it again when it
        changes), with the mode it had (0600 when new)."""
        path = self.settings_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
        fd, tmp = tempfile.mkstemp(prefix=".settings-axor-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise StepFailed(f"T3 Code's settings ({path}) were not written: {exc}") from exc

    def change_settings(self, edit: Callable[[dict[str, Any]], Any]) -> Any:  # noqa: ANN401
        data = self.read_settings()
        got = edit(data)
        self.write_settings(data)
        return got

    # ── what connect adds ────────────────────────────────────────────────────
    def acp_instance(self) -> dict[str, Any]:
        program, *first = guard.command()
        return {"driver": "acpRegistry", "displayName": "axor", "enabled": True,
                "config": {"source": "local", "commandPath": program,
                           "commandArgs": [*first, "work", "acp", "--from", LAUNCHER]}}

    def mcp_server(self) -> dict[str, Any]:
        program, *first = guard.command()
        return {"enabled": True, "transport": {"type": "stdio", "command": program,
                                               "args": [*first, "work", "mcp", "--from", LAUNCHER], "env": []}}

    @staticmethod
    def acp_is_ours(instance: Any) -> bool:  # noqa: ANN401
        if not isinstance(instance, dict) or instance.get("driver") != "acpRegistry":
            return False
        config = instance.get("config") if isinstance(instance.get("config"), dict) else {}
        return _ours(str(config.get("commandPath") or ""), config.get("commandArgs") or [], "acp")

    @staticmethod
    def mcp_is_ours(server: Any) -> bool:  # noqa: ANN401
        if not isinstance(server, dict):
            return False
        transport = server.get("transport") if isinstance(server.get("transport"), dict) else server
        return _ours(str(transport.get("command") or ""), transport.get("args") or [], "mcp")

    def agent_instances(self, data: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
        """(id, runtime, instance) of each Claude and Codex provider T3 Code
        runs, its default ones too when the file names none (T3 Code makes
        them on its own, with the driver's id)."""
        instances = data.get("providerInstances") if isinstance(data.get("providerInstances"), dict) else {}
        out = []
        for iid, inst in instances.items():
            if isinstance(inst, dict) and inst.get("driver") in RUNTIME_OF:
                out.append((str(iid), RUNTIME_OF[inst["driver"]], inst))
        for runtime, driver in DRIVERS.items():
            if driver not in instances:
                out.append((driver, runtime, {"driver": driver}))
        return out

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        where = self.settings_file()
        if run.ask(f"Add axor to T3 Code's providers (a local ACP command, `axor-wrap work acp`, in {where})?"):
            def put_acp(data: dict[str, Any]) -> None:
                instances = data.setdefault("providerInstances", {})
                if not isinstance(instances, dict):
                    raise StepFailed(f"providerInstances in {where} is not a map: fix it in T3 Code first")
                there = instances.get(ACP_ID)
                if there is not None and not self.acp_is_ours(there):
                    raise StepFailed(f"T3 Code already has a provider named {ACP_ID} that is not axor's: rename "
                                     "it in T3 Code (Settings → Providers) first")
                kept = {k: v for k, v in (there or {}).items() if k in ("enabled", "accentColor")}
                instances[ACP_ID] = {**self.acp_instance(), **kept}

            self.change_settings(put_acp)
            state.change(self.name, lambda e: e.update(acp=True))
            run.done("T3 Code: axor is one of its providers (a local ACP command), beside Claude and Codex")
        else:
            run.not_done("T3 Code: axor is not one of its providers — a thread in T3 Code cannot run on axor")
        if run.ask(f"Give T3 Code's agents axor's work tools (the MCP server {MCP_NAME}: `axor-wrap work mcp`)?"):
            def put_mcp(data: dict[str, Any]) -> None:
                servers = data.setdefault("mcpServers", {})
                if not isinstance(servers, dict):
                    raise StepFailed(f"mcpServers in {where} is not a map: fix it in T3 Code first")
                there = servers.get(MCP_NAME)
                if there is not None and not self.mcp_is_ours(there):
                    raise StepFailed(f"T3 Code already has an MCP server named {MCP_NAME} that is not axor's: "
                                     "rename it in T3 Code (Settings → Tools) first")
                servers[MCP_NAME] = self.mcp_server()

            self.change_settings(put_mcp)
            state.change(self.name, lambda e: e.update(entry=True))
            run.done(f"T3 Code: its agents get axor's work tools ({MCP_NAME}: axor_submit, axor_wait, …) "
                     "in their next session")
        else:
            run.not_done("T3 Code: no work tools — its agents cannot hand work to axor")
        if run.ask(f"Mark the agents T3 Code starts as its own ({LAUNCHER_VAR}={LAUNCHER} in the environment of "
                   "its Claude and Codex providers)?"):
            marked: list[str] = []
            made: list[str] = list(state.tool(self.name).get("made") or [])

            def put_mark(data: dict[str, Any]) -> None:
                instances = data.setdefault("providerInstances", {})
                if not isinstance(instances, dict):
                    raise StepFailed(f"providerInstances in {where} is not a map: fix it in T3 Code first")
                for iid, _runtime, inst in self.agent_instances(data):
                    if iid not in instances:
                        instances[iid] = inst
                        made.append(iid)
                    variables = [v for v in instances[iid].get("environment") or []
                                 if not (isinstance(v, dict) and v.get("name") == LAUNCHER_VAR)]
                    instances[iid]["environment"] = [*variables, {"name": LAUNCHER_VAR, "value": LAUNCHER,
                                                                  "sensitive": False}]
                    marked.append(iid)

            self.change_settings(put_mark)
            state.change(self.name, lambda e: e.update(launcher=sorted(set(marked)), made=sorted(set(made))))
            run.done(f"T3 Code: its providers {', '.join(marked)} start agents that say they are T3 Code's "
                     "(from their next session)")
        else:
            run.not_done("T3 Code: its Codex sessions will not say T3 Code started them: the check through "
                         "Codex cannot pass")
        for runtime in guard.RUNTIMES:
            for why in self.overrides(runtime, homes=False):
                run.not_done(f"T3 Code: {why}")

    def connected(self) -> list[str]:
        entry = state.tool(self.name)
        parts = super().connected()
        if "entry" not in parts and entry.get("acp"):
            parts.insert(0, "entry")
        return parts

    def disconnect_steps(self, run: Steps) -> None:
        entry = state.tool(self.name)
        try:
            data = self.read_settings()
        except StepFailed:
            if entry.get("acp") or entry.get("entry") or entry.get("launcher"):
                raise
            data = {}
        instances = data.get("providerInstances") if isinstance(data.get("providerInstances"), dict) else {}
        servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
        did = False
        if self.acp_is_ours(instances.get(ACP_ID)):
            did = True
            if run.ask("Remove axor from T3 Code's providers?"):
                self.change_settings(lambda d: d.get("providerInstances", {}).pop(ACP_ID, None))
                run.done("T3 Code: axor is no longer one of its providers (its threads on axor stay, as history)")
            else:
                run.not_done("T3 Code: axor stays one of its providers, as you asked")
        state.change(self.name, lambda e: e.pop("acp", None))
        if self.mcp_is_ours(servers.get(MCP_NAME)):
            did = True
            if run.ask(f"Remove axor's work tools ({MCP_NAME}) from T3 Code's agents?"):
                self.change_settings(lambda d: d.get("mcpServers", {}).pop(MCP_NAME, None))
                run.done(f"T3 Code: its agents no longer get {MCP_NAME}")
            else:
                run.not_done(f"T3 Code: its agents keep {MCP_NAME}, as you asked")
        state.change(self.name, lambda e: e.pop("entry", None))
        marked = [iid for iid, inst in instances.items() if isinstance(inst, dict) and any(
            isinstance(v, dict) and v.get("name") == LAUNCHER_VAR and v.get("value") == LAUNCHER
            for v in inst.get("environment") or [])]
        if marked:
            did = True
            if run.ask(f"Take {LAUNCHER_VAR} out of T3 Code's providers {', '.join(marked)}?"):
                made = set(entry.get("made") or [])

                def unmark(d: dict[str, Any]) -> None:
                    insts = d.get("providerInstances", {})
                    for iid in marked:
                        inst = insts.get(iid)
                        if not isinstance(inst, dict):
                            continue
                        left = [v for v in inst.get("environment") or []
                                if not (isinstance(v, dict) and v.get("name") == LAUNCHER_VAR)]
                        if left:
                            inst["environment"] = left
                        else:
                            inst.pop("environment", None)
                        if iid in made and set(inst) == {"driver"}:
                            insts.pop(iid)              # the entry connect made, as it made it

                self.change_settings(unmark)
                run.done(f"T3 Code: {LAUNCHER_VAR} is out of its providers {', '.join(marked)}")
            else:
                run.not_done(f"T3 Code: its providers keep {LAUNCHER_VAR}, as you asked")
        state.change(self.name, lambda e: [e.pop(k, None) for k in ("launcher", "made")])
        if not did:
            run.done("T3 Code: nothing of axor's in its settings")

    # ── the guard where T3 Code starts its agents ────────────────────────────
    def homes(self, runtime: str) -> list[tuple[str, Path]]:
        """(where it is set, the home) of each Claude or Codex home T3 Code
        starts ``runtime`` with that is not the person's own."""
        try:
            data = self.read_settings()
        except StepFailed:
            data = {}
        name = "CLAUDE_CONFIG_DIR" if runtime == "claude-code" else "CODEX_HOME"
        own = (Path.home() / (".claude" if runtime == "claude-code" else ".codex")).resolve()
        out: list[tuple[str, Path]] = []
        for where, env in self._t3_envs():
            if env.get(name):
                out.append((f"{name} in {where}", Path(_expand(env[name]))))
        for iid, rt, inst in self.agent_instances(data):
            if rt != runtime or not _enabled(inst):
                continue
            config = inst.get("config") if isinstance(inst.get("config"), dict) else {}
            if isinstance(config.get("homePath"), str) and config["homePath"].strip():
                out.append((f"the {'CLAUDE_CONFIG_DIR' if rt == 'claude-code' else 'CODEX_HOME'} path of its "
                            f"provider {iid}", Path(_expand(config["homePath"].strip()))))
            elif _instance_env(inst).get(name):
                out.append((f"{name} in its provider {iid}'s environment",
                            Path(_expand(_instance_env(inst)[name]))))
            if rt == "codex" and isinstance(config.get("shadowHomePath"), str) and config["shadowHomePath"].strip():
                out.append((f"the shadow home of its provider {iid}", Path(_expand(config["shadowHomePath"].strip()))))
        seen: set[Path] = set()
        kept = []
        for where, home in out:
            real = home.resolve()
            if real == own or real in seen:
                continue
            seen.add(real)
            kept.append((where, home))
        return kept

    def _t3_envs(self) -> list[tuple[str, Mapping[str, str]]]:
        return [(f"{t3_home(self.env) / 'service.env'}", service_env(self.env)),
                *(("T3 Code's environment", e) for e in self.environs())]

    def overrides(self, runtime: str, *, homes: bool = True) -> list[str]:
        """Why T3 Code starts ``runtime`` where axor's guard is not, each by
        the name of what sets it; [] when nothing does."""
        try:
            data = self.read_settings()
        except StepFailed as exc:
            return [str(exc)]
        binary = guard.AGENT_BINARIES[runtime]
        words = guard.WORDS[runtime]
        out: list[str] = []
        for iid, rt, inst in self.agent_instances(data):
            if rt != runtime or not _enabled(inst):
                continue
            config = inst.get("config") if isinstance(inst.get("config"), dict) else {}
            said = config.get("binaryPath") if isinstance(config.get("binaryPath"), str) else inst.get("binaryPath")
            if isinstance(said, str) and (past := past_the_shim(said, binary)):
                out.append(f"providerInstances.{iid}.config.binaryPath is {past} in T3 Code's settings, past "
                           f"axor's shim: T3 Code starts {words} there unguarded — clear it (T3 Code then finds "
                           f"{binary} on PATH, where the shim is first), or point it at "
                           f"{guard.shim_dir() / binary}")
            path = _instance_env(inst).get("PATH")
            if path:
                first = shutil.which(binary, path=path)
                if first and os.path.dirname(os.path.realpath(first)) != os.path.realpath(guard.shim_dir()):
                    out.append(f"PATH in the environment of T3 Code's provider {iid} finds {binary} at {first}, "
                               f"before axor's shim: put {guard.shim_dir()} first there, or remove that PATH")
            args = str(config.get("launchArgs") or "")
            out += [f"the launch arguments of T3 Code's provider {iid} ({why})" for why in _args_off(runtime, args)]
            if runtime == "codex" and config.get("setupMode") == "managed":
                out.append(f"T3 Code's provider {iid} is its own Codex on a ChatGPT connection: T3 Code runs its own "
                           "copy of codex there, past axor's shim, in a home of its own — switch it to your Codex "
                           "CLI (its settings: Use existing CLI)")
        if runtime == "codex":
            for where, env in self._t3_envs():
                said = env.get("T3CODE_CODEX_LAUNCH_ARGS", "")
                out += [f"T3CODE_CODEX_LAUNCH_ARGS in {where} ({why})" for why in _args_off(runtime, said)]
        if homes:
            for where, home in self.homes(runtime):
                if not hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    out.append(f"{where} is {home}, where axor's hooks are not: T3 Code starts {words} with that "
                               f"home unguarded — `axor-wrap tools connect t3code` puts them there")
        return out

    def guard_missing(self, runtime: str) -> str:
        return "; ".join(x for x in (super().guard_missing(runtime), *self.overrides(runtime)) if x)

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
                    run.not_done(f"{guard.WORDS[runtime]}: no hooks in {home} — agents T3 Code starts with it "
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

    # ── check ───────────────────────────────────────────────────────────────
    def preflight(self, runtime: str) -> str:
        why = self.guard_missing(runtime)
        if why:
            return why
        if runtime == "codex" and LAUNCHER not in self._marked_for("codex"):
            return (f"T3 Code's Codex provider does not set {LAUNCHER_VAR}={LAUNCHER}: its Codex sessions cannot "
                    "say T3 Code started them — connect T3 Code again and let it mark its providers")
        return ""

    def _marked_for(self, runtime: str) -> set[str]:
        try:
            data = self.read_settings()
        except StepFailed:
            return set()
        instances = data.get("providerInstances") if isinstance(data.get("providerInstances"), dict) else {}
        inst = instances.get(DRIVERS[runtime])
        return {LAUNCHER} if isinstance(inst, dict) and _instance_env(inst).get(LAUNCHER_VAR) == LAUNCHER else set()

    def driver(self, found: detect.Found) -> T3Driver:
        return T3Driver(self)


def _args_off(runtime: str, args: str) -> list[str]:
    """What in an agent's launch arguments switches axor's hooks off."""
    try:
        words = shlex.split(args)
    except ValueError:
        words = args.split()
    out = []
    if runtime == "claude-code":
        if "--bare" in words:
            out.append("--bare: Claude Code runs no hooks then")
        for i, word in enumerate(words):
            value = word.split("=", 1)[1] if word.startswith("--setting-sources=") else (
                words[i + 1] if word == "--setting-sources" and i + 1 < len(words) else None)
            if value is not None and "user" not in [v.strip() for v in value.split(",")]:
                out.append(f"--setting-sources {value}: your user settings, where axor's hooks are, are not read")
    else:
        line = " ".join(words).replace('"', "").replace("'", "")
        for key in ("features.hooks=false", "features.codex_hooks=false"):
            if key in line:
                out.append(f"{key}: Codex runs no hooks then")
    return out


class T3Driver:
    """Each agent of the check is a T3 Code thread in a new worktree of a
    scratch project."""

    name = "t3code"

    def __init__(self, t3: T3Code) -> None:
        self.t3 = t3

    def prepare(self, repo: Path) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        code, out, err = self.t3.t3_run("project", "add", str(repo), "--title", "axor tool check", timeout=120)
        found = _ADDED.search(out) or _ADDED.search(err)
        if code != 0 or not found:
            raise CheckError(f"T3 Code did not take the scratch project: {_said(out, err, code)}")
        project = found.group(1).rstrip(".")
        ctx: dict[str, Any] = {"repo": repo, "project": project, "override": False}

        def full_access(data: dict[str, Any]) -> None:
            overrides = data.setdefault("projectSettingsOverrides", {})
            if isinstance(overrides, dict):
                overrides[project] = {**(overrides.get(project) or {}), "defaultRuntimeMode": "full-access"}

        try:
            self.t3.change_settings(full_access)
            ctx["override"] = True
        except StepFailed as exc:
            raise CheckError(f"the scratch project was not set to full access: {exc}") from exc
        return ctx

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        branch = f"axor-check-{n}-{os.urandom(3).hex()}"
        code, out, err = self.t3.t3_run(
            "thread", "start", ctx["project"], "-", "--title", f"axor check {n}", "--provider", DRIVERS[runtime],
            "--model", MODELS[runtime], "--worktree", "main", "--branch", branch, "--json",
            stdin=task, cwd=str(ctx["repo"]), timeout=180)
        got = _json(out)
        thread = str(got.get("threadId") or "")
        if code != 0 or not thread:
            raise CheckError(f"T3 Code did not start agent {n}: {_said(out, err, code)}")
        return {"thread": thread, "run": str(got.get("runId") or "")}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float,
             sleep: Callable[[float], None] = time.sleep) -> str:
        until = time.monotonic() + timeout
        while True:
            code, out, err = self.t3.t3_run("thread", "show", handle["thread"], "--messages", "0", "--json",
                                            timeout=60)
            got = _json(out)
            thread = got.get("thread") if isinstance(got.get("thread"), dict) else {}
            if code != 0 or not thread:
                return f"thread {handle['thread']} was not read: {_said(out, err, code)}"
            status = str(thread.get("status") or "")
            if int(thread.get("pendingRequestCount") or 0) > 0:
                return (f"thread {handle['thread']} waits for an answer in T3 Code: the check runs at full access "
                        "and asks nothing, so something else asked (your managed policy may cap the mode)")
            if status in ENDED and not thread.get("activeRunId"):
                if status in ("completed", "idle"):
                    return ""
                return f"thread {handle['thread']} ended {status}" + (f": {got['error']}" if got.get("error") else "")
            if time.monotonic() >= until:
                return f"thread {handle['thread']} did not finish in {int(timeout // 60)} minutes"
            sleep(POLL_S)

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said = []
        code, out, err = self.t3.t3_run("project", "remove", ctx["project"], "--force", timeout=120)
        if code != 0:
            said.append(f"the scratch project stays in T3 Code: {_said(out, err, code)}")
        if ctx.get("override"):
            def drop(data: dict[str, Any]) -> None:
                overrides = data.get("projectSettingsOverrides")
                if isinstance(overrides, dict):
                    overrides.pop(ctx["project"], None)
                    if not overrides:
                        data.pop("projectSettingsOverrides")

            try:
                self.t3.change_settings(drop)
            except StepFailed as exc:
                said.append(f"the scratch project's full access stays in T3 Code's settings: {exc}")
        return said


def _json(out: str) -> dict[str, Any]:
    try:
        got = json.loads(out)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _said(out: str, err: str, code: int) -> str:
    return " ".join((err.strip() or out.strip() or f"t3 exited {code}").split())[:300]


ADAPTER = T3Code
