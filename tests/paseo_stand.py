"""A stand-in for Paseo's CLI ``paseo`` (Paseo is not installed in tests).

It records its arguments as one JSON line in ``$FAKE_LOG`` and answers as
Paseo 0.23.0's CLI does with ``--json`` (the shapes of its commands' results:
``plugin ls|install|reload|remove``, ``reload``, ``project create|delete``,
``run``, ``wait``, ``delete``). An agent it runs is a stand-in agent
(tests.tools_fakes.agent) in a new worktree of the scratch repository, whose
sessions say Paseo started them (Paseo puts ``PASEO_AGENT_ID`` in every
agent's environment). ``$FAKE_PASEO``: ``off`` (no daemon runs), ``failed``
(the plugin fails to start), ``permission`` / ``busy`` (what ``wait`` says).

Installed as a script with its interpreter's line, or on Windows as a
``.cmd`` that runs it, as npm installs ``paseo.cmd``.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def install(bin_: Path, name: str = "paseo") -> Path:
    bin_.mkdir(parents=True, exist_ok=True)
    text = (f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            "from tests import paseo_stand\nsys.exit(paseo_stand.main(sys.argv[1:]))\n")
    if os.name != "nt":
        exe = bin_ / name
        exe.write_text(text, encoding="utf-8")
        exe.chmod(0o755)
        return exe
    script = bin_.parent / f"{bin_.name}-stand" / f"{name}.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(text, encoding="utf-8")
    exe = bin_ / f"{name}.cmd"
    exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n',
                   encoding="utf-8", newline="")
    return exe


def _record(argv: list[str]) -> None:
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")


def _state() -> dict:
    path = Path(os.environ["FAKE_STATE"])
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save(data: dict) -> None:
    Path(os.environ["FAKE_STATE"]).write_text(json.dumps(data), encoding="utf-8")


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1] if name in argv else ""


def _config() -> dict:
    home = os.environ.get("PASEO_HOME") or os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".paseo")
    path = Path(home) / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _fail(code: str, message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    print(json.dumps({"code": code, "message": message}))
    return 1


def main(argv: list[str]) -> int:
    _record(argv)
    data = _state()
    mode = os.environ.get("FAKE_PASEO", "")
    if argv in (["--version"], ["-v"]):
        print(os.environ.get("FAKE_VERSION", "0.23.0"))
        return 0
    if mode == "off":
        return _fail("DAEMON_NOT_RUNNING", "Cannot connect to the Paseo daemon at 127.0.0.1:6767. Start it with "
                                           "`paseo daemon start`.")
    if argv[:1] == ["reload"]:
        data["reloads"] = data.get("reloads", 0) + 1
        _save(data)
        print(json.dumps({"appliedPaths": ["agents.providers"], "restartRequiredPaths": [],
                          "overrideControlledPaths": []}))
        return 0
    plugins = data.setdefault("plugins", {})
    if argv[:2] == ["plugin", "ls"]:
        print(json.dumps([{"id": k, "path": v, "enabled": True, "required": False, "status": "running"}
                          for k, v in plugins.items()]))
        return 0
    if argv[:2] == ["plugin", "install"]:
        folder = Path(argv[2])
        if not (folder / "paseo-plugin.json").is_file() or not (folder / "index.server.ts").is_file():
            return _fail("PLUGIN_INVALID", f"{folder} has no paseo-plugin.json and index.server.ts")
        if _config().get("pluginsEnabled") is not True:
            return _fail("PLUGINS_DISABLED", "Plugins are disabled on this host")
        pid = _flag(argv, "--id") or json.loads((folder / "paseo-plugin.json").read_text())["id"]
        plugins[pid] = str(folder)
        _save(data)
        status = "failed" if mode == "failed" else "running"
        print(json.dumps({"id": pid, "path": str(folder), "enabled": True, "status": status,
                          **({"error": "SyntaxError in index.server.ts"} if status == "failed" else {})}))
        return 0
    if argv[:2] in (["plugin", "reload"], ["plugin", "remove"]):
        if argv[2] not in plugins:
            return _fail("PLUGIN_NOT_FOUND", f"Plugin is not configured: {argv[2]}")
        path = plugins[argv[2]]
        if argv[1] == "remove":
            plugins.pop(argv[2])
            data.setdefault("removed", []).append(argv[2])
        _save(data)
        print(json.dumps({"id": argv[2], "path": path, "enabled": argv[1] != "remove",
                          "status": "disabled" if argv[1] == "remove" else "running"}))
        return 0
    if argv[:2] == ["project", "create"]:
        data["repo"] = argv[2]
        _save(data)
        print(json.dumps({"projectId": "prj_1", "name": Path(argv[2]).name, "kind": "git", "path": argv[2]}))
        return 0
    if argv[:2] == ["project", "delete"]:
        data.setdefault("deleted", []).append(argv[2])
        _save(data)
        print(json.dumps({"projectId": argv[2], "removed": True}))
        return 0
    if argv[:1] == ["run"]:
        from tests import tools_fakes

        n = str(len(data.get("agents", [])) + 1)
        data.setdefault("agents", []).append(n)
        _save(data)
        runtime = {"claude": "claude-code", "codex": "codex"}[_flag(argv, "--provider")]
        tree = tools_fakes.agent(Path(data["repo"]), n, argv[-1], runtime, "paseo")
        print(f"Created workspace ws_{n} - {tree.name} ({_flag(argv, '--new-branch')})", file=sys.stderr)
        print(json.dumps({"agentId": f"agt_{n}", "status": "running", "provider": _flag(argv, "--provider"),
                          "cwd": str(tree), "title": _flag(argv, "--title")}))
        return 0
    if argv[:1] == ["wait"]:
        status = {"permission": "permission", "busy": "timeout"}.get(mode, "idle")
        print(json.dumps({"agentId": argv[1], "status": status, "message": "Agent is idle."}))
        return 0
    if argv[:1] == ["delete"]:
        data.setdefault("deleted", []).append(argv[1])
        _save(data)
        print(json.dumps([{"agentId": argv[1], "deleted": True}]))
        return 0
    return _fail("UNKNOWN", f"not faked: {argv}")
