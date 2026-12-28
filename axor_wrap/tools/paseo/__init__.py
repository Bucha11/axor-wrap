"""Paseo (getpaseo/paseo), tested with 0.23.0 at commit cd5885b9 (outside-tools §6.5).

Paseo is a daemon (``~/.paseo``, port 6767) that starts the person's own
agent CLIs: Claude Code through the Agent SDK with ``settingSources: user,
project, local``, ``codex app-server`` one process an agent, and ACP agents,
each found on the daemon's PATH (the login shell's in its desktop app). It
hands work to axor; it is no engine under axor, as Orca, bb and T3 Code are
not: it starts the same CLIs axor starts. What ``connect`` uses:

- ``agents.providers.axor`` in ``$PASEO_HOME/config.json``: an ACP provider
  (``extends: acp``) whose command is ``axor-wrap work acp --from paseo``.
  Paseo lists it beside Claude and Codex; an agent on it is an item of the
  factory of its folder's repository, from ``paseo``. Paseo reads the file
  again on ``paseo reload``.
- The plugin ``axor`` in ``plugin/`` (``paseo plugin install``; Paseo's
  plugins switched on first, ``pluginsEnabled``). Its ``agent.open.before``
  hook gives every agent Paseo opens axor's work tools (the MCP server
  ``axor_work``: ``axor-wrap work mcp --from paseo``) and
  ``AXOR_LAUNCHER=paseo``. Paseo itself puts ``PASEO_AGENT_ID`` into every
  agent's environment, Codex's app-server included, so a session says Paseo
  started it with the plugin or without.

Then axor's guard for the agent CLIs here, as for Orca, bb and T3 Code, and
in each Claude or Codex home a Paseo provider is pointed at (its
``configDir`` or ``codexHome``, managed ones under ``$PASEO_HOME/providers``;
``CLAUDE_CONFIG_DIR`` or ``CODEX_HOME`` in its ``env`` or in the daemon's).
What takes an agent past the guard is said by name: a provider's ``command``
that is not the agent found on PATH, Claude's ``extraArgs`` ``bare`` or
``setting-sources`` without ``user``, hooks switched off in a command's
arguments, a ``PATH`` of the provider's own or the daemon's that finds the
agent before the shim, a home without axor's hooks.

The check runs its agents with ``paseo run`` in new worktrees of a scratch
project (``paseo project create``), at the runtime's full-access mode, and
removes the agents, the project and its worktrees after.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from axor_wrap.agents import install as hooks
from axor_wrap.tools import detect, guard, state
from axor_wrap.tools.adapter import Adapter, StepFailed, Steps
from axor_wrap.tools.t3code import _args_off, past_the_shim

TESTED = detect.TESTED["paseo"]
LAUNCHER = "paseo"
ACP_ID = "axor"                    # the provider's id in Paseo's config.json
PLUGIN_ID = "axor"
MCP_NAME = "axor_work"
# Paseo's built-in providers of the agent CLIs axor guards
PROVIDERS = {"claude-code": "claude", "codex": "codex"}
RUNTIME_OF = {v: k for k, v in PROVIDERS.items()}
# the instance setting that holds each one's home (Paseo's instance hooks)
HOME_FIELD = {"claude-code": "configDir", "codex": "codexHome"}
HOME_VAR = {"claude-code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
# the smallest models Paseo 0.23.0 names (structured-generation-providers), and full access
MODELS = {"claude-code": "claude-haiku-5-5", "codex": "gpt-5.4-mini"}
MODES = {"claude-code": "bypassPermissions", "codex": "full-access"}
# what Paseo's daemon environment may set that changes where an agent's guard is
ENV_NAMES = ("PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME")
# an agent's own marks: a `paseo` call made with them would start a subagent of it
IDENTITY = ("PASEO_AGENT_ID", "PASEO_AGENT_CWD", "PASEO_WORKSPACE_ID")
_WORKSPACE = re.compile(r"\bCreated workspace (\S+)")


def _expand(value: str, home: str | None = None) -> str:
    home = home or str(Path.home())
    if value == "~":
        return home
    if value.startswith(("~/", "~\\")):
        return os.path.join(home, value[2:])
    return value


def paseo_home(env: Mapping[str, str] | None = None) -> Path:
    """Paseo's home: ``$PASEO_HOME``, else ``~/.paseo``."""
    env = os.environ if env is None else env
    said = (env.get("PASEO_HOME") or "").strip()
    return Path(_expand(said)).resolve() if said else Path.home() / ".paseo"


def config_path(env: Mapping[str, str] | None = None) -> Path:
    return paseo_home(env) / "config.json"


def paseo_environs(proc: Path = Path("/proc")) -> list[dict[str, str]]:
    """The environments of this user's Paseo processes (its desktop app, its
    daemon), where this system shows them (Linux /proc)."""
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
            if not _is_paseo(argv):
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


def _is_paseo(argv: list[bytes]) -> bool:
    words = [a.decode("utf-8", "replace") for a in argv[:3] if a]
    names = [os.path.basename(w) for w in words]
    return any(n in ("paseo", "paseo.exe", "Paseo", "Paseo.exe", "paseo-desktop") for n in names) or any(
        "@getpaseo/" in w or "/Paseo.app/" in w for w in words)


def _ours(command: Iterable[Any], sub: str) -> bool:
    words = [str(w) for w in command]
    line = " ".join(words)
    first = os.path.basename(words[0]) if words else ""
    return ("axor_wrap.cli" in line or first.startswith("axor-wrap")) and f"work {sub}" in line


def _enabled(entry: Mapping[str, Any]) -> bool:
    return entry.get("enabled") is not False


def _json(out: str) -> Any:  # noqa: ANN401 - a CLI's JSON
    try:
        return json.loads(out)
    except ValueError:
        return {}


def _said(out: str, err: str, code: int) -> str:
    got = _json(out)
    message = got.get("message") if isinstance(got, dict) else None
    return " ".join(str(message or err.strip() or out.strip() or f"paseo exited {code}").split())[:300]


class Paseo(Adapter):
    name = "paseo"
    words = "Paseo"

    def __init__(self, env: Mapping[str, str] | None = None,
                 environs: Callable[[], Iterable[Mapping[str, str]]] | None = None) -> None:
        super().__init__(env)
        self.environs = environs or (lambda: paseo_environs())

    # ── Paseo's CLI and its config ───────────────────────────────────────────
    def command(self) -> tuple[str, ...]:
        found = detect.paseo_command(self.env)
        if not found:
            raise StepFailed("Paseo's CLI paseo is not on PATH (install it: npm install -g @getpaseo/cli, "
                             "or from the desktop app: Settings → CLI)")
        return found

    def paseo_run(self, *args: str, timeout: float = 60.0, cwd: str | None = None) -> tuple[int, str, str]:
        env = {k: v for k, v in self.env.items() if k not in IDENTITY}
        return detect.run([*self.command(), *args], env={**env, "NO_COLOR": "1"}, timeout=timeout, cwd=cwd)

    def config_file(self) -> Path:
        return config_path(self.env)

    def read_config(self) -> dict[str, Any]:
        """Paseo's config.json as the file has it; {} when there is none yet.
        A file that is not a JSON object stops the step: Paseo does not start
        on it, and axor writes nothing over it."""
        path = self.config_file()
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise StepFailed(f"Paseo's config ({path}) was not read: {exc}") from exc
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise StepFailed(f"Paseo's config ({path}) is not valid JSON: fix it first") from exc
        if not isinstance(data, dict):
            raise StepFailed(f"Paseo's config ({path}) is not a JSON object: fix it first")
        return data

    def write_config(self, data: Mapping[str, Any]) -> None:
        """The whole file, replaced at once, with the mode it had (0600 when new)."""
        path = self.config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
        fd, tmp = tempfile.mkstemp(prefix=".config-axor-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise StepFailed(f"Paseo's config ({path}) was not written: {exc}") from exc

    def change_config(self, edit: Callable[[dict[str, Any]], Any]) -> Any:  # noqa: ANN401
        data = self.read_config()
        got = edit(data)
        self.write_config(data)
        return got

    def providers(self, data: Mapping[str, Any]) -> dict[str, Any]:
        agents = data.get("agents") if isinstance(data.get("agents"), dict) else {}
        found = agents.get("providers")
        return found if isinstance(found, dict) else {}

    def reload(self, run: Steps) -> None:
        """``paseo reload``: the running daemon reads config.json again."""
        code, out, err = self.paseo_run("reload", "--json", timeout=60)
        if code == 0:
            run.done("Paseo: it read its config again")
        else:
            run.not_done(f"Paseo did not read its config again ({_said(out, err, code)}): it reads it when "
                         "it starts next")

    # ── what connect adds ────────────────────────────────────────────────────
    def acp_provider(self) -> dict[str, Any]:
        return {"extends": "acp", "label": "axor",
                "description": "Hands the task to axor's factory of this repository; a checked branch comes back.",
                "command": [*guard.command(), "work", "acp", "--from", LAUNCHER]}

    @staticmethod
    def acp_is_ours(entry: Any) -> bool:  # noqa: ANN401
        return isinstance(entry, dict) and entry.get("extends") == "acp" and isinstance(
            entry.get("command"), list) and _ours(entry["command"], "acp")

    def adapt_plugin(self, folder: Path) -> None:
        """The plugin's server code names this interpreter, as connect found it:
        Paseo starts the MCP server from its daemon's PATH."""
        program, *first = guard.command()
        values = {"command": program, "args": [*first, "work", "mcp", "--from", LAUNCHER],
                  "launcher": LAUNCHER, "provider": ACP_ID, "mcpName": MCP_NAME}
        lines = [f"  {k}: {json.dumps(v)}," for k, v in values.items()]
        (folder / "server" / "axor.ts").write_text(
            "// How this computer runs axor-wrap: written by `axor-wrap tools connect paseo`.\n"
            "export const AXOR = {\n" + "\n".join(lines) + "\n} as const;\n", encoding="utf-8")
        (folder / "axor-command.json").unlink(missing_ok=True)   # the values are in server/axor.ts

    def plugins(self) -> list[dict[str, Any]] | None:
        """Paseo's plugins as it lists them; None when it cannot be asked."""
        try:
            code, out, _ = self.paseo_run("plugin", "ls", "--json", timeout=30)
        except StepFailed:
            return None
        got = _json(out)
        if code != 0 or not isinstance(got, list):
            return None
        return [p for p in got if isinstance(p, dict)]

    def installed(self) -> dict[str, Any] | None:
        return next((p for p in self.plugins() or [] if p.get("id") == PLUGIN_ID), None)

    def _plugin_is_ours(self, plugin: Mapping[str, Any]) -> bool:
        return os.path.realpath(str(plugin.get("path") or "")) == os.path.realpath(self.plugin_dir())

    def connect_steps(self, found: detect.Found, run: Steps) -> None:
        where = self.config_file()
        changed = False
        if run.ask(f"Add axor to Paseo's providers (an ACP agent, `axor-wrap work acp`, in {where})?"):
            def put_acp(data: dict[str, Any]) -> None:
                agents = data.setdefault("agents", {})
                providers = agents.setdefault("providers", {}) if isinstance(agents, dict) else None
                if not isinstance(providers, dict):
                    raise StepFailed(f"agents.providers in {where} is not a map: fix it first")
                there = providers.get(ACP_ID)
                if there is not None and not self.acp_is_ours(there):
                    raise StepFailed(f"Paseo already has a provider named {ACP_ID} that is not axor's: rename it "
                                     f"in {where} first")
                kept = {k: v for k, v in (there or {}).items() if k in ("enabled", "order")}
                providers[ACP_ID] = {**self.acp_provider(), **kept}

            self.change_config(put_acp)
            state.change(self.name, lambda e: e.update(acp=True))
            changed = True
            run.done("Paseo: axor is one of its providers (an ACP agent), beside Claude and Codex")
        else:
            run.not_done("Paseo: axor is not one of its providers — an agent in Paseo cannot run on axor")
        if run.ask("Install the axor plugin in Paseo (its agents get axor's work tools, axor_work, and say Paseo "
                   "started them; Paseo's plugins are switched on for it)?"):
            was = self.read_config().get("pluginsEnabled")
            if was is not True:
                self.change_config(lambda d: d.update(pluginsEnabled=True))
                state.change(self.name, lambda e: e.update(plugins_on=True, plugins_was=was))
                run.done("Paseo: its plugins are on (pluginsEnabled)")
                changed = True
            if changed:
                self.reload(run)
                changed = False
            self.install_plugin(run)
        else:
            run.not_done(f"Paseo: no plugin — its agents cannot hand work to axor ({MCP_NAME})")
        if changed:
            self.reload(run)
        for runtime in guard.RUNTIMES:
            for why in self.overrides(runtime, homes=False):
                run.not_done(f"Paseo: {why}")

    def install_plugin(self, run: Steps) -> None:
        there = self.installed()
        if there is not None and not self._plugin_is_ours(there):
            raise StepFailed(f"Paseo already has a plugin named {PLUGIN_ID} that is not axor's (in "
                             f"{there.get('path')}): remove it first (paseo plugin remove {PLUGIN_ID})")
        folder = self.copy_plugin()
        if there is not None:
            code, out, err = self.paseo_run("plugin", "reload", PLUGIN_ID, "--json", timeout=120)
        else:
            code, out, err = self.paseo_run("plugin", "install", str(folder), "--id", PLUGIN_ID, "--json",
                                            timeout=180)
        got = _json(out)
        if code != 0 or not isinstance(got, dict):
            raise StepFailed(f"Paseo did not install the plugin: {_said(out, err, code)} (is Paseo running?)")
        if got.get("status") == "failed":
            raise StepFailed(f"Paseo installed the plugin, but it failed to start: {got.get('error') or 'no reason'}")
        state.change(self.name, lambda e: e.update(entry=True, plugin_dir=str(folder)))
        run.done(f"Paseo: the plugin {PLUGIN_ID} is {got.get('status') or 'installed'} — its agents get axor's work "
                 f"tools ({MCP_NAME}: axor_submit, axor_wait, …) from their next session")

    def connected(self) -> list[str]:
        entry = state.tool(self.name)
        parts = super().connected()
        if "entry" not in parts and entry.get("acp"):
            parts.insert(0, "entry")
        return parts

    def disconnect_steps(self, run: Steps) -> None:
        entry = state.tool(self.name)
        try:
            data = self.read_config()
        except StepFailed:
            if entry.get("acp") or entry.get("plugins_on"):
                raise
            data = {}
        changed = did = False
        if self.acp_is_ours(self.providers(data).get(ACP_ID)):
            did = True
            if run.ask("Remove axor from Paseo's providers?"):
                def drop(d: dict[str, Any]) -> None:
                    providers = self.providers(d)
                    providers.pop(ACP_ID, None)
                    if not providers and isinstance(d.get("agents"), dict):
                        d["agents"].pop("providers", None)
                        if not d["agents"]:
                            d.pop("agents")

                self.change_config(drop)
                changed = True
                run.done("Paseo: axor is no longer one of its providers (its agents on axor stay, as history)")
            else:
                run.not_done("Paseo: axor stays one of its providers, as you asked")
        state.change(self.name, lambda e: e.pop("acp", None))
        listed = self.plugins()
        plugin = next((x for x in listed or [] if x.get("id") == PLUGIN_ID), None)
        if listed is None and (entry.get("entry") or entry.get("plugin_dir")):
            # Paseo cannot be asked now: its plugin and the files it runs from stay
            run.not_done(f"Paseo: the plugin {PLUGIN_ID} stays — Paseo did not answer; start Paseo and "
                         "disconnect it again")
            did = True
        elif plugin is not None and self._plugin_is_ours(plugin):
            did = True
            if run.ask(f"Remove the axor plugin from Paseo (`paseo plugin remove {PLUGIN_ID}`)?"):
                code, out, err = self.paseo_run("plugin", "remove", PLUGIN_ID, "--json", timeout=60)
                if code != 0 and self.installed() is not None:
                    raise StepFailed(f"Paseo did not remove the plugin: {_said(out, err, code)}")
                shutil.rmtree(self.plugin_dir(), ignore_errors=True)
                run.done(f"Paseo: the plugin {PLUGIN_ID} is removed — its agents no longer get {MCP_NAME}")
            else:
                run.not_done(f"Paseo: the plugin {PLUGIN_ID} stays, as you asked")
        elif plugin is None and entry.get("plugin_dir"):
            shutil.rmtree(self.plugin_dir(), ignore_errors=True)
        if listed is not None:
            state.change(self.name, lambda e: [e.pop(k, None) for k in ("entry", "plugin_dir")])
        now = self.read_config()
        if listed is not None and entry.get("plugins_on") and now.get("pluginsEnabled") is True:
            configured = now.get("plugins") if isinstance(now.get("plugins"), dict) else {}
            others = [k for k in configured if k != PLUGIN_ID]
            if others:
                run.done(f"Paseo: its plugins stay on — {', '.join(sorted(others))} still use them")
            elif run.ask("Switch Paseo's plugins off again (axor switched them on)?"):
                was = entry.get("plugins_was")

                def back(d: dict[str, Any]) -> None:
                    if was is None:
                        d.pop("pluginsEnabled", None)
                    else:
                        d["pluginsEnabled"] = was

                self.change_config(back)
                changed = did = True
                run.done("Paseo: its plugins are off again, as they were")
            else:
                run.not_done("Paseo: its plugins stay on, as you asked")
        if listed is not None:
            state.change(self.name, lambda e: [e.pop(k, None) for k in ("plugins_on", "plugins_was")])
        if changed:
            self.reload(run)
        if not did:
            run.done("Paseo: nothing of axor's in its config")

    # ── the guard where Paseo starts its agents ──────────────────────────────
    def agent_providers(self, data: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
        """(id, runtime, entry) of each Claude and Codex provider Paseo runs:
        its built-in ones (as config.json overrides them, or as they are) and
        each entry that extends one of them."""
        providers = self.providers(data)
        out = []
        for pid, entry in providers.items():
            if not isinstance(entry, dict):
                continue
            base = entry.get("extends") or (pid if pid in RUNTIME_OF else None)
            if base in RUNTIME_OF:
                out.append((str(pid), RUNTIME_OF[base], entry))
        for runtime, pid in PROVIDERS.items():
            if pid not in providers:
                out.append((pid, runtime, {}))
        return out

    def _daemon_envs(self) -> list[Mapping[str, str]]:
        return list(self.environs())

    def homes(self, runtime: str) -> list[tuple[str, Path]]:
        """(where it is set, the home) of each Claude or Codex home Paseo
        starts ``runtime`` with that is not the person's own."""
        try:
            data = self.read_config()
        except StepFailed:
            data = {}
        name = HOME_VAR[runtime]
        own = (Path.home() / (".claude" if runtime == "claude-code" else ".codex")).resolve()
        out: list[tuple[str, Path]] = []
        for env in self._daemon_envs():
            if env.get(name):
                out.append((f"{name} in Paseo's environment", Path(_expand(env[name]))))
        for pid, rt, entry in self.agent_providers(data):
            if rt != runtime or not _enabled(entry):
                continue
            env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
            settings = entry.get("instanceSettings") if isinstance(entry.get("instanceSettings"), dict) else {}
            field = settings.get(HOME_FIELD[runtime])
            if isinstance(env.get(name), str) and env[name].strip():
                out.append((f"{name} in the env of its provider {pid}", Path(_expand(env[name].strip()))))
            elif isinstance(field, dict) and field.get("mode") == "managed":
                out.append((f"the managed home of its provider {pid}", paseo_home(self.env) / "providers" / pid))
            elif isinstance(field, dict) and field.get("mode") == "custom" and str(field.get("path") or "").strip():
                out.append((f"the {HOME_FIELD[runtime]} of its provider {pid}",
                            Path(_expand(str(field["path"]).strip()))))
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
        """Why Paseo starts ``runtime`` where axor's guard is not, each by the
        name of what sets it; [] when nothing does."""
        try:
            data = self.read_config()
        except StepFailed as exc:
            return [str(exc)]
        binary = guard.AGENT_BINARIES[runtime]
        words = guard.WORDS[runtime]
        shim = os.path.realpath(guard.shim_dir())
        out: list[str] = []
        for pid, rt, entry in self.agent_providers(data):
            if rt != runtime or not _enabled(entry):
                continue
            command = entry.get("command")
            if isinstance(command, list) and command and all(isinstance(w, str) for w in command):
                first = command[0]
                stem = os.path.basename(first).lower().removesuffix(".exe").removesuffix(".cmd")
                if stem != binary:
                    out.append(f"agents.providers.{pid}.command starts {first}, not the {binary} found on PATH: "
                               f"Paseo starts {words} through it past axor's shim — remove the command, or "
                               f"make it start {guard.shim_dir() / binary}")
                elif past := past_the_shim(first, binary):
                    out.append(f"agents.providers.{pid}.command is {past} in Paseo's config, past axor's shim: "
                               f"Paseo starts {words} there unguarded — remove it (Paseo then finds {binary} on "
                               f"PATH, where the shim is first), or point it at {guard.shim_dir() / binary}")
                said = " ".join(shlex.quote(w) for w in command[1:])
                out += [f"the command of Paseo's provider {pid} ({why})" for why in _args_off(runtime, said)]
            env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
            if runtime == "claude-code" and isinstance(env.get("PATH"), str) and env["PATH"]:
                # Paseo finds Claude Code on the provider's PATH; Codex on its daemon's
                first = shutil.which(binary, path=env["PATH"])
                if first and os.path.dirname(os.path.realpath(first)) != shim:
                    out.append(f"PATH in the env of Paseo's provider {pid} finds {binary} at {first}, before "
                               f"axor's shim: put {guard.shim_dir()} first there, or remove that PATH")
            options = entry.get("options") if isinstance(entry.get("options"), dict) else {}
            extra = options.get("extraArgs") if isinstance(options.get("extraArgs"), dict) else {}
            if runtime == "claude-code" and extra:
                said = " ".join(f"--{k}" + (f" {shlex.quote(str(v))}" if v is not None else "")
                                for k, v in extra.items())
                out += [f"options.extraArgs of Paseo's provider {pid} ({why})" for why in _args_off(runtime, said)]
        for env in self._daemon_envs():
            path = env.get("PATH")
            first = shutil.which(binary, path=path) if path else None
            if first and os.path.dirname(os.path.realpath(first)) != shim:
                out.append(f"the PATH of Paseo's daemon finds {binary} at {first}, before axor's shim: quit Paseo "
                           f"and start it again from a new terminal or a new login, where {guard.shim_dir()} is "
                           "first on PATH")
                break
        if homes:
            for where, home in self.homes(runtime):
                if not hooks.has_hooks(runtime, Path.home(), user=True, config_dir=home):
                    out.append(f"{where} is {home}, where axor's hooks are not: Paseo starts {words} with that "
                               f"home unguarded — `axor-wrap tools connect paseo` puts them there")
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
                    run.not_done(f"{guard.WORDS[runtime]}: no hooks in {home} — agents Paseo starts with it "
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
    def driver(self, found: detect.Found) -> PaseoDriver:
        return PaseoDriver(self)


class PaseoDriver:
    """Each agent of the check is a Paseo agent (``paseo run``) in a new
    worktree of a scratch project."""

    name = "paseo"

    def __init__(self, paseo: Paseo) -> None:
        self.paseo = paseo

    def prepare(self, repo: Path) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        code, out, err = self.paseo.paseo_run("project", "create", str(repo), "--json", timeout=120)
        got = _json(out)
        project = str(got.get("projectId") or "") if isinstance(got, dict) else ""
        if code != 0 or not project:
            raise CheckError(f"Paseo did not take the scratch project: {_said(out, err, code)}")
        return {"repo": repo, "project": project}

    def start(self, ctx: dict[str, Any], runtime: str, task: str, n: int) -> dict[str, Any]:
        from axor_wrap.tools.check import CheckError

        if os.name == "nt":
            task = " ".join(task.split())      # paseo.cmd: cmd.exe ends an argument at a line's end
        branch = f"axor-check-{n}-{os.urandom(3).hex()}"
        code, out, err = self.paseo.paseo_run(
            "run", "--no-wait", "--json", "--provider", PROVIDERS[runtime], "--model", MODELS[runtime],
            "--mode", MODES[runtime], "--title", f"axor check {n}", "--label", "axor=check",
            "--new-workspace", "worktree", "--worktree-mode", "branch-off", "--new-branch", branch,
            "--base", "refs/heads/main", "--cwd", str(ctx["repo"]), task, cwd=str(ctx["repo"]), timeout=180)
        got = _json(out)
        agent = str(got.get("agentId") or "") if isinstance(got, dict) else ""
        if code != 0 or not agent:
            raise CheckError(f"Paseo did not start agent {n}: {_said(out, err, code)}")
        workspace = _WORKSPACE.search(err or "")
        return {"agent": agent, "workspace": workspace.group(1) if workspace else ""}

    def wait(self, ctx: dict[str, Any], handle: dict[str, Any], timeout: float) -> str:
        seconds = max(1, int(timeout))
        code, out, err = self.paseo.paseo_run("wait", handle["agent"], "--timeout", f"{seconds}s", "--json",
                                              timeout=seconds + 60)
        got = _json(out)
        status = str(got.get("status") or "") if isinstance(got, dict) else ""
        if code != 0 or not status:
            return f"agent {handle['agent']} was not waited for: {_said(out, err, code)}"
        if status == "idle":
            return ""
        if status == "permission":
            return (f"agent {handle['agent']} waits for a permission in Paseo: the check runs at full access and "
                    "asks nothing, so something else asked")
        if status == "timeout":
            return f"agent {handle['agent']} did not finish in {seconds // 60} minutes"
        return f"agent {handle['agent']} ended {status}: {' '.join(str(got.get('message') or '').split())[:200]}"

    def cleanup(self, ctx: dict[str, Any], handles: list[dict[str, Any]]) -> list[str]:
        said = []
        for handle in handles:
            code, out, err = self.paseo.paseo_run("delete", handle["agent"], "--json", timeout=60)
            if code != 0:
                said.append(f"the agent {handle['agent']} stays in Paseo: {_said(out, err, code)}")
        # its workspaces archived, Paseo's worktrees of them removed, the project gone
        code, out, err = self.paseo.paseo_run("project", "delete", ctx["project"], "--force", "--json", timeout=180)
        if code != 0:
            said.append(f"the scratch project stays in Paseo: {_said(out, err, code)}")
        return said


ADAPTER = Paseo
