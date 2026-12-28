"""Stand-ins for Gnomish's and Legion's CLIs (tests of axor_wrap.tools): each
plays the commands axor calls as the tool's own code says they answer, from a
plan the test writes, and notes every call."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

GNOMISH = r'''#!{python}
import json, os, subprocess, sys, time, tempfile
from pathlib import Path

plan_path = Path(os.environ["GNOMISH_STAND"])
plan = json.loads(plan_path.read_text())
state_path = plan_path.with_suffix(".state")
state = json.loads(state_path.read_text()) if state_path.exists() else {{"runs": 0, "status": {{}}, "tokens": {{}}}}
argv = sys.argv[1:]
with open(plan_path.with_suffix(".calls"), "a") as f:
    f.write(json.dumps(argv) + "\n")
opts = dict(a[2:].split("=", 1) for a in argv if a.startswith("--") and "=" in a)

def save():
    state_path.write_text(json.dumps(state))

def git(d, *args, env=None, input=None):
    return subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, input=input,
                          env={{**os.environ, **(env or {{}})}}, check=True).stdout.strip()

if argv[:1] == ["--version"]:
    print("gnomish " + plan.get("version", "0.2.0")); sys.exit(0)
if argv[:1] == ["doctor"]:
    print("doctor: " + ("ok" if plan.get("doctor", 0) == 0 else "docker is not running")); sys.exit(plan.get("doctor", 0))
if argv[:1] == ["boxes"]:
    sys.exit(0)
task = next((a for a in argv[1:] if not a.startswith("--")), "")
if argv[:1] == ["status"]:
    print(json.dumps(state["status"].get(task) or {{"version": 1}})); sys.exit(0)
if argv[:1] == ["usage"]:
    n = state["tokens"].get(task, 0)
    print(json.dumps({{"version": 1, "taskId": task, "rows": [], "totals": {{"byRole": {{"implement": {{"opus": {{
        "input": n, "output": 10, "cacheCreation": 5, "cacheRead": 99999}}}}}}, "cost": 0, "rounds": 1}}}})); sys.exit(0)
assert argv[0] == "run", argv
d = opts["dir"]
task = opts.get("resume") or opts["task-id"]
if "resume" not in opts:
    assert opts.get("mode") == "git" and "task-file" in opts, argv
    git(d, "update-ref", f"refs/heads/gnomish/{{task}}", opts.get("base") or git(d, "rev-parse", "HEAD"))
step = plan["runs"][state["runs"]]
state["runs"] += 1
state["tokens"][task] = state["tokens"].get(task, 0) + 1000
state["status"][task] = step.get("status") or {{"version": 1}}
save()
if step.get("child"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    Path(step["child"]).write_text(str(child.pid))
if step.get("sleep"):
    time.sleep(step["sleep"])
files = step.get("files") or {{}}
if files or step.get("drop"):
    tip = git(d, "rev-parse", f"refs/heads/gnomish/{{task}}")
    with tempfile.TemporaryDirectory() as tmp:
        idx = {{"GIT_INDEX_FILE": os.path.join(tmp, "i")}}
        git(d, "read-tree", tip, env=idx)
        for p, text in {{**files, ".gnomish-task/state.json": "{{}}"}}.items():
            blob = git(d, "hash-object", "-w", "--stdin", input=text)
            git(d, "update-index", "--add", "--cacheinfo", f"100644,{{blob}},{{p}}", env=idx)
        for p in step.get("drop") or []:
            git(d, "update-index", "--force-remove", p, env=idx)
        tree = git(d, "write-tree", env=idx)
    who = {{"GIT_AUTHOR_NAME": "g", "GIT_AUTHOR_EMAIL": "g@g", "GIT_COMMITTER_NAME": "g", "GIT_COMMITTER_EMAIL": "g@g"}}
    new = git(d, "commit-tree", tree, "-p", tip, "-m", "stage", env=who)
    git(d, "update-ref", f"refs/heads/gnomish/{{task}}", new)
if step.get("say"):
    print(step["say"])
sys.exit(step.get("exit", 0))
'''

LEGION = r'''#!{python}
import json, os, shutil, sys
from pathlib import Path

plan_path = Path(os.environ["LEGION_STAND"])
plan = json.loads(plan_path.read_text())
argv = sys.argv[1:]
with open(plan_path.with_suffix(".calls"), "a") as f:
    f.write(json.dumps([os.getcwd(), *argv]) + "\n")
here = Path.cwd() / ".legion"
if argv[0] == "launch":
    spec = json.loads(Path(argv[1]).read_text())
    if "--dry-run" in argv:
        print(json.dumps({{"swarm": spec["name"]}})); sys.exit(0)
    here.mkdir(exist_ok=True)
    (here / "state.json").write_text(json.dumps({{"swarm": spec["name"], "polls": 0}}))
    print(f"launched {{spec['name']}}"); sys.exit(plan.get("launch", 0))
state = json.loads((here / "state.json").read_text())
if argv[0] == "status":
    state["polls"] += 1
    (here / "state.json").write_text(json.dumps(state))
    busy = state["polls"] <= plan.get("busy", 0)
    print(json.dumps({{"swarm": state["swarm"], "verdict": {{"level": "ok", "reasons": []}},
                      "status": {{"types": {{"agent": {{"agents_by_state": {{"running": 1}} if busy else {{"done": 1}}}}}},
                                 "success": not busy and plan.get("reward", 1) > 0}}}}))
    sys.exit(0)
if argv[0] == "stop":
    if "--delete" in argv:
        run = here / f"{{state['swarm']}}-20261228"
        trial = run / "trials" / "t1"
        (trial / "artifacts").mkdir(parents=True, exist_ok=True)
        if plan.get("app"):
            shutil.copytree(plan["app"], trial / "artifacts" / "app", dirs_exist_ok=True)
        (trial / "result.json").write_text("{{}}")
        (run / "run.json").write_text("{{}}")
    sys.exit(0)
if argv[0] == "results":
    run = Path(argv[1])
    print(json.dumps({{"outcome": "done", "root": str(run), "agents": [{{"name": "agent-1", "outcome": "done", "reward": plan.get("reward", 1),
        "trials": [{{"reward": plan.get("reward", 1), "outcome": "done", "result_path": str(run / "trials" / "t1" / "result.json"),
                     "tokens": {{"input": 300, "output": 20, "cache_read": 5000, "cache_write": 7}}}}]}}]}}))
    sys.exit(0)
sys.exit(2)
'''


def install(bin_: Path, name: str) -> Path:
    """The stand-in on ``bin_``: a script with its interpreter's line, or on
    Windows a ``.cmd`` that runs it (its script kept off PATH, where no other
    lookup finds it), as a CLI installed there is found by PATHEXT."""
    bin_.mkdir(parents=True, exist_ok=True)
    text = {"gnomish": GNOMISH, "legion": LEGION}[name].format(python=sys.executable)
    if os.name != "nt":
        exe = bin_ / name
        exe.write_text(text)
        exe.chmod(0o755)
        return exe
    script = bin_.parent / f"{bin_.name}-stand" / f"{name}.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(text, encoding="utf-8")
    exe = bin_ / f"{name}.cmd"
    exe.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding="utf-8", newline="")
    return exe


def calls(plan: Path) -> list[list[str]]:
    f = plan.with_suffix(".calls")
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def git(repo: Path | str, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def gnomish_home(home: Path, repo: Path, image: str = "gnomish-box:1", bindings: str = "container") -> Path:
    project = home / "projects" / "app" / "project.yaml"
    project.parent.mkdir(parents=True, exist_ok=True)
    project.write_text(f"# the app\nclones:\n  main: {repo}\nfactory:\n  sandbox:\n    image: {image}\n"
                       f"    env-passthrough:\n      - GH_TOKEN\n  bindings:\n    default: {bindings}\n")
    return project


def plan(path: Path, **said) -> Path:
    path.write_text(json.dumps(said))
    for suffix in (".state", ".calls"):
        path.with_suffix(suffix).unlink(missing_ok=True)
    return path
