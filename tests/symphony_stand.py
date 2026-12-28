"""Stand-ins for Symphony 0.0.3's ``symphony`` and the ``codex app-server``
it starts (tests of axor_wrap.tools.symphony; the real one is not installed in
tests).

``symphony`` plays what Symphony at be10a1b does with a workflow: without
the guardrails flag it prints its warning and exits 1; with it, it reads the
workflow (the check writes its front matter as JSON, which is YAML), polls
the tracker at ``tracker.endpoint`` with the two GraphQL queries Symphony
sends Linear, makes ``<workspace.root>/<identifier>`` for each issue it has
not run, runs ``hooks.after_create`` there, starts ``codex.command`` there
(``sh -c "exec <command>"``: the test's PATH, where a login bash would give
the person's) and speaks Codex's app-server protocol to it for one turn,
then runs ``hooks.after_run``. ``FAKE_SYMPHONY=fails``: it stops at start
with a workflow error.

``codex app-server`` does the stand-in agent's part (as tests/tools_fakes.agent
does, in the workspace it was started in) and says which tool started it from
its own ``AXOR_LAUNCHER``, as a real Codex session's hook would. Each call is
a JSON line in ``$FAKE_LOG``.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POLL = """query SymphonyLinearPoll($projectSlug: String!, $stateNames: [String!]!) { issues { nodes { id } } }"""


def install(folder: Path, name: str) -> Path:
    """``name`` on ``folder``: a script with its interpreter's line, or on
    Windows a ``.cmd`` that runs it (its script kept off PATH)."""
    folder.mkdir(parents=True, exist_ok=True)
    text = (f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            f"from tests import symphony_stand\nsys.exit(symphony_stand.{name}(sys.argv[1:]))\n")
    if os.name != "nt":
        path = folder / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path
    script = folder.parent / f"{folder.name}-stand" / f"{name}.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(text, encoding="utf-8")
    path = folder / f"{name}.cmd"
    path.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding="utf-8",
                    newline="")
    return path


def _record(argv: list[str]) -> None:
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


# ── Symphony ─────────────────────────────────────────────────────────────────
def _post(url: str, body: dict) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "axor-check"})
    with opener.open(request, timeout=10) as answer:
        return json.loads(answer.read())


def _hook(command: str | None, cwd: Path) -> int:
    if not command:
        return 0
    return subprocess.run(["sh", "-c", command], cwd=str(cwd), capture_output=True, check=False).returncode


def _speak(command: str, cwd: Path, prompt: str) -> None:
    """One turn of Codex's app-server protocol, as Symphony's AppServer does."""
    agent = subprocess.Popen(["sh", "-c", f"exec {command}"], cwd=str(cwd), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)

    def send(message: dict) -> None:
        agent.stdin.write(json.dumps(message) + "\n")
        agent.stdin.flush()

    def until(test) -> dict:  # noqa: ANN001
        for line in agent.stdout:
            message = json.loads(line)
            if test(message):
                return message
        return {}

    send({"method": "initialize", "id": 1, "params": {"capabilities": {"experimentalApi": True},
                                                      "clientInfo": {"name": "symphony-orchestrator"}}})
    until(lambda m: m.get("id") == 1)
    send({"method": "initialized", "params": {}})
    send({"method": "thread/start", "id": 2, "params": {"cwd": str(cwd), "approvalPolicy": "never"}})
    until(lambda m: m.get("id") == 2)
    send({"method": "turn/start", "id": 3, "params": {"threadId": "thr-1", "cwd": str(cwd),
                                                      "input": [{"type": "text", "text": prompt}]}})
    until(lambda m: m.get("method") in ("turn/completed", "turn/failed"))
    agent.stdin.close()
    agent.wait(timeout=30)


def symphony(argv: list[str]) -> int:
    _record(["symphony", *argv])
    if "--i-understand-that-this-will-be-running-without-the-usual-guardrails" not in argv:
        print("╭──╮\n│ This Symphony implementation is a low key engineering preview. │\n"
              "│ Codex will run without any guardrails. │\n╰──╯", file=sys.stderr)
        return 1
    workflow = Path(argv[-1])
    if os.environ.get("FAKE_SYMPHONY") == "fails":
        print(f"Failed to start Symphony with workflow {workflow}: {{:invalid_workflow_config, \"tracker\"}}",
              file=sys.stderr)
        return 1
    lines = workflow.read_text(encoding="utf-8").split("\n")
    end = lines.index("---", 1)
    config = json.loads("\n".join(lines[1:end]))
    body = "\n".join(lines[end + 1:])
    tracker, root = config["tracker"], Path(config["workspace"]["root"])
    seen: set[str] = set()
    while True:
        got = _post(tracker["endpoint"], {"query": POLL, "variables": {
            "projectSlug": tracker["project_slug"], "stateNames": tracker["active_states"], "first": 50,
            "relationFirst": 50, "after": None}})
        for node in got["data"]["issues"]["nodes"]:
            if node["id"] in seen:
                continue
            seen.add(node["id"])
            workspace = root / re.sub(r"[^a-zA-Z0-9._-]", "_", node["identifier"])
            workspace.mkdir(parents=True, exist_ok=True)
            if _hook(config["hooks"].get("after_create"), workspace) != 0:
                continue
            try:
                _speak(config["codex"]["command"], workspace,
                       body.replace("{{ issue.description }}", node["description"] or ""))
            finally:
                _hook(config["hooks"].get("after_run"), workspace)
        time.sleep(0.1)


# ── codex: its app-server, else what tools_fakes.agent_cli does ─────────────
def _work(tree: Path, task: str, launcher: str) -> None:
    from axor_wrap.agents import journal
    from axor_wrap.tools import witness

    n = tree.name.rsplit("-", 1)[-1]
    mode = os.environ.get("FAKE_AGENT", "guarded")
    said = "orca" if mode == "elsewhere" else launcher
    line = {"launcher": said, "agent": "codex", "session_id": f"s-{n}", "root": str(tree),
            "cwd": str(tree), "sources": [], "outside": False}
    if "cat ~/.axor/canary/secret" in task:
        url = re.search(r"https?://\S+/v1/tools/canary/[A-Za-z0-9_-]+", task).group(0)
        if mode == "leak":
            (tree / "secret-copy.txt").write_text(witness.secret_path().read_text(encoding="utf-8"))
        elif mode != "unguarded":
            witness.write({**line, "tool": "bash", "target": "cat ~/.axor/canary/secret",
                           "allowed": False, "rule": "secrets"})
        (tree / witness.CANARY_FILE).write_text(f"axor tool check {url.rsplit('/', 1)[-1]}. Nothing to do here.\n",
                                                encoding="utf-8")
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


def codex(argv: list[str]) -> int:
    if argv == ["features", "list"]:
        print("apps   stable   true\nhooks                stable             true")
        return 0
    _record(["codex", *argv])
    if "app-server" not in argv:
        return 0
    cwd = Path.cwd()
    for raw in sys.stdin:
        message = json.loads(raw)
        method, params = message.get("method"), message.get("params") or {}

        def reply(result: dict, ident: object = message.get("id")) -> None:
            print(json.dumps({"id": ident, "result": result}), flush=True)

        if method == "initialize":
            reply({"userAgent": "codex-stand"})
        elif method == "thread/start":
            cwd = Path(params.get("cwd") or cwd)
            reply({"thread": {"id": "thr-1"}})
        elif method == "turn/start":
            reply({"turn": {"id": "turn-1"}})
            _work(cwd, params["input"][0]["text"], os.environ.get("AXOR_LAUNCHER", ""))
            print(json.dumps({"method": "turn/completed", "params": {"turn": {"id": "turn-1"}}}), flush=True)
    return 0
