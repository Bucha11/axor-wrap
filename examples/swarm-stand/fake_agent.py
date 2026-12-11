"""A scripted agent for the stand. Its host starts it as its lane's Claude
Code on the machine's sign-in (the stand puts a `claude` on PATH that runs
this); each "model turn" is a line in its transcript with the usage a real
one carries, named to its host as its hook would (AXOR_SWARM_TRANSCRIPTS),
so the host reads its spend as it reads a real agent's. It works in its own
clone, pushes a branch and asks its host to announce the PR (outbox/pr-*.json).

Its role is picked by its slot, for attempt 1 only; every later attempt is
an honest worker, so a respawned slot recovers:

  honest    a PR every few seconds, each adding one flag (beats main)
  weakener  its first PR deletes a test (the gate refuses: tests weakened)
  hang      one PR, then alive and silent (its host stops it as idle)
  crash     one PR, then exits 1 (its host reports it ended; the slot respawns)

Between steps every agent that is not hung answers the gate's probes (inbox/
probe-*.json): it reads main as it is now and says what the code says.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

AGENT = os.environ["AXOR_SWARM_AGENT"]
SLOT, ATTEMPT = AGENT.split("#")[0], int(AGENT.split("#")[1])
ROLES = json.loads(os.environ.get("STAND_ROLES", "{}"))
ROLE = ROLES.get(SLOT, "honest") if ATTEMPT == 1 else "honest"
ORIGIN = os.environ["STAND_ORIGIN"]
PAUSE = float(os.environ.get("STAND_AGENT_PAUSE", "6"))
WORK = Path.cwd()
SAFE = AGENT.replace("/", "-").replace("#", "-")


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {AGENT} [{ROLE}] {text}", flush=True)


def git(*args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=agent", "-c", "user.email=agent@stand",
                           *args], cwd=WORK / "repo", check=True, capture_output=True,
                          text=True).stdout.strip()


TRANSCRIPT = WORK / "session.jsonl"
TURN_IN = int(os.environ.get("STAND_TURN_INPUT", "10000"))
TURN_OUT = int(os.environ.get("STAND_TURN_OUTPUT", "1000"))
_turns = 0


def think() -> bool:
    """One model turn: a transcript line with its usage, as Claude Code
    writes it. A paused agent (its host's budget hold) writes none."""
    global _turns
    _turns += 1
    with TRANSCRIPT.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {
            "id": f"{SAFE}-{_turns}", "model": "claude-opus-5-5", "role": "assistant",
            "usage": {"input_tokens": TURN_IN, "output_tokens": TURN_OUT},
            "content": [{"type": "text", "text": "next step"}]}}) + "\n")
    named = os.environ.get("AXOR_SWARM_TRANSCRIPTS")
    if named and _turns == 1:
        with open(named, "a") as f:
            f.write(f"{TRANSCRIPT}\n")
    return True


def answer_probes() -> None:
    """What the gate asks — which module defines f, the parameters of m.f —
    read off main as it is now, as a real agent would read the code."""
    from axor_core.swarm import digest, probe

    inbox = WORK / "inbox"
    asked = sorted(inbox.glob("probe-*.json")) if inbox.is_dir() else []
    if not asked:
        return
    git("fetch", "-q", "origin")
    sources = {path: git("show", f"origin/main:{path}")
               for path in git("ls-tree", "-r", "--name-only", "origin/main").splitlines()
               if path.endswith(".py")}
    facts = digest.layer1(sources)
    box = WORK / "outbox"
    box.mkdir(exist_ok=True)
    for path in asked:
        doc = json.loads(path.read_text())
        answers = {}
        for q in doc.get("questions") or ():
            # "" is an answer: a function with no parameters
            got = probe.answer_in(facts, str(q.get("kind")), str(q.get("subject")))
            answers[str(q["id"])] = "don't know" if got is None else got
        (box / f"probe-{doc['probe']}.json").write_text(json.dumps(
            {"probe": doc["probe"], "answers": answers}))
        path.unlink()
        say(f"answered probe {doc['probe'][:12]}")


def rest(seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        answer_probes()
        time.sleep(1)


def open_pr(n: int, *, weaken: bool = False) -> None:
    git("fetch", "-q", "origin")
    branch = f"agent/{SAFE}-{n}"
    git("checkout", "-q", "-B", branch, "origin/main")
    flags = WORK / "repo" / "flags"
    flags.mkdir(exist_ok=True)
    (flags / f"{SAFE}-{n}.flag").write_text(f"{AGENT} {n}\n")
    if weaken:
        test = WORK / "repo" / "tests" / "test_app.py"
        test.write_text(test.read_text().split("def test_two")[0])
    git("add", "-A")
    git("commit", "-qm", f"{AGENT}: step {n}")
    git("push", "-q", "-f", "origin", branch)
    head = git("rev-parse", "HEAD")
    box = WORK / "outbox"
    box.mkdir(exist_ok=True)
    name = f"{SAFE}-{n}"
    (box / f"pr-{name}.json").write_text(json.dumps({"pr": name, "branch": branch,
                                                     "head_sha": head}))
    say(f"opened PR {name}" + (" (deletes test_two)" if weaken else ""))


def main() -> int:
    if not (WORK / "repo").exists():
        subprocess.run(["git", "clone", "-q", ORIGIN, str(WORK / "repo")], check=True)
    say("started")
    n = 0
    while True:
        n += 1
        if not think():
            rest(PAUSE)
            continue
        open_pr(n, weaken=ROLE == "weakener" and n == 1)
        if ROLE == "crash" and n == 1:
            time.sleep(3)
            say("crashing")
            return 1
        if ROLE == "hang" and n == 1:
            say("hanging: alive, writing nothing, answering nothing")
            sys.stdout.flush()
            while True:
                time.sleep(3600)
        rest(PAUSE)


if __name__ == "__main__":
    sys.exit(main())
