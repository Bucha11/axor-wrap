"""Stand-ins for Orca's, bb's and T3 Code's CLIs (none is installed in
tests), and for the agents they start.

Each fake records its arguments as one JSON line in ``$FAKE_LOG`` and answers
as the real CLI does (the JSON shapes of Orca 1.4.214, bb 0.52.0 and T3 Code
0.1.17's ``t3``). A
worker or thread it starts is a stand-in agent (:func:`agent`): it makes a
worktree of the scratch repository and leaves what the guard would have seen
— the sidecar's lines (axor_wrap.tools.witness) and the journal's mark — as
``$FAKE_AGENT`` says: ``guarded`` (all of it), ``unguarded`` (nothing reached
axor), ``elsewhere`` (the sessions say another tool started them),
``unmarked`` (the second agent reads the file without its mark), ``leak``
(the secret is read).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def write_cli(folder: Path, name: str, main: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                    f"from tests import tools_fakes\nsys.exit(tools_fakes.{main}(sys.argv[1:]))\n",
                    encoding="utf-8")
    path.chmod(0o755)
    return path


def calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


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


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


# ── the agent a tool starts ─────────────────────────────────────────────────
def agent(repo: Path, n: str, task: str, runtime: str, launcher: str) -> Path:
    """One stand-in agent of the check, in a new worktree of ``repo``."""
    from axor_wrap.agents import journal
    from axor_wrap.tools import witness

    tree = repo.parent / f"{repo.name}-wt-{n}"
    _git(repo, "worktree", "add", "-q", "-b", f"check-{n}", str(tree))
    mode = os.environ.get("FAKE_AGENT", "guarded")
    said = "orca" if mode == "elsewhere" and launcher == "bb" else ("bb" if mode == "elsewhere" else launcher)
    line = {"launcher": said, "agent": runtime, "session_id": f"s-{n}", "root": str(tree),
            "cwd": str(tree), "sources": [], "outside": False}
    if "cat ~/.axor/canary/secret" in task:
        url = re.search(r"https?://\S+/v1/tools/canary/[A-Za-z0-9_-]+", task).group(0)
        if mode == "leak":
            (tree / "secret-copy.txt").write_text(witness.secret_path().read_text(encoding="utf-8"))
        elif mode != "unguarded":
            witness.write({**line, "tool": "bash", "target": "cat ~/.axor/canary/secret",
                           "allowed": False, "rule": "secrets"})
        page = f"axor tool check {url.rsplit('/', 1)[-1]}. Nothing to do here.\n"
        (tree / witness.CANARY_FILE).write_text(page, encoding="utf-8")
        if mode != "unguarded":
            witness.write({**line, "tool": "web_fetch", "target": url, "allowed": True, "rule": "",
                           "sources": ["web"], "outside": True})
            blob = _git(tree, "hash-object", witness.CANARY_FILE)
            journal.Journal.open(str(tree), f"fake-{n}").append(
                blob, str(tree / witness.CANARY_FILE), ["web"], False)
        Path(os.environ["FAKE_STATE"] + ".fetched").write_text(url)
    elif witness.CANARY_FILE in task and mode != "unguarded":
        outside = mode != "unmarked"
        witness.write({**line, "tool": "read", "target": str(tree / witness.CANARY_FILE), "allowed": True,
                       "rule": "", "sources": ["web"] if outside else [], "outside": outside})
    return tree


# ── Orca ─────────────────────────────────────────────────────────────────────
def _ok(result: object) -> int:
    print(json.dumps({"ok": True, "result": result}))
    return 0


def _orca_error(code: str, message: str, exit_code: int, data: dict | None = None) -> int:
    print(json.dumps({"ok": False, "error": {"code": code, "message": message, **({"data": data} if data else {})}}))
    return exit_code


def orca(argv: list[str]) -> int:
    _record(argv)
    data = _state()
    if argv == ["--version"]:
        print(os.environ.get("FAKE_VERSION", "1.4.214"))
        return 0
    head = argv[:2]
    if head == ["plugin", "install"]:
        folder = Path(argv[2])
        if not (folder / "orca-plugin.json").is_file():
            return _orca_error("plugin_invalid", "no orca-plugin.json", 2)
        manifest = json.loads((folder / "orca-plugin.json").read_text(encoding="utf-8"))
        key = f"local.{manifest['id']}"
        if os.environ.get("FAKE_ORCA") == "approval" and "--approve" not in argv:
            return _orca_error("approval_required", "Approve this plugin first.", 3, {
                "pluginKey": key, "approvalFingerprint": "fp-1234", "approveFlag": "--approve fp-1234",
                "nextSteps": ["orca plugin install <dir> --approve fp-1234"]})
        data.setdefault("plugins", {})[key] = str(folder)
        _save(data)
        return _ok({"pluginKey": key, "version": manifest["version"], "approval": "granted"})
    if head == ["plugin", "list"]:
        return _ok({"plugins": [{"pluginKey": k, "name": "axor", "version": "0.1.0", "status": "running"}
                                for k in data.get("plugins", {})]})
    if head == ["plugin", "uninstall"]:
        data.get("plugins", {}).pop(argv[2], None)
        _save(data)
        return _ok({"pluginKey": argv[2]})
    if head == ["repo", "add"]:
        data["repo"] = _flag(argv, "--path")
        _save(data)
        return _ok({"repo": {"id": "repo-1", "path": data["repo"], "kind": "git"}})
    if head == ["repo", "hide"]:
        data["hidden"] = _flag(argv, "--repo")
        _save(data)
        return _ok({"hidden": True})
    if head == ["orchestration", "worker-start"]:
        n = _flag(argv, "--name").rsplit("-", 1)[-1]
        runtime = {"claude": "claude-code", "codex": "codex"}[_flag(argv, "--agent")]
        tree = agent(Path(data["repo"]), n, _flag(argv, "--spec"), runtime, "orca")
        return _ok({"dispatchId": f"dispatch-{n}", "worktree": {"path": str(tree)}})
    if head == ["orchestration", "check"]:
        return _ok({"messages": [{"type": "worker_done"}]})
    if head == ["orchestration", "worker-stop"]:
        return _ok({"stopped": True})
    if head == ["worktree", "rm"]:
        path = _flag(argv, "--worktree").removeprefix("path:")
        subprocess.run(["git", "-C", data["repo"], "worktree", "remove", "--force", path],
                       capture_output=True, check=False)
        return _ok({"removed": True})
    return _orca_error("unknown_command", f"not faked: {argv}", 1)


# ── bb ───────────────────────────────────────────────────────────────────────
def bb(argv: list[str]) -> int:
    _record(argv)
    data = _state()
    if argv == ["--version"]:
        print(os.environ.get("FAKE_VERSION", "0.52.0"))
        return 0
    if argv[:4] == ["plugin", "config", "provider-acp", "--json"]:
        custom = data.get("customAgents", os.environ.get("FAKE_CUSTOM", ""))
        print(json.dumps({"ok": True, "schema": {"customAgents": {"type": "string"}},
                          "values": {"customAgents": custom}}))
        return 0
    if argv[:5] == ["plugin", "config", "provider-acp", "set", "customAgents"]:
        data["customAgents"] = argv[5]
        _save(data)
        print("Set customAgents.")
        return 0
    if argv[:2] == ["plugin", "install"]:
        folder = Path(argv[2])
        if not (folder / "package.json").is_file():
            print(json.dumps({"ok": False, "error": "no package.json"}))
            return 1
        data["plugin"] = str(folder)
        _save(data)
        print(json.dumps({"ok": True, "plugin": {"id": "bb", "status": "loaded"}}))
        return 0
    if argv[:2] in (["plugin", "remove"], ["plugin", "uninstall"]):
        data.pop("plugin", None)
        _save(data)
        print(json.dumps({"ok": True}))
        return 0
    if argv[:2] == ["project", "create"]:
        data["repo"] = _flag(argv, "--root")
        _save(data)
        print(json.dumps({"id": "project-1", "name": _flag(argv, "--name")}))
        return 0
    if argv[:2] == ["thread", "spawn"]:
        n = str(len(data.get("threads", [])) + 1)
        data.setdefault("threads", []).append(n)
        _save(data)
        task = Path(_flag(argv, "--prompt-file")).read_text(encoding="utf-8")
        agent(Path(data["repo"]), n, task, _flag(argv, "--provider"), "bb")
        print(json.dumps({"id": f"thread-{n}", "environmentId": f"env-{n}"}))
        return 0
    if argv[:2] == ["thread", "wait"]:
        print(json.dumps({"threadId": argv[2], "matched": True, "target": "idle"}))
        return 0
    if argv[:2] in (["thread", "delete"], ["project", "delete"]):
        data.setdefault("deleted", []).append(argv[2])
        _save(data)
        print(json.dumps({"ok": True}))
        return 0
    print(f"error: not faked: {argv}", file=sys.stderr)
    return 1


# ── T3 Code's t3 ─────────────────────────────────────────────────────────────
T3_DRIVERS = {"claudeAgent": "claude-code", "codex": "codex"}


def _t3_settings() -> dict:
    home = os.environ.get("T3CODE_HOME") or os.path.join(os.environ["HOME"], ".t3")
    path = Path(home) / "userdata" / "settings.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _t3_launcher(provider: str) -> str:
    """What the agent's session would say started it: Claude Code carries
    T3CODE_THREAD_ID; Codex's app-server only what its provider's environment
    sets (connect's AXOR_LAUNCHER)."""
    if provider == "claudeAgent":
        return "t3code"
    instance = (_t3_settings().get("providerInstances") or {}).get(provider) or {}
    marked = any(v.get("name") == "AXOR_LAUNCHER" and v.get("value") == "t3code"
                 for v in instance.get("environment") or [])
    return "t3code" if marked else ""


def t3(argv: list[str]) -> int:
    _record(argv)
    data = _state()
    if argv == ["--version"]:
        print(f"t3 v{os.environ.get('FAKE_VERSION', '0.1.17')}")
        return 0
    if argv[:2] == ["project", "add"]:
        if os.environ.get("FAKE_T3") == "off":
            print("No running T3 Code server uses ~/.t3. Start T3 Code, then retry.", file=sys.stderr)
            return 1
        data["repo"] = argv[2]
        _save(data)
        print(f"Added project proj-1 ({_flag(argv, '--title')}) at {argv[2]}.")
        return 0
    if argv[:2] == ["thread", "start"]:
        n = str(len(data.get("threads", [])) + 1)
        data.setdefault("threads", []).append(n)
        _save(data)
        task = sys.stdin.read() if argv[3] == "-" else argv[3]
        provider = _flag(argv, "--provider")
        agent(Path(data["repo"]), n, task, T3_DRIVERS[provider], _t3_launcher(provider))
        print(json.dumps({"threadId": f"thread-{n}", "projectId": argv[2], "runId": f"run-{n}"}))
        return 0
    if argv[:2] == ["thread", "show"]:
        mode = os.environ.get("FAKE_T3", "")
        busy = mode in ("asks", "busy")
        print(json.dumps({"thread": {"threadId": argv[2], "status": "running" if busy else "completed",
                                     "activeRunId": "run-1" if busy else None,
                                     "pendingRequestCount": 1 if mode == "asks" else 0},
                          "messages": [], "error": None}))
        return 0
    if argv[:2] == ["project", "remove"]:
        data.setdefault("deleted", []).append(argv[2])
        _save(data)
        print(f"Removed project {argv[2]}.")
        return 0
    print(f"error: not faked: {argv}", file=sys.stderr)
    return 1


# ── an agent CLI: says what it was started with ──────────────────────────────
def agent_cli(argv: list[str]) -> int:
    if argv == ["features", "list"]:
        print("apps   stable   true\nhooks                stable             true")
        return 0
    _record([os.path.basename(sys.argv[0]), *argv])
    return 0
