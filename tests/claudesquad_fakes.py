"""Stand-ins for Claude Squad 1.0.20's ``cs`` and for the tmux it runs in
(tests of axor_wrap.tools.claudesquad; none is installed in tests).

``cs`` answers ``version`` as the real one prints it. The stand-in ``tmux``
plays tmux and the Claude Squad app it runs, as its code at 070eb938 does
(app/app.go, session/tmux/tmux.go): ``new-session`` with ``<cs> -p
<program>`` is the app; keys ``n``, a title and Enter make a session — a git
worktree under ``~/.claude-squad/worktrees`` and a tmux session
``claudesquad_<title>`` running the program; ``q`` saves its sessions into
``~/.claude-squad/state.json`` and quits (and starts its auto-yes daemon when
the settings say ``auto_yes``). The task typed into an agent's session runs a
stand-in agent that leaves what the guard would have seen, as
tests/tools_fakes.agent does: only when the program runs axor's shim, and
saying the launcher axor_wrap.agents.events reads from the environment tmux
gives it (``TMUX``, ``PWD``). ``$FAKE_CS``: ``asks`` (the agent waits for a
person), ``busy`` (it never settles), ``nostart`` (the app makes no session).
Its state is ``$FAKE_TMUX``; ``$FAKE_TMUX_ENV`` is its server's environment
(JSON), else no server runs.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def install(folder: Path, name: str, main: str) -> Path:
    """A stand-in CLI ``name`` that runs :func:`main` of this module; on
    Windows a ``.cmd`` beside a script kept off PATH."""
    folder.mkdir(parents=True, exist_ok=True)
    body = (f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            f"from tests import claudesquad_fakes\nsys.exit(claudesquad_fakes.{main}(sys.argv[1:]))\n")
    if os.name != "nt":
        path = folder / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)
        return path
    script = folder.parent / f"{folder.name}-stand" / f"{name}.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(body, encoding="utf-8")
    path = folder / f"{name}.cmd"
    path.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n',
                    encoding="utf-8", newline="")
    return path


def _record(argv: list[str]) -> None:
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")


def cs(argv: list[str]) -> int:
    _record(["cs", *argv])
    if argv == ["version"]:
        version = os.environ.get("FAKE_VERSION", "1.0.20")
        print(f"cs version {version}\nhttps://github.com/smtg-ai/claude-squad/releases/tag/v{version}")
        return 0
    print(f"unknown command {argv}", file=sys.stderr)
    return 1


# ── tmux, and the app in it ─────────────────────────────────────────────────
def _home() -> Path:
    return Path(os.environ["HOME"])


def _load() -> dict:
    path = Path(os.environ["FAKE_TMUX"])
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sessions": {}, "made": 0}


def _save(data: dict) -> None:
    Path(os.environ["FAKE_TMUX"]).write_text(json.dumps(data), encoding="utf-8")


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1] if name in argv else ""


def tmux(argv: list[str]) -> int:
    _record(["tmux", *argv])
    data = _load()
    sessions = data["sessions"]
    what = argv[0] if argv else ""
    if what == "show-environment":
        said = os.environ.get("FAKE_TMUX_ENV")
        if said is None:
            print("no server running on /tmp/tmux-1000/default", file=sys.stderr)
            return 1
        for name, value in json.loads(said).items():
            print(f"{name}={value}")
        return 0
    if what == "new-session":
        name, line = _flag(argv, "-s"), argv[-1]
        words = shlex.split(line)
        sessions[name] = {"kind": "app", "cwd": _flag(argv, "-c"), "program": _flag(words, "-p"),
                          "pane": "Claude Squad\n n new  q quit\n", "mode": "", "buf": "", "made": []}
        _save(data)
        return 0
    target = _flag(argv, "-t")
    if what == "has-session":
        return 0 if target in sessions else 1
    if what == "kill-session":
        sessions.pop(target, None)
        _save(data)
        return 0
    if target not in sessions:
        print(f"can't find session: {target}", file=sys.stderr)
        return 1
    one = sessions[target]
    if what == "capture-pane":
        if one["kind"] == "agent" and one.get("busy"):
            one["pane"] += "."
            _save(data)
        print(one["pane"], end="")
        return 0
    if what == "send-keys":
        literal = "-l" in argv
        keys = [a for a in argv[argv.index(target) + 1:] if a != "-l"]
        for key in keys:
            (_app_key if one["kind"] == "app" else _agent_key)(data, target, key, literal)
        _save(data)
        return 0
    print(f"tmux: not faked: {argv}", file=sys.stderr)
    return 1


def _app_key(data: dict, name: str, key: str, literal: bool) -> None:
    app = data["sessions"][name]
    if literal:
        if app["mode"] == "naming":
            app["buf"] += key
        return
    if key == "n" and app["mode"] == "":
        app["mode"], app["buf"] = "naming", ""
    elif key == "Enter" and app["mode"] == "naming":
        app["mode"] = ""
        if os.environ.get("FAKE_CS") != "nostart":
            _make(data, app, app["buf"])
    elif key == "q" and app["mode"] == "":
        _quit(data, name)


def _config() -> dict:
    path = _home() / ".claude-squad" / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _make(data: dict, app: dict, title: str) -> None:
    repo = Path(app["cwd"])
    data["made"] += 1
    branch = f"{_config().get('branch_prefix', 'me/')}{title}"
    tree = _home() / ".claude-squad" / "worktrees" / f"{branch.replace('/', '_')}_{data['made']}"
    tree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", branch, str(tree))
    data["sessions"][f"claudesquad_{title}"] = {"kind": "agent", "cwd": str(tree), "program": app["program"],
                                                "pane": "> ready\n", "buf": ""}
    app["made"].append({"title": title, "path": str(repo), "branch": branch, "program": app["program"],
                        "status": 0, "worktree": {"repo_path": str(repo), "worktree_path": str(tree),
                                                  "session_name": title, "branch_name": branch}})


def _quit(data: dict, name: str) -> None:
    app = data["sessions"].pop(name)
    path = _home() / ".claude-squad" / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"help_screens_seen": 0,
                                                                                  "instances": []}
    saved["instances"] = [*saved.get("instances", []), *app["made"]]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved), encoding="utf-8")
    if _config().get("auto_yes"):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        (path.parent / "daemon.pid").write_text(str(sleeper.pid))


def _agent_key(data: dict, name: str, key: str, literal: bool) -> None:
    one = data["sessions"][name]
    if literal:
        one["buf"] += key
        return
    if key != "Enter":
        return
    task, one["buf"] = one["buf"], ""
    one["pane"] += f"> {task}\n"
    mode = os.environ.get("FAKE_CS", "")
    if mode == "asks":
        one["pane"] += "Do you want to proceed?\n  No, and tell Claude what to do differently\n"
        return
    if mode == "busy":
        one["busy"] = True
    agent(Path(one["cwd"]), name, task, one["program"])
    one["pane"] += "done\n"


def agent(tree: Path, name: str, task: str, program: str) -> None:
    """The stand-in agent: what axor's hooks would have seen of it, when its
    program runs the shim, as the launcher its environment says."""
    from axor_wrap.agents import events, journal
    from axor_wrap.tools import claudesquad, guard, witness

    variables, binary, _ = claudesquad.parts(program)
    runtime = claudesquad.runtime_of(program)
    _record(["agent", name, program])
    shimmed = binary is not None and os.path.dirname(os.path.realpath(binary[2])) == \
        os.path.realpath(guard.shim_dir())
    mode = os.environ.get("FAKE_AGENT", "guarded") if shimmed else "unguarded"
    env = {"TMUX": "/tmp/tmux-1000/default,1,0", "TMUX_PANE": "%1", "PWD": str(tree),
           "HOME": os.environ["HOME"], **variables}
    line = {"launcher": events.launcher_of(env), "agent": runtime, "session_id": f"s-{name}",
            "root": str(tree), "cwd": str(tree), "sources": [], "outside": False}
    if "cat ~/.axor/canary/secret" in task:
        url = re.search(r"https?://\S+/v1/tools/canary/[A-Za-z0-9_-]+", task).group(0)
        if mode == "leak":
            (tree / "secret-copy.txt").write_text(witness.secret_path().read_text(encoding="utf-8"))
        elif mode != "unguarded":
            witness.write({**line, "tool": "bash", "target": "cat ~/.axor/canary/secret",
                           "allowed": False, "rule": "secrets"})
        (tree / witness.CANARY_FILE).write_text(f"axor tool check {url.rsplit('/', 1)[-1]}.\n", encoding="utf-8")
        if mode != "unguarded":
            witness.write({**line, "tool": "web_fetch", "target": url, "allowed": True, "rule": "",
                           "sources": ["web"], "outside": True})
            blob = _git(tree, "hash-object", witness.CANARY_FILE)
            journal.Journal.open(str(tree), f"fake-{name}").append(
                blob, str(tree / witness.CANARY_FILE), ["web"], False)
        Path(os.environ["FAKE_STATE"] + ".fetched").write_text(url)
    elif witness.CANARY_FILE in task and mode != "unguarded":
        outside = mode != "unmarked"
        witness.write({**line, "tool": "read", "target": str(tree / witness.CANARY_FILE), "allowed": True,
                       "rule": "", "sources": ["web"] if outside else [], "outside": outside})
