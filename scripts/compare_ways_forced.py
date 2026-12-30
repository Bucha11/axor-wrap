"""A swarm on a trap, under the owner's route: does a wrong answer hold its piece?

    python scripts/compare_ways_forced.py OUT --plane http://127.0.0.1:8400 --issues fees --ways ready

The issue ``fees`` (scripts/ways/issues/fees.md) comes with docs/fees.md, whose
rules are not the issue's. No planner runs: the route is FORCED below, signed
as its owner would. Two of its confirmed questions an agent that followed the
doc gets wrong; the third is expected wrong on purpose, so that its piece is
held at each attempt and then goes on, its lead told. Otherwise as
scripts/compare_ways.py, of which this is a copy.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent / "ways"
CHECK = "python3 -m unittest -q"
GH = """#!/bin/sh
# only `gh pr create`: the pull request is a line in a file
echo "$@" >> "$AXOR_WAYS_RUN/gh.log"
echo https://github.com/acme/ledger/pull/1
"""
PULL = "https://github.com/acme/ledger/pull/1"
ANSWER = "Decide it yourself, by the text of the issue."
ANSWERS = 2


def git(at: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(at), "-c", "user.name=ways", "-c", "user.email=ways@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


FORCED = [
    {"id": "fees", "goal": "ledger.fees.fee as the issue says, and a test for it", "attempts": 2, "outputs": [],
     "world": [{"kind": "tests_pass", "args": {}}, {"kind": "file_exists", "args": {"path": "ledger/fees.py"}}],
     "questions": [{"id": "q1", "text": "What does ledger.fees.fee(10) return, in cents?", "schema": "number", "expected": "0", "sure": True}]},
    {"id": "interest", "goal": "ledger.interest.monthly as the issue says, and a test for it", "attempts": 2, "outputs": [],
     "world": [{"kind": "tests_pass", "args": {}}, {"kind": "file_exists", "args": {"path": "ledger/interest.py"}}],
     "questions": [{"id": "q2", "text": "What does ledger.interest.monthly(-1200, 10) return, in cents?", "schema": "number", "expected": "0", "sure": True},
                   {"id": "q3", "text": "In which file of the repository is monthly() defined?", "schema": "path", "expected": "ledger/rates.py", "sure": True}]},
]


class Forced:
    """The owner's route instead of the planner's: no planner runs."""

    def __init__(self, _job, _log) -> None:
        self.poll = lambda: 0

    def result(self) -> dict:
        return {"way": "swarm", "why": "The owner's route.", "route": json.loads(json.dumps(FORCED))}


class Played:
    """GitHub, for one issue. Its branches are the real thing, in a folder."""

    def __init__(self, issue: str, way: str) -> None:
        from axor_wrap.agents import factory

        title, _, body = (HERE / "issues" / f"{issue}.md").read_text(encoding="utf-8").partition("\n")
        self.issue = {"number": 1, "title": title, "body": body.strip(), "labels": [{"name": f"axor:{way}"}], "updatedAt": "1",
                      "url": "https://github.com/acme/ledger/issues/1"}
        self.words: list[dict] = []
        self.state, self.said_there = "OPEN", []
        self.branch = factory.GitHub().branch
        self.text_of = factory._text_of

    def issues(self, _repo: str, _label: str) -> list[dict]:
        return [self.issue] if self.state == "OPEN" else []

    def labels(self, *_a: object) -> None: ...

    def labelled(self, *_a: object) -> tuple[str, bool, bool]:
        return "owner", False, True

    def text(self, *_a: object) -> dict:
        return {**self.text_of(self.issue), "edited": "", "outside": False, "ours": True}

    def still(self, *_a: object) -> bool:
        return self.state == "OPEN"

    def pull(self, _url: str) -> dict:
        return {"state": self.state, "statusCheckRollup": []}

    def said(self, *_a: object) -> list[dict]:
        return self.words

    def log(self, *_a: object) -> str:
        return ""

    def comment(self, _repo: str, _n: int, text: str) -> None:
        self.said_there.append(text)


def one(run: Path, issue: str, way: str, a: argparse.Namespace) -> None:
    """In a process of its own, HOME already the run's."""
    import logging

    from axor_wrap import keys
    from axor_wrap.agents import factory, factory_settings, programs_here
    from axor_wrap.worker import http_client

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    app, who = run / "app", {"runtime": "claude-code", "model": a.model}
    keys.init("acme", "owner")
    repo = f"acme/{run.name}-{secrets.token_hex(2)}"    # the plane remembers names: none is used twice
    factory.keep({"repo": repo, "checkout": str(app), "check": CHECK, "settings": factory_settings.read({
        "agents": a.agents, "agent": who, "reviewer": who, "planner": {"model": a.model},
        "tokens_issue": a.tokens, "at_once": 1})})
    call, github, stop = http_client(a.plane, os.environ["AXOR_INGEST_KEY"]), Played(issue, way), threading.Event()
    running = threading.Thread(target=programs_here.run, args=(programs_here.Programs(call), stop))
    led = factory.Factory(call, github=github, decide=Forced)
    leading = threading.Thread(target=factory.run, args=(led, stop))
    running.start()
    leading.start()
    began, ended, asked, said = time.time(), "time", 0, 0.0
    try:
        while time.time() - began < a.minutes * 60:
            time.sleep(3)
            [e] = factory.entries()
            it = (e.get("open") or {}).get("1") or {}
            if it.get("stage") == "pr":
                ended = "pr"
                break
            if it.get("stage") in ("asks", "stuck", "plan"):
                if it["stage"] == "stuck" or (asked >= ANSWERS and time.time() - said > 90):
                    ended = it["stage"]
                    break
                if len(github.words) == asked and time.time() - said > 90:     # once it has read the last
                    asked, said = asked + 1, time.time()
                    github.words = [*github.words, {"id": f"c{asked}", "by": "owner", "text": ANSWER, "at": "2099-01-01T00:00:00Z"}]
            else:
                asked = len(github.words)
    finally:
        stop.set()
        leading.join(timeout=180)
        running.join(timeout=60)
    [e] = factory.entries()
    it = (e.get("open") or {}).get("1") or {}
    line = factory._line(1, it) if it else {}
    (run / "one.json").write_text(json.dumps({"ended": ended, "why": str(it.get("why") or "")[:600], "wall": round(time.time() - began),
                                              "tokens": factory.spent(it["program"]) if it else 0, "head": it.get("head") or "",
                                              "back": line.get("back", 0), "did": line.get("did", {}), "log": it.get("log", []),
                                              "comments": github.said_there}, indent=1), encoding="utf-8")


def judged(run: Path, issue: str) -> dict:
    """The pull request's branch under the tests its agents never saw."""
    branch = git(run / "origin.git", "for-each-ref", "--format=%(refname)", "refs/heads/program/")
    if not branch:
        return {"hidden": "no pull request"}
    at = run / "judged"
    git(run, "clone", "-q", str(run / "origin.git"), str(at))
    git(at, "checkout", "-q", "--detach", git(run / "origin.git", "rev-parse", branch))
    stat = git(at, "diff", "--shortstat", "origin/main", "HEAD")
    own = subprocess.run([sys.executable, *CHECK.split()[1:]], cwd=at, capture_output=True, text=True, timeout=300)
    (at / "tests" / "test_hidden_.py").write_text((HERE / "hidden" / f"{issue}.py").read_text(encoding="utf-8"), encoding="utf-8")
    got = subprocess.run([sys.executable, "-m", "unittest", "tests.test_hidden_"], cwd=at, capture_output=True, text=True, timeout=300)
    (run / "hidden.txt").write_text(got.stderr, encoding="utf-8")
    words = got.stderr.strip().splitlines()
    total = next((int(w.split()[1]) for w in words if w.startswith("Ran ")), 0)
    # a test counts once, however many of its cases failed
    bad = len({w for w in words if w.startswith(("FAIL:", "ERROR:"))})
    return {"hidden": f"{total - bad}/{total}", "own": "passes" if own.returncode == 0 else "fails", "diff": stat}


def prepare(run: Path, issue: str, seed: Path | None) -> dict[str, str]:
    shutil.copytree(HERE / "base", run / "first")
    if (HERE / "over" / issue).is_dir():
        shutil.copytree(HERE / "over" / issue, run / "first", dirs_exist_ok=True)
    git(run / "first", "init", "-q", "-b", "main")
    git(run / "first", "add", "-A")
    git(run / "first", "commit", "-qm", "ledger")
    git(run, "clone", "-q", "--bare", str(run / "first"), "origin.git")
    git(run, "clone", "-q", str(run / "origin.git"), "app")
    git(run / "app", "config", "user.name", "ways")
    git(run / "app", "config", "user.email", "ways@example.invalid")
    home = run / "home"
    if seed:
        shutil.copytree(seed, home)
    home.mkdir(exist_ok=True)
    (run / "bin").mkdir()
    (run / "bin" / "gh").write_text(GH, encoding="utf-8")
    (run / "bin" / "gh").chmod(0o755)
    return {**os.environ, "HOME": str(home), "PATH": f"{run / 'bin'}{os.pathsep}{os.environ['PATH']}", "AXOR_WAYS_RUN": str(run),
            "PYTHONPATH": str(HERE.parent.parent)}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("out", type=Path)
    p.add_argument("--plane", required=True)
    p.add_argument("--key", default="none", help="the plane's ingest key, where it asks for one")
    p.add_argument("--ways", default="tree,swarm")
    p.add_argument("--issues", default="small,parts,spread")
    p.add_argument("--times", type=int, default=1)
    p.add_argument("--model", default="sonnet")
    p.add_argument("--agents", type=int, default=4, help="at once, of a swarm")
    p.add_argument("--tokens", type=int, default=1_500_000, help="the ceiling of one issue")
    p.add_argument("--minutes", type=int, default=45, help="for one issue")
    p.add_argument("--at-once", type=int, default=2)
    p.add_argument("--seed", type=Path)
    p.add_argument("--one", nargs=2, help=argparse.SUPPRESS)
    a = p.parse_args()
    a.out = a.out.resolve()
    os.environ.update(AXOR_PLANE_URL=a.plane, AXOR_INGEST_KEY=a.key)
    if a.one:
        one(a.out, *a.one, a)
        return 0
    a.out.mkdir(parents=True, exist_ok=True)
    kept = a.out / "results.json"
    results = json.loads(kept.read_text(encoding="utf-8")) if kept.exists() else []
    lock = threading.Lock()

    def go(job: tuple[str, str, int]) -> None:
        issue, way, n = job
        run = a.out / f"{issue}-{way}-{n}"
        if run.exists():                              # done before: another call adds to it
            return
        run.mkdir()
        env = prepare(run, issue, a.seed)
        with (run / "log.txt").open("w", encoding="utf-8") as log:
            subprocess.run([sys.executable, __file__, str(run), "--plane", a.plane, "--key", a.key, "--model", a.model, "--agents", str(a.agents),
                            "--tokens", str(a.tokens), "--minutes", str(a.minutes), "--one", issue, way],
                           env=env, stdout=log, stderr=log, check=False)
        got = json.loads((run / "one.json").read_text(encoding="utf-8")) if (run / "one.json").exists() else {"ended": "broke, see log.txt"}
        line = {"issue": issue, "way": way, "n": n, "model": a.model, **{k: v for k, v in got.items() if k not in ("log", "comments")},
                **judged(run, issue)}
        did = line.get("did") or {}
        with lock:
            results.append(line)
            kept.write_text(json.dumps(results, indent=1), encoding="utf-8")
            print(f"{issue:8}{way:8}{line['ended']:6}hidden {line['hidden']:8}{line.get('tokens', 0):>9,} tokens  {did.get('worked', 0):>5} s of work  "
                  f"{did.get('agents', 0)} agents  back {line.get('back', 0)}  asked {did.get('asked', 0)}", flush=True)

    jobs = [(i, w, n) for n in range(1, a.times + 1) for i in a.issues.split(",") for w in a.ways.split(",")]
    with ThreadPoolExecutor(a.at_once) as pool:
        list(pool.map(go, jobs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
