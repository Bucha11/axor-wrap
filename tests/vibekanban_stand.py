"""A stand-in for Vibe Kanban 0.1.48 (commit 09576b3e) in tests of
axor_wrap.tools.vibekanban: its npm CLI ``vibe-kanban`` (``--version``), and
its local server as axor calls it (``/api/health``, ``/api/profiles``,
``/api/repos``, ``/api/workspaces/start``, ``/api/execution-processes/<id>``,
``DELETE /api/workspaces/<id>``), answering in its envelope
``{"success": true, "data": …}`` and writing its port file where it does.

A workspace it starts builds the command line Vibe Kanban would (the
profile's base command or its npx default, its own arguments, the profile's
extra ones), notes it with the environment it would set (``VK_WORKSPACE_ID``),
and runs a stand-in agent (tests.tools_fakes.agent) that is guarded only when
that command is axor's shim, unless ``$FAKE_AGENT`` says otherwise.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from axor_wrap.tools import vibekanban as vk

CLI = '''import os, sys
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("FAKE_VK_SAYS") or "vibe-kanban/" + os.environ.get("FAKE_VERSION", "0.1.48")
          + " linux-x64 node-v22.11.0")
    sys.exit(0)
sys.exit(2)
'''
# what Vibe Kanban adds after the base command (claude.rs, codex.rs)
OWN = {"CLAUDE_CODE": ["-p", "--disallowedTools=AskUserQuestion", "--dangerously-skip-permissions", "--verbose",
                       "--output-format=stream-json", "--input-format=stream-json"],
       "CODEX": ["app-server"]}


def install_cli(bin_: Path, name: str, text: str = CLI) -> Path:
    """A CLI on ``bin_``: a script with its interpreter's line, or on Windows
    a ``.cmd`` that runs it (as tests/engine_stand.py does)."""
    bin_.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = bin_ / name
        exe.write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
        exe.chmod(0o755)
        return exe
    script = bin_.parent / f"{bin_.name}-stand" / f"{name}.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(text, encoding="utf-8")
    exe = bin_ / f"{name}.cmd"
    exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n',
                   encoding="utf-8", newline="")
    return exe


def overrides_of(executors: dict[str, Any]) -> dict[str, Any]:
    """What Vibe Kanban keeps in profiles.json: what differs from its own."""
    out: dict[str, Any] = {}
    for executor, profile in executors.items():
        default = vk.DEFAULTS.get(executor, {})
        kept = {k: v for k, v in profile.items() if k == vk.NOT_VARIANT or default.get(k) != v}
        if kept:
            out[executor] = kept
    return out


class Server:
    """Vibe Kanban's server, on 127.0.0.1, its port in its port file."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)
        self.calls: list[tuple[str, str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.repos: dict[str, str] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.processes: dict[str, dict[str, Any]] = {}
        path = vk.profiles_path(self.env)
        self.overrides = json.loads(path.read_text(encoding="utf-8"))["executors"] if path.exists() else {}
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: ANN401
                pass

            def _answer(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _do(self, method: str) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size).decode() if size else ""
                code, data = server.route(method, self.path, raw)
                if code == 200:
                    self._answer(200, {"success": True, "data": data, "message": None})
                else:
                    self._answer(code, {"success": False, "data": None, "message": data})

            def do_GET(self) -> None:  # noqa: N802
                self._do("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._do("POST")

            def do_PUT(self) -> None:  # noqa: N802
                self._do("PUT")

            def do_DELETE(self) -> None:  # noqa: N802
                self._do("DELETE")

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)

    def __enter__(self) -> Server:
        self.thread.start()
        port = vk.port_file(self.env)
        port.parent.mkdir(parents=True, exist_ok=True)
        port.write_text(json.dumps({"main_port": self.http.server_address[1], "preview_proxy_port": 1}))
        return self

    def __exit__(self, *exc: object) -> None:
        self.http.shutdown()
        self.http.server_close()
        with contextlib.suppress(OSError):
            vk.port_file(self.env).unlink()

    # ── what it answers ──────────────────────────────────────────────────────
    def merged(self) -> dict[str, Any]:
        return vk.merged(self.overrides)

    def route(self, method: str, path: str, raw: str) -> tuple[int, Any]:  # noqa: PLR0911
        body = json.loads(raw) if raw else None
        self.calls.append((method, path, body))
        parts = path.split("?")[0].strip("/").split("/")
        if parts == ["api", "health"]:
            return 200, "OK"
        if parts == ["api", "profiles"] and method == "GET":
            return 200, {"content": json.dumps({"executors": self.merged()}, indent=2),
                         "path": str(vk.profiles_path(self.env))}
        if parts == ["api", "profiles"] and method == "PUT":
            self.overrides = overrides_of(body["executors"])
            path = vk.profiles_path(self.env)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"executors": self.overrides}, indent=2), encoding="utf-8")
            return 200, "Executor profiles updated successfully"
        if parts == ["api", "repos"] and method == "POST":
            rid = str(uuid.uuid4())
            self.repos[rid] = body["path"]
            return 200, {"id": rid, "path": body["path"], "name": Path(body["path"]).name}
        if parts[:2] == ["api", "repos"] and method == "DELETE":
            if any(w["repo"] == parts[2] for w in self.workspaces.values()):
                return 409, "Repository is used by 1 active workspace(s)"
            self.repos.pop(parts[2], None)
            return 200, None
        if parts == ["api", "workspaces", "start"]:
            return 200, self.start(body)
        if parts[:2] == ["api", "workspaces"] and method == "DELETE":
            self.workspaces.pop(parts[2], None)
            return 200, None
        if parts[:2] == ["api", "execution-processes"] and len(parts) == 3:
            one = self.processes.get(parts[2])
            return (200, one) if one else (404, "not found")
        if parts[:2] == ["api", "execution-processes"] and parts[3:] == ["stop"]:
            self.processes[parts[2]]["status"] = "killed"
            return 200, None
        return 404, f"not faked: {method} {path}"

    def start(self, body: dict[str, Any]) -> dict[str, Any]:
        from tests import tools_fakes

        config = body["executor_config"]
        executor = config["executor"]
        runtime = vk.RUNTIME_OF[executor]
        settings = vk._settings(self.merged()[executor], config.get("variant") or "DEFAULT", executor)
        base = settings.get("base_command_override") or vk.STARTS[runtime]
        extra = vk.split(" ".join(str(p) for p in settings.get("additional_params") or []))
        argv = [*vk.split(base), *OWN[executor], *extra]
        wid, pid = str(uuid.uuid4()), str(uuid.uuid4())
        env = {**(settings.get("env") or {}), "VK_WORKSPACE_ID": wid, "VK_WORKSPACE_BRANCH": f"vk/{wid[:4]}"}
        self.runs.append({"argv": argv, "env": env, "config": config, "prompt": body["prompt"]})
        repo = Path(self.repos[body["repos"][0]["repo_id"]])
        through = vk._is_shim(base, runtime) and Path(vk.split(base)[0]).is_file()
        mode = os.environ.get("FAKE_AGENT") or ("guarded" if through else "unguarded")
        with _env("FAKE_AGENT", mode):
            tools_fakes.agent(repo, str(len(self.runs)), body["prompt"], runtime,
                              "vibekanban" if env.get("VK_WORKSPACE_ID") else "")
        self.workspaces[wid] = {"repo": body["repos"][0]["repo_id"]}
        status = os.environ.get("FAKE_VK_STATUS", "completed")
        self.processes[pid] = {"id": pid, "status": status, "exit_code": 0 if status == "completed" else 1}
        return {"workspace": {"id": wid, "branch": env["VK_WORKSPACE_BRANCH"]},
                "execution_process": self.processes[pid]}


@contextlib.contextmanager
def _env(name: str, value: str) -> Iterator[None]:
    before = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = before
