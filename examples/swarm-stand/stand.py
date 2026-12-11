"""A live swarm stand on one machine, with scripted agents and no real model.

Every part runs as its own process, started through ``axor-wrap swarm …``
exactly as on real machines:

  plane       the Control Plane backend (../axor-control-plane): the relay
  controller  the reconcile loop
  signer      the client's signer, holding the federation key
  gate1       the merge gate on a bare git repo (pytest, a deck, post-merge)
  h1, h2      hosts; each starts its lanes' Claude Code on the machine's sign-in
  agents      fake_agent.py behind a `claude` on PATH, one process per attempt,
              roles by slot; each turn's usage goes in its transcript

The timeline, relative to launch (all of it in summary.md at the end):

  +0      launch; agents start, write their turns' usage, open PRs
  +~10s   answers/1 deletes a test: refused as tests_weakened
  +~10s   safety/0 crashes: its slot respawns as #2
  +~25s   answers/2 hangs: its host stops it as idle, the slot respawns as #2
  +45s    pause lane safety; +60s resume it
  any     agents answer the gate's probes between steps (the hung one does not)
  later   spend passes usd_per_hour: no new spawns, every host pauses its
          agents, spend stops growing; one budget entry in the inbox
  end-40  host h2 is killed: its agents' leashes end them with it
  end-30  stop lane answers: h1's agents confirmed, h2's stay unknown

    .venv/bin/python examples/swarm-stand/stand.py [--duration 180] [--ui]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRAP = HERE.parents[1]
PY = sys.executable
CLI = str(Path(PY).parent / "axor-wrap")
SWARM = "stand"
ROLES = {"answers/1": "weakener", "answers/2": "hang", "safety/0": "crash"}

APP = '''def add(a, b):
    return a + b
'''
TESTS = '''from app import add


def test_one():
    assert add(1, 2) == 3


def test_two():
    assert add(-1, 1) == 0
'''
DECK = '''import pathlib
print(len(list(pathlib.Path("flags").glob("*.flag"))))
'''


class Stand:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.dir: Path = args.dir.resolve()
        self.procs: dict[str, subprocess.Popen] = {}
        self.t0 = 0.0
        self.timeline: list[str] = []
        self.budget_at: int | None = None       # total cents when the budget ran out
        self.orphans: int | None = None         # h2's agents alive after h2 died
        self.plane = f"http://127.0.0.1:{args.plane_port}"
        self.env = {**os.environ, "AXOR_PLANE_URL": self.plane, "AXOR_INGEST_KEY": "stand",
                    "PYTHONUNBUFFERED": "1"}

    # ── plumbing ──────────────────────────────────────────────────────────
    def log(self, text: str) -> None:
        at = f"+{int(time.time() - self.t0):>3}s" if self.t0 else "  prep"
        line = f"{at}  {text}"
        print(line, flush=True)
        self.timeline.append(line)

    def start(self, name: str, argv: list[str], *, cwd: Path | None = None,
              env: dict | None = None) -> None:
        out = open(self.dir / "logs" / f"{name}.log", "ab")  # noqa: SIM115 - lives with the process
        self.procs[name] = subprocess.Popen(argv, cwd=cwd, env=env or self.env, stdout=out,
                                            stderr=subprocess.STDOUT, start_new_session=True)

    def cli(self, *args: str) -> str:
        return subprocess.run([CLI, "swarm", *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def wait_http(self, url: str, timeout: float = 90) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                urllib.request.urlopen(url, timeout=2).close()  # noqa: S310 - localhost
                return
            except Exception:  # noqa: BLE001 - not up yet
                time.sleep(0.5)
        raise SystemExit(f"{url} did not come up — see {self.dir}/logs")

    def get(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.plane}{path}", timeout=10) as r:  # noqa: S310
            return json.loads(r.read())

    def command(self, doc: dict, why: str) -> None:
        path = self.dir / f"cmd-{len(self.timeline)}.json"
        path.write_text(json.dumps(doc))
        signed = self.dir / f"cmd-{len(self.timeline)}.signed.json"
        signed.write_text(self.cli("sign", str(path), "--as", "command", "--key",
                                   str(self.dir / "keys" / "operator")))
        self.cli("command", str(signed), "--swarm", SWARM)
        self.log(f"operator: {why}")

    # ── setup ─────────────────────────────────────────────────────────────
    def prepare(self) -> None:
        if self.dir.exists():
            shutil.rmtree(self.dir)
        for d in ("logs", "keys"):
            (self.dir / d).mkdir(parents=True)
        self.keys = {n: self.cli("keygen", "--out", str(self.dir / "keys" / n))
                     for n in ("operator", "federation", "gate", "h1", "h2")}
        origin = self.dir / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        seed = self.dir / "seed"
        (seed / "tests").mkdir(parents=True)
        (seed / "flags").mkdir()
        (seed / "app.py").write_text(APP)
        (seed / "tests" / "test_app.py").write_text(TESTS)
        (seed / "deck.py").write_text(DECK)
        (seed / "flags" / ".keep").write_text("")
        (seed / "conftest.py").write_text("import sys, pathlib\n"
                                          "sys.path.insert(0, str(pathlib.Path(__file__).parent))\n")
        git = ["git", "-c", "user.name=stand", "-c", "user.email=stand@stand"]
        subprocess.run([*git, "init", "-q", "-b", "main"], cwd=seed, check=True)
        subprocess.run([*git, "add", "-A"], cwd=seed, check=True)
        subprocess.run([*git, "commit", "-qm", "seed"], cwd=seed, check=True)
        subprocess.run([*git, "push", "-q", str(origin), "main"], cwd=seed, check=True)
        self.origin = origin
        spec = {
            "swarm": SWARM, "version": 1, "template": {"name": "fake-agent", "version": "v1"},
            "lanes": [{"name": "answers", "replicas": 4, "agent": "claude-code",
                       "model": "claude-opus-5-5"},
                      {"name": "safety", "replicas": 1, "agent": "claude-code",
                       "model": "claude-opus-5-5"}],
            "pools": [{"name": "stand", "hosts": ["h1", "h2"], "slots_per_host": 4}],
            "gate_pool": ["gate1"], "gate_key": self.keys["gate"],
            "host_keys": {"h1": self.keys["h1"], "h2": self.keys["h2"]},
            "usd_total": self.args.usd_total, "usd_per_hour": self.args.usd_per_hour,
            "open_prs_per_agent": 2, "lease_ttl": 20, "offline_grace": 120,
        }
        (self.dir / "spec.json").write_text(json.dumps(spec, indent=2))
        self.signed = self.dir / "spec.signed.json"
        self.signed.write_text(self.cli("sign", str(self.dir / "spec.json"), "--key",
                                        str(self.dir / "keys" / "operator")))
        self.log(f"keys, repo and spec ready in {self.dir}")

    def boot(self) -> None:
        cp = self.args.control_plane.resolve()
        self.start("plane", [str(cp / ".venv" / "bin" / "python"), "-m", "uvicorn",
                             "axor_backend.main:app", "--factory", "--host", "127.0.0.1",
                             "--port", str(self.args.plane_port)], cwd=cp,
                   env={**self.env, "AXOR_DATABASE_URL":
                        f"sqlite+aiosqlite:///{self.dir / 'plane.db'}",
                        "AXOR_ALLOW_UNSIGNED": "1"})
        self.wait_http(f"{self.plane}/v1/auth/status")
        self.log(f"plane {self.plane} is up")
        # the hosts' machine: Claude signed in (its folder), and a `claude`
        # that is the scripted agent
        home, bin_dir = self.dir / "home", self.dir / "bin"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        bin_dir.mkdir(exist_ok=True)
        claude = bin_dir / "claude"
        claude.write_text(f"#!/bin/sh\nexec {PY} {HERE / 'fake_agent.py'} {self.dir}\n")
        claude.chmod(0o755)
        op, fed = ["--operator", self.keys["operator"]], self.keys["federation"]
        common = ["--period", "1"]
        self.start("controller", [CLI, "swarm", "controller", *op, "--swarm", SWARM, *common])
        self.start("signer", [CLI, "swarm", "signer", *op, "--key",
                              str(self.dir / "keys" / "federation"), "--spec", str(self.signed),
                              *common])
        self.start("gate1", [CLI, "swarm", "gate", *op, "--name", "gate1", "--key",
                             str(self.dir / "keys" / "gate"), "--federation", fed,
                             "--spec", str(self.signed), "--repo", str(self.origin),
                             "--tests", f"{PY} -m pytest -q tests", "--deck", f"{PY} deck.py",
                             "--post-merge", f"{PY} -m pytest -q tests",
                             "--dir", str(self.dir / "gate1"), *common])
        for h in ("h1", "h2"):
            self.start(h, [CLI, "swarm", "host", *op, "--name", h, "--key",
                           str(self.dir / "keys" / h), "--federation", fed,
                           "--spec", str(self.signed), "--dir", str(self.dir / h),
                           "--idle", "15", *common],
                       env={**self.env, "HOME": str(home),
                            "PATH": f"{bin_dir}{os.pathsep}{self.env.get('PATH', '')}",
                            "STAND_ORIGIN": str(self.origin), "STAND_ROLES": json.dumps(ROLES)})
        time.sleep(3)
        self.cli("launch", str(self.signed))
        self.t0 = time.time()
        self.log(f"launched swarm '{SWARM}' v1: answers x4, safety x1 on h1, h2; "
                 f"budget {self.args.usd_per_hour}c/hour, {self.args.usd_total}c in all")

    # ── the run ───────────────────────────────────────────────────────────
    def run(self) -> None:
        end = self.args.duration
        steps = [
            (45, lambda: self.command({"command": "pause", "selector": {"lane": "safety"}},
                                      "pause lane safety")),
            (60, lambda: self.command({"command": "resume", "selector": {"lane": "safety"}},
                                      "resume lane safety")),
            (end - 40, self.kill_h2),
            (end - 30, lambda: self.command({"command": "stop", "selector": {"lane": "answers"}},
                                            "stop lane answers")),
        ]
        seen: dict[str, int] = {}
        budget_said = False
        while (now := time.time() - self.t0) < end:
            while steps and now >= steps[0][0]:
                steps.pop(0)[1]()
            state = (self.get(f"/v1/swarms/{SWARM}").get("state") or {})
            for slot, s in sorted((state.get("slots") or {}).items()):
                if s.get("attempt", 0) > seen.get(slot, 0):
                    if seen.get(slot):
                        self.log(f"slot {slot} respawned as #{s['attempt']} on {s.get('host')}")
                    seen[slot] = s["attempt"]
            if (state.get("spend") or {}).get("budget_out") and not budget_said:
                budget_said = True
                self.budget_at = int(state["spend"]["usd_cents_total"])
                self.log(f"budget out at {state['spend']['usd_cents_last_hour']}c in the last "
                         "hour: no new spawns, agents paused")
            time.sleep(2)

    def _agents_of(self, host: str) -> list[int]:
        """Pids of fake agents working under that host's directory."""
        out = []
        for pid in subprocess.run(["pgrep", "-f", f"fake_agent.py {self.dir}"],
                                  capture_output=True, text=True).stdout.split():
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
            if cwd.startswith(str(self.dir / host) + "/"):
                out.append(int(pid))
        return out

    def kill_h2(self) -> None:
        before = self._agents_of("h2")
        p = self.procs["h2"]
        os.kill(p.pid, signal.SIGKILL)           # the host alone: no cleanup of its own
        time.sleep(4)
        left = self._agents_of("h2")
        self.orphans = len(left)
        self.log(f"host h2 killed: {len(before)} agent(s) ran under it, "
                 f"{len(left)} still running 4s later")

    # ── the result ────────────────────────────────────────────────────────
    def summary(self) -> str:
        time.sleep(4)
        state = self.get(f"/v1/swarms/{SWARM}").get("state") or {}
        log = subprocess.run(["git", "--git-dir", str(self.origin), "log", "--format=%s",
                              "main"], capture_output=True, text=True).stdout.splitlines()
        merges = [m for m in log if m != "seed"]
        inbox = state.get("inbox") or []
        kinds: dict[str, int] = {}
        for e in inbox:
            kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        turns = sum(len(p.read_text().splitlines())
                    for p in self.dir.glob("h?/*/session.jsonl"))
        lines = [
            f"# Swarm stand — {time.strftime('%Y-%m-%d %H:%M')}",
            "",
            "## Timeline", "", "```", *self.timeline, "```", "",
            "## What it came to", "",
            f"- main: {len(merges)} merged commits from agents",
            f"- model turns the agents wrote (their transcripts): {turns}",
            f"- spend: {json.dumps(state.get('spend'))}",
            f"- stop: {json.dumps((state.get('commands') or {}).get('stop'))}",
            "- slots: " + ", ".join(f"{k} #{v['attempt']}{'' if v['live'] else ' (ended)'}"
                                     f" on {v.get('host')}"
                                     for k, v in sorted((state.get('slots') or {}).items())),
            f"- inbox by kind: {json.dumps(kinds)}",
            f"- spend at budget out / at the end: {self.budget_at}c / "
            f"{(state.get('spend') or {}).get('usd_cents_total')}c",
            "- probes asked / unanswered: " + ", ".join(
                f"{lane} {v['probes']['asked']}/{v['probes']['unanswered']}"
                for lane, v in sorted((state.get("lanes") or {}).items()) if v.get("probes")),
            f"- h2's agents still running after it was killed: {self.orphans}",
            "", "## Inbox (last 25)", "",
        ]
        for e in inbox[-25:]:
            rest = {k: v for k, v in e.items() if k not in ("kind", "ts")}
            lines.append(f"- `{e['kind']}` {json.dumps(rest)[:300]}")
        lines += ["", f"Logs: {self.dir}/logs, agents' logs: {self.dir}/h1, {self.dir}/h2", ""]
        text = "\n".join(lines)
        (self.dir / "summary.md").write_text(text)
        return text

    def screenshot(self) -> None:
        fe = self.args.control_plane.resolve() / "frontend"
        self.start("ui", ["npx", "vite", "--port", "5173", "--strictPort"], cwd=fe)
        self.wait_http("http://127.0.0.1:5173/", timeout=120)
        script = f"""
const {{ chromium }} = require('playwright');
(async () => {{
  const b = await chromium.launch();
  const p = await b.newPage({{ viewport: {{ width: 1280, height: 1600 }}, deviceScaleFactor: 2 }});
  await p.addInitScript(() => localStorage.setItem('axor-app', JSON.stringify({{state: {{connection: {{mode: 'adapter', tools: [], testBench: false}}, lastRunId: null, apiToken: '', signingKeyId: ''}}, version: 0}})));
  await p.goto('http://127.0.0.1:5173/#/swarms/{SWARM}');
  await p.waitForSelector('text=Inbox', {{ timeout: 30000 }});
  await p.waitForTimeout(1500);
  await p.screenshot({{ path: '{self.dir / "swarm-page.png"}', fullPage: true }});
  await b.close();
}})();
"""
        (self.dir / "shot.js").write_text(script)
        subprocess.run(["node", str(self.dir / "shot.js")], check=True, timeout=120)
        self.log(f"screenshot: {self.dir / 'swarm-page.png'}")

    def stop_all(self) -> None:
        for p in self.procs.values():
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        # the agents run in their own sessions: find them by the stand's dir
        subprocess.run(["pkill", "-f", f"fake_agent.py {self.dir}"], check=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--dir", type=Path, default=WRAP / ".swarm-stand")
    ap.add_argument("--control-plane", type=Path, default=WRAP.parent / "axor-control-plane")
    ap.add_argument("--duration", type=int, default=180)
    ap.add_argument("--plane-port", type=int, default=8400)
    ap.add_argument("--usd-per-hour", type=int, default=400, help="cents; each call costs 6")
    ap.add_argument("--usd-total", type=int, default=5000, help="cents")
    ap.add_argument("--ui", action="store_true", help="screenshot the swarm page at the end")
    ap.add_argument("--keep", action="store_true", help="leave everything running at the end")
    args = ap.parse_args()
    stand = Stand(args)
    try:
        stand.prepare()
        stand.boot()
        stand.run()
        if args.ui:
            stand.screenshot()
        print("\n" + stand.summary())
    finally:
        if not args.keep:
            stand.stop_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
