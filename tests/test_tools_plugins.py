"""The plugins axor ships for Orca and bb hold to each tool's rules as their
code defines them (Orca 1.4.214's orca-plugin.json schema, bb 0.52.0's
pluginPackageJsonSchema and provider-acp's custom agent), and do what they
say when their host calls them (with Node, when it is here)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from axor_wrap.tools import bb as bb_tool
from axor_wrap.tools import guard, worktrees
from axor_wrap.tools import orca as orca_tool

ORCA_DIR = Path(orca_tool.__file__).parent / "plugin"
BB_DIR = Path(bb_tool.__file__).parent / "plugin"
NODE = shutil.which("node")

# ── Orca (src/shared/plugins/manifest, contributions; docs/reference/plugin-manifest.md) ──
ORCA_TOP = {"$schema", "manifestVersion", "execution", "id", "publisher", "name", "version", "description",
            "author", "repository", "license", "homepage", "icon", "engines", "main", "capabilities", "cover",
            "screenshots", "pluginApi", "contributes"}
ORCA_POINTS = {"panels", "commands", "events", "hooks", "languagePacks", "keybindings", "vmRecipes", "themes",
               "terminalThemes", "iconThemes", "fonts", "syntaxes", "customEditors", "newFiles", "settings",
               "statusBarItems", "mcpServers"}
ORCA_RESERVED = {"agentHarnesses", "skills", "taskSources", "connections", "sidebarCards"}
ORCA_CAPABILITIES = {"workspace:read", "workspace:write", "agent:read", "agent:launch", "terminal:send",
                     "terminal:read", "notifications:show", "storage:own", "secrets:own", "settings:own",
                     "appearance:write", "workspace:create", "automation:read", "automation:write",
                     "history:read"}
ORCA_ICONS = {"activity", "bar-chart-3", "bell", "blocks", "book", "bot", "bug", "calendar", "cloud", "code",
              "database", "file-text", "flag", "folder", "gauge", "globe", "hammer", "layers", "lightbulb",
              "package", "plug", "puzzle", "rocket", "star", "terminal", "wrench", "zap", "add", "remove",
              "delete", "edit", "refresh", "search", "settings", "check", "close", "info", "warning", "error",
              "open-external", "copy", "download", "upload", "play", "pause", "stop", "more", "expand",
              "collapse", "next", "filter", "branch", "file", "agent", "link"}
ORCA_EVENTS = {"workspace.created", "workspace.removed", "agent.status.changed", "workspace.changed",
               "editor.typography.changed"}
ORCA_HOOKS = {"terminal.send", "workspace.create.before", "workspace.create.after", "agent.launch.before",
              "agent.prompt.before", "agent.tool.before", "agent.tool.after", "editor.save.before"}
# the first release that reads each field this manifest uses
ORCA_SINCE = {"manifestVersion": "1.4.245", "no-publisher": "1.4.246", "hooks": "1.4.248",
              "mcpServers": "1.4.276"}
# what Orca 1.4.214 at 10f03d37 gates plugins against (pluginHostVersion): the newest
# "since" its schemas cite, as its package version is older than its own fields
ORCA_HOST = "1.4.291"


def _semver(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def orca_problems(manifest: dict, folder: Path) -> list[str]:
    out = []
    out += [f"unknown top-level key {k}" for k in set(manifest) - ORCA_TOP]
    for key in ("manifestVersion", "execution", "id", "name", "version", "engines"):
        if key not in manifest:
            out.append(f"{key} is required")
    if manifest.get("manifestVersion") != 2:
        out.append("manifestVersion must be 2")
    if manifest.get("execution") != "trusted-worker":
        out.append("main, events and hooks need the trusted-worker profile")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", manifest.get("id", "")) or manifest["id"].startswith("orca"):
        out.append("id must be kebab-case and not start with orca")
    if not re.fullmatch(r"\d+\.\d+\.\d+", manifest.get("version", "")):
        out.append("version must be semver")
    engines = manifest.get("engines", {})
    if set(engines) != {"orca"} or not re.fullmatch(r">=\d+\.\d+\.\d+", engines.get("orca", "")):
        out.append('engines.orca must be ">=x.y.z"')
    else:
        floor = _semver(engines["orca"][2:])
        out += [f"engines.orca below {since}, which {what} needs" for what, since in ORCA_SINCE.items()
                if floor < _semver(since)]
        if floor > _semver(ORCA_HOST):
            out.append("engines.orca above what the tested Orca reads")
    main = manifest.get("main", "")
    if not main.endswith((".js", ".mjs")) or not (folder / main).is_file():
        out.append("main must be a .js/.mjs file in the plugin")
    caps = [c.get("kind") for c in manifest.get("capabilities", [])]
    out += [f"unknown capability {c}" for c in caps if c not in ORCA_CAPABILITIES]
    if any(set(c) != {"kind"} for c in manifest.get("capabilities", [])):
        out.append("a capability has only kind")
    points = manifest.get("contributes", {})
    out += [f"unknown contribution point {k}" for k in set(points) - ORCA_POINTS - ORCA_RESERVED]
    out += [f"{k} is reserved and must stay empty" for k in ORCA_RESERVED if points.get(k)]
    for panel in points.get("panels", []):
        if set(panel) - {"id", "title", "icon", "entry", "ui", "whenHidden"} or not {"id", "title", "entry"} <= set(panel):
            out.append(f"panel {panel}")
        if panel.get("icon") not in ORCA_ICONS or not (folder / panel["entry"]).is_file():
            out.append(f"panel {panel.get('id')}: icon or entry")
    ids = [c["id"] for c in points.get("commands", [])]
    if len(ids) != len(set(ids)):
        out.append("command ids repeat")
    for command in points.get("commands", []):
        if set(command) - {"id", "title", "when", "action", "replaces"} or command.get("when", "global") not in (
                "global", "workspace"):
            out.append(f"command {command}")
    for event in points.get("events", []):
        if set(event) != {"on"} or event["on"] not in ORCA_EVENTS:
            out.append(f"event {event}")
        if event["on"].startswith("workspace.") and "workspace:read" not in caps:
            out.append("workspace events need workspace:read")
    for hook in points.get("hooks", []):
        if set(hook) - {"event", "onError"} or hook["event"] not in ORCA_HOOKS or hook.get("onError", "pass") not in (
                "pass", "deny"):
            out.append(f"hook {hook}")
    for server in points.get("mcpServers", []):
        if set(server) - {"name", "url", "command", "args", "env"} or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",
                                                                                      server["name"]):
            out.append(f"mcp server {server}")
        if ("url" in server) == ("command" in server):
            out.append("an MCP server has either url or command")
        if not all(isinstance(a, str) for a in server.get("args", [])):
            out.append("MCP args are strings")
    return out


def test_the_orca_manifest_is_one_orca_accepts() -> None:
    manifest = json.loads((ORCA_DIR / "orca-plugin.json").read_text())
    assert orca_problems(manifest, ORCA_DIR) == []
    points = manifest["contributes"]
    assert points["hooks"] == [{"event": "agent.launch.before", "onError": "deny"}]
    assert points["events"] == [{"on": "workspace.created"}]
    assert points["mcpServers"] == [{"name": "axor_work", "command": "axor-wrap", "args": ["work", "mcp"]}]
    assert [c["title"] for c in points["commands"]] == ["Give to axor: tree", "Give to axor: swarm"]


def test_the_validator_finds_what_orca_refuses() -> None:
    manifest = json.loads((ORCA_DIR / "orca-plugin.json").read_text())
    for change, problem in [
        ({"engines": {"orca": ">=1.4.248"}}, "mcpServers needs"),
        ({"engines": {"orca": "^1.4.276"}}, 'engines.orca must be ">=x.y.z"'),
        ({"id": "orca-axor"}, "kebab-case"),
        ({"surprise": 1}, "unknown top-level key"),
        ({"capabilities": []}, "workspace events need workspace:read"),
        ({"contributes": {**manifest["contributes"], "skills": ["x"]}}, "reserved"),
    ]:
        assert any(problem in p for p in orca_problems({**manifest, **change}, ORCA_DIR)), change


@pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")
def test_the_copy_connect_installs_is_one_orca_accepts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = orca_tool.Orca().copy_plugin()
    manifest = json.loads((folder / "orca-plugin.json").read_text())
    assert orca_problems(manifest, folder) == []
    assert manifest["contributes"]["mcpServers"][0]["command"] == sys.executable


# ── bb (packages/domain/src/plugin-manifest.ts, plugin-id.ts; provider-acp/src/agents.ts) ──
BB_TOP_REQUIRED = {"name", "version", "bb"}
BB_KEYS = {"name", "description", "branding", "experimental_providers", "server", "app", "host", "skills", "themes"}
BB_RESERVED_IDS = {"npm", "cache", "runtime", "snapshots"}
ACP_KEYS = {"id", "displayName", "command", "args", "env", "cwd", "dialect", "modelCli", "reasoningCli",
            "nativeReasoning", "nativeSkillRoots", "permissionCli", "supportsManualCompaction", "providerUsage"}


def derive_plugin_id(name: str) -> str:
    base = name.split("/")[-1]
    out = re.sub(r"[^a-z0-9-]", "-", re.sub(r"^bb-plugin-", "", base).lower()).strip("-")
    if not out or out in BB_RESERVED_IDS:
        raise ValueError(name)
    return out


def bb_problems(package: dict, folder: Path) -> list[str]:
    out = [f"{k} is required" for k in BB_TOP_REQUIRED - set(package)]
    if not all(isinstance(package.get(k), str) and package[k].strip() for k in ("name", "version")):
        out.append("name and version are non-empty strings")
    if set(package.get("engines", {})) - {"bb", "bbPluginSdk"}:
        out.append("engines has bb and bbPluginSdk only")
    bb = package.get("bb", {})
    out += [f"unknown bb key {k}" for k in set(bb) - BB_KEYS]
    for key in ("name", "description", "server"):
        if not isinstance(bb.get(key), str) or not bb[key].strip():
            out.append(f"bb.{key} is required")
    branding = bb.get("branding", {})
    if set(branding) - {"icon", "logo", "experimental_icons"} or not (branding.get("icon") or branding.get("logo")):
        out.append("bb.branding needs an icon or a logo")
    if "/" in str(branding.get("icon", "")):
        out.append("branding.icon is a host glyph name here")
    if bb.get("server") and not (folder / bb["server"]).is_file():
        out.append("bb.server must exist")
    try:
        if derive_plugin_id(package.get("name", "")).startswith("bb--"):
            out.append("bb-- ids are bb's own")
    except ValueError:
        out.append("no plugin id from the package name")
    return out


def acp_problems(agent: dict) -> list[str]:
    out = [f"unknown key {k}" for k in set(agent) - ACP_KEYS]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", agent.get("id", "")):
        out.append("id is a slug")
    out += [f"{k} is required" for k in ("displayName", "command") if not agent.get(k)]
    if not all(isinstance(a, str) for a in agent.get("args", [])):
        out.append("args are strings")
    return out


def test_the_bb_package_is_one_bb_accepts() -> None:
    package = json.loads((BB_DIR / "package.json").read_text())
    assert bb_problems(package, BB_DIR) == []
    assert package["name"] == "@axor/bb" and derive_plugin_id(package["name"]) == bb_tool.PLUGIN_ID
    assert package["type"] == "module" and package["bb"]["skills"] == []


def test_the_acp_agent_is_one_provider_acp_accepts() -> None:
    agent = bb_tool.Bb().acp_agent()
    assert acp_problems(agent) == []
    assert agent["id"] == "axor" and agent["args"][-2:] == ["work", "acp"]
    assert acp_problems({**agent, "extra": 1}) == ["unknown key extra"]
    assert acp_problems({**agent, "id": "Axor"}) == ["id is a slug"]


# ── what the plugins do when their host calls them ───────────────────────────
NODE_ONLY = pytest.mark.skipif(NODE is None or os.name == "nt", reason="needs Node and a POSIX stand-in")


def _node(script: str, cwd: Path) -> dict:
    done = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=cwd, capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


WORKTREE = Path(__file__).resolve().parent.parent


class Factory:
    """The daemon's side of ~/.axor/work.sock, behind the real `axor-wrap work`
    the plugins run: what they asked, and an item for each submit."""

    def __init__(self) -> None:
        self.asked: list[dict] = []

    def handle(self, request: dict, pid: int | None) -> dict:
        self.asked.append(request)
        item = {"id": "w-000001", "repo": "Acme/App", "state": "waiting", "way": request.get("way", "tree"),
                "from": request.get("from", "cli"), "title": "add a dark mode", "asks": []}
        if request["op"] == "list":
            return {"ok": True, "items": [item]}
        return {"ok": True, **item}


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    from axor_wrap.work import api, client

    folder = tempfile.mkdtemp(prefix="axw-", dir="/tmp")                   # a socket's path is short
    path = os.path.join(folder, "w.sock")
    monkeypatch.setenv(client.ENV_SOCKET, path)
    monkeypatch.setenv("PYTHONPATH", str(WORKTREE))
    got = Factory()
    server = api.UnixServer(got, path).start()
    yield got
    server.close()
    shutil.rmtree(folder, ignore_errors=True)


def _repo(at: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(at)], check=True)
    subprocess.run(["git", "-C", str(at), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "i"], check=True)
    return at


def _copy(source: Path, tmp_path: Path, name: str, home: Path) -> Path:
    """The plugin as connect leaves it: axor-command.json names the real axor-wrap."""
    folder = tmp_path / name
    shutil.copytree(source, folder)
    (folder / "axor-command.json").write_text(json.dumps(
        {"command": guard.command(), "plane": "https://plane.example", "home": str(home)}))
    return folder


@NODE_ONLY
def test_orca_s_launch_hook_runs_the_shim_and_its_commands_submit(tmp_path: Path, factory: Factory) -> None:
    home = tmp_path / "home"
    (home / ".axor" / "bin").mkdir(parents=True)
    for name in ("claude", "codex"):
        (home / ".axor" / "bin" / name).write_text("#!/bin/sh\n")
    folder = _copy(ORCA_DIR, tmp_path, "orca-plugin", home)
    wt = _repo(tmp_path / "wt-1")
    script = """
import activate from './main.mjs'
const hooks = {}, events = {}, commands = {}, handlers = {}
const workspaces = [
  { id: 'w-local', kind: 'worktree', path: %(wt)s, hostId: 'local', name: 'feature' },
  { id: 'w-ssh', kind: 'worktree', path: '/srv/app', hostId: 'ssh:box', name: 'remote' },
]
const orca = {
  host: { call: async (method, params) => {
    if (method === 'workspace.list') return { workspaces, truncated: false }
    if (method === 'workspace.readContext') return { workspaceId: 'w-local', branch: 'x', displayName: 'feature', terminals: [] }
    if (method === 'agents.list') return { agents: [{ terminalId: 't', agent: 'claude', state: 'done', task: { title: 'add a dark mode' } }] }
    if (method === 'notifications.show') return { delivered: true }
    throw new Error('not faked: ' + method)
  }, has: () => true },
  hooks: { on: (name, fn) => { hooks[name] = fn } },
  events: { on: (name, fn) => { events[name] = fn } },
  commands: { register: (id, fn) => { commands[id] = fn } },
  panels: { handle: (name, fn) => { handlers[name] = fn }, post() {} },
  log: () => {},
}
activate(orca)
const next = (e) => e
const out = {}
out.local = await hooks['agent.launch.before']({ agent: 'claude', workspaceId: 'w-local', workspaceKind: 'worktree', command: 'claude --resume s1', env: { A: '1' } }, next)
out.remote = await hooks['agent.launch.before']({ agent: 'codex', workspaceId: 'w-ssh', workspaceKind: 'worktree', command: 'codex', env: {} }, next)
out.other = await hooks['agent.launch.before']({ agent: 'claude', workspaceId: 'w-local', workspaceKind: 'worktree', command: 'npm test', env: {} }, next)
await events['workspace.created']({ workspaceId: 'w-local', kind: 'worktree', path: %(wt)s, branch: 'x' })
out.given = await commands['axor.give.swarm'](undefined, {})
out.items = await handlers['items']({}, {})
console.log(JSON.stringify(out))
""" % {"wt": json.dumps(str(wt))}
    out = _node(script, folder)
    shim = str(home / ".axor" / "bin" / "claude")
    assert out["local"]["command"] == f"'{shim}' --resume s1"
    assert out["local"]["env"] == {"A": "1", "AXOR_LAUNCHER": "orca"}
    assert out["remote"]["command"] == "codex" and out["remote"]["env"] == {}
    assert out["other"]["command"] == "npm test"
    assert [w["path"] for w in worktrees.of_tool("orca")] == [os.path.realpath(wt)]
    assert out["given"] == "axor took it: w-000001 (waiting)"
    submit = next(r for r in factory.asked if r["op"] == "submit")
    assert (submit["from"], submit["way"], submit["checkout"], submit["text"]) == (
        "orca", "swarm", os.path.realpath(wt), "add a dark mode")
    assert out["items"]["items"][0]["url"] == "https://plane.example/#/factory/acme-app-5f89/w-000001"
    assert next(r for r in factory.asked if r["op"] == "list")["checkout"] == os.path.realpath(wt)


@NODE_ONLY
def test_bb_s_tools_hand_work_over_and_its_worktrees_register(tmp_path: Path, factory: Factory) -> None:
    folder = _copy(BB_DIR, tmp_path, "bb-plugin", tmp_path)
    wt = _repo(tmp_path / "bb-wt")
    script = """
import plugin from './server.js'
const tools = {}, events = {}
let cli = null
const environment = { id: 'env-1', path: %(wt)s, managed: true, isWorktree: true, hostId: 'h' }
const bb = {
  sdk: {
    threads: { get: async ({ threadId }) => ({ id: threadId, environmentId: 'env-1' }) },
    environments: { get: async ({ environmentId }) => environment },
  },
  agents: { registerTool: (t) => { tools[t.name] = t } },
  cli: { register: (c) => { cli = c } },
  events: { on: (name, fn) => { (events[name] ||= []).push(fn) } },
  log: { warn: () => {}, info: () => {} },
}
await plugin(bb)
const out = { tools: Object.keys(tools).sort(), cli: cli.name }
out.submit = await tools.axor_submit.execute({ text: 'add a dark mode', way: 'tree' }, { threadId: 't-1' })
out.status = await tools.axor_status.execute({ id: 'w-000001' }, { threadId: 't-1' })
await Promise.all(events['thread.created'].map((fn) => fn({ thread: { id: 't-1', environmentId: 'env-1' } })))
await new Promise((r) => setTimeout(r, 500))
out.list = await cli.run(['list', '--json'], { threadId: 't-1' })
console.log(JSON.stringify(out))
""" % {"wt": json.dumps(str(wt))}
    out = _node(script, folder)
    assert out["tools"] == ["axor_answer", "axor_cancel", "axor_result", "axor_status", "axor_submit", "axor_wait"]
    assert out["cli"] == "axor"
    assert json.loads(out["submit"]["content"][0]["text"])["id"] == "w-000001"
    submit, status = factory.asked[:2]
    assert (submit["op"], submit["from"], submit["way"], submit["checkout"], submit["text"]) == (
        "submit", "bb", "tree", os.path.realpath(wt), "add a dark mode")
    assert status == {"op": "status", "tool": "cli", "id": "w-000001"}
    assert json.loads(out["status"]["content"][0]["text"])["state"] == "waiting"
    assert [w["path"] for w in worktrees.of_tool("bb")] == [os.path.realpath(wt)]
    assert out["list"]["exitCode"] == 0 and "w-000001" in out["list"]["stdout"]
