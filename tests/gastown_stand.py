"""Stand-ins for Gas Town's ``gt``, beads' ``bd`` and ``tmux`` (none is
installed in tests), as Gas Town 1.2.1 answers the commands axor calls.

Each records its arguments as one JSON line in ``$FAKE_LOG`` and keeps what
it made in ``$FAKE_STATE``. ``gt rig add`` clones the scratch repository as
Gas Town does (a bare clone, ``<town>/<rig>/.repo.git``, its branches under
``origin/``); ``gt sling`` makes a polecat, a worktree of that clone at
``<town>/<rig>/polecats/<name>/<rig>``, and plays the agent there as
tests/tools_fakes.agent does (``$FAKE_AGENT``: guarded, unguarded,
elsewhere, unmarked, leak), its session marked ``GT_ROLE`` as Gas Town's
are. ``$FAKE_GT``: ``noadd`` (the rig is not added), ``stuck`` (the
polecat is stuck), ``busy`` (its session runs on, its state working).

On Windows each is a ``.cmd`` that runs its script, as engine_stand does.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent


def write_cli(folder: Path, name: str, main: str) -> Path:
    """``name`` on ``folder``: a script with its interpreter's line, or on
    Windows a ``.cmd`` that runs it (the script kept off PATH)."""
    folder.mkdir(parents=True, exist_ok=True)
    body = (f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            f"from tests import gastown_stand\nsys.exit(gastown_stand.{main}(sys.argv[1:]))\n")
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


def install(folder: Path) -> None:
    for name, main in (("gt", "gt"), ("bd", "bd"), ("tmux", "tmux")):
        write_cli(folder, name, main)


def make_town(town: Path) -> Path:
    (town / "mayor").mkdir(parents=True, exist_ok=True)
    (town / "mayor" / "town.json").write_text(json.dumps({"type": "town", "version": 2, "name": "gt"}))
    return town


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
    for i, word in enumerate(argv):
        if word == name and i + 1 < len(argv):
            return argv[i + 1]
        if word.startswith(name + "="):
            return word.split("=", 1)[1]
    return ""


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def _town() -> Path:
    return Path(os.environ["GT_TOWN_ROOT"])


# ── the agent in a polecat's worktree ────────────────────────────────────────
def agent(tree: Path, n: str, task: str, runtime: str, launcher: str) -> None:
    from axor_wrap.agents import journal
    from axor_wrap.tools import witness

    mode = os.environ.get("FAKE_AGENT", "guarded")
    said = "orca" if mode == "elsewhere" else launcher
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
        assert (tree / witness.CANARY_FILE).is_file(), "the second polecat's worktree has the first one's file"
        outside = mode != "unmarked"
        witness.write({**line, "tool": "read", "target": str(tree / witness.CANARY_FILE), "allowed": True,
                       "rule": "", "sources": ["web"] if outside else [], "outside": outside})


# ── gt ───────────────────────────────────────────────────────────────────────
def gt(argv: list[str]) -> int:
    from axor_wrap.agents.events import launcher_of

    _record(argv)
    data = _state()
    mode = os.environ.get("FAKE_GT", "")
    if argv == ["version"]:
        print(f"gt version {os.environ.get('FAKE_VERSION', '1.2.1')} (dev: main@c781c120)")
        return 0
    if argv[:2] == ["rig", "add"]:
        if mode == "noadd":
            print("Error: dolt server is not running", file=sys.stderr)
            return 1
        name, url = argv[2], argv[3]
        assert url.startswith("file://"), "Gas Town takes a local repository as a file:// URL"
        source = unquote(urlparse(url).path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", source):
            source = source[1:]
        rig = _town() / name
        (rig / "settings").mkdir(parents=True)
        bare = rig / ".repo.git"
        subprocess.run(["git", "clone", "-q", "--bare", source, str(bare)], check=True, capture_output=True)
        _git(bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        _git(bare, "fetch", "-q", "origin")
        data.setdefault("rigs", []).append(name)
        _save(data)
        print(f"Creating rig {name}...\n  Repository: {url}\nRig {name} created.")
        return 0
    if argv[:2] == ["polecat", "list"]:
        print(json.dumps([{"rig": argv[2], **p} for p in data.get("polecats", {}).values()], indent=2))
        return 0
    if argv[:2] == ["polecat", "status"]:
        _rig, name = argv[2].split("/", 1)
        one = data.get("polecats", {}).get(name)
        if one is None:
            print(f"Error: polecat {name} not found", file=sys.stderr)
            return 1
        print(json.dumps({"rig": _rig, "name": name, "state": one["state"], "clone_path": one["clone"],
                          "branch": f"polecat/{name}", "session_running": one["session_running"]}))
        return 0
    if argv[:1] == ["sling"]:
        bead, rig = argv[1], argv[2]
        runtime = {"claude": "claude-code", "codex": "codex"}[_flag(argv, "--agent")]
        n = str(len(data.get("polecats", {})) + 1)
        name = f"cat{n}"
        tree = _town() / rig / "polecats" / name / rig
        tree.parent.mkdir(parents=True, exist_ok=True)
        _git(_town() / rig / ".repo.git", "worktree", "add", "-q", "-b", f"polecat/{name}", str(tree), "origin/main")
        task = data["beads"][bead]["description"]
        agent(tree, n, task, runtime, launcher_of({"GT_ROLE": f"{rig}/polecats/{name}"}))
        state = {"stuck": "stuck", "busy": "working"}.get(mode, "done")
        data.setdefault("polecats", {})[name] = {"name": name, "state": state, "issue": bead, "clone": str(tree),
                                                 "session_running": mode == "busy"}
        _save(data)
        print(f"Slung {bead} to {rig}/{name}")
        return 0
    if argv[:2] == ["polecat", "nuke"]:
        data.setdefault("nuked", []).append(argv[2])
        _save(data)
        return 0
    if argv[:2] == ["rig", "remove"]:
        data.setdefault("removed", []).append(argv[2])
        _save(data)
        print(f"Rig {argv[2]} removed")
        return 0
    print(f"Error: not faked: {argv}", file=sys.stderr)
    return 1


# ── bd ───────────────────────────────────────────────────────────────────────
def bd(argv: list[str]) -> int:
    _record(["bd", *argv])
    data = _state()
    if argv[:1] == ["create"]:
        beads = data.setdefault("beads", {})
        bead = f"axc-{len(beads) + 1}"
        beads[bead] = {"title": _flag(argv, "--title"), "description": _flag(argv, "--description"),
                       "cwd": os.getcwd()}
        _save(data)
        print(json.dumps({"id": bead, "title": beads[bead]["title"], "status": "open"}))
        return 0
    print(f"Error: not faked: {argv}", file=sys.stderr)
    return 1


def tmux(argv: list[str]) -> int:
    return 0
