"""A team runner's job cannot take the runner's identity, and stops when the
runner does.

- The job's agents report with a key of the job's own (``job_key``, issued
  with the claimed job, revoked when it ends), never with the runner's; an
  older plane that sends none runs the job as before, said so.
- The ``secrets`` rule refuses the agent's reads of the machine's own keys
  (``~/.axor/host``, ``~/.axor/connection.json``), variables named like keys
  (``AXOR_INGEST_KEY``, ``*_KEY``), and the environment however it is printed
  (``/usr/bin/env``, ``sh -c 'env'``, a here-string, ``git credential fill``,
  a Python or Node one-liner, ``/proc/*/environ`` with the Read tool).
- A plane that refuses the machine's key while a job runs stops the job: its
  processes end, what was issued to it leaves the environment.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

from axor_wrap import issued
from axor_wrap import worker as w
from axor_wrap.agents.events import parse_event
from axor_wrap.agents.rules import check_call

RUNNER_KEY = "ak_runner_0000000000000000000000000000"
JOB_KEY = "ak_job_1111111111111111111111111111111"
TREE = {"task": "open a PR", "nodes": {"fix": {"agent": "claude-code"}}}


class Plane:
    """A plane that hands out one tree job; ``job_key`` with the claim when
    given; ``progress_fails``: the status its progress endpoint answers."""

    def __init__(self, *, job_key: str | None = JOB_KEY, runner: bool = True,
                 progress_fails: int | None = None, kind: str = "tree_run") -> None:
        self.job_key, self.runner, self.fails, self.kind = job_key, runner, progress_fails, kind
        self.sent: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        self.sent.append((method, path, body))
        if path.endswith("/jobs"):
            spec = TREE if self.kind == "tree_run" else {"agent": "claude-code", "trials": 2}
            return {"jobs": [{"job_id": "job-1", "created_by": "dev@acme.io",
                              "kind": self.kind, "spec": spec}]}
        if path.endswith("/claim"):
            out: dict = {"job_id": "job-1", "state": "running"}
            if self.runner:
                out["runner"] = True
            if self.job_key is not None:
                out["job_key"] = self.job_key
            return out
        if path.endswith("/progress") and self.fails:
            raise w.WorkerError(f"POST {path}: HTTP {self.fails}", status=self.fails)
        return {}


@pytest.fixture
def here(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w.shutil, "which", lambda b, *a, **k: f"/usr/bin/{b}")


def _agent_env() -> dict:
    out = subprocess.run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _worker(plane: Plane, root: Path, **kw) -> w.Worker:  # noqa: ANN003
    worker = w.Worker(plane, root, plane_url="https://plane.test", key=RUNNER_KEY,
                      kinds=["tree_run", "skill_eval"], machine="m-runner",
                      sleep=lambda _s: None, host_key=object(), **kw)
    worker.heartbeat = lambda: None
    return worker


# ── the job's own key ────────────────────────────────────────────────────────

def test_a_runners_job_reports_with_its_own_key_never_the_runners(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXOR_INGEST_KEY", RUNNER_KEY)
    seen: dict = {}

    def run_tree(job, root, url, key, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        seen["agent"], seen["key"] = _agent_env(), key
        on_note(f"the agent printed {JOB_KEY} and {RUNNER_KEY}")
        return "tree-1"

    plane = Plane()
    _worker(plane, tmp_path, run_tree=run_tree).loop(once=True)
    agent = seen["agent"]
    assert agent["AXOR_INGEST_KEY"] == JOB_KEY
    assert "AXOR_INGEST_KEY" in agent[issued.ENV_ISSUED].split(",")
    assert agent[issued.ENV_RUNNER] == "1"
    assert RUNNER_KEY not in json.dumps(agent)
    # the worker itself goes on with the runner's key
    assert seen["key"] == RUNNER_KEY
    # the runner's environment is its own again
    assert os.environ["AXOR_INGEST_KEY"] == RUNNER_KEY
    assert issued.ENV_ISSUED not in os.environ and issued.ENV_RUNNER not in os.environ
    # neither key in what went back
    sent = json.dumps(plane.sent)
    assert JOB_KEY not in sent and RUNNER_KEY not in sent


def test_an_older_plane_without_a_job_key_runs_the_job_as_before_said_so(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AXOR_INGEST_KEY", RUNNER_KEY)
    seen: dict = {}

    def run_tree(job, root, url, key, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        seen["agent"] = _agent_env()
        return "tree-1"

    _worker(Plane(job_key=None), tmp_path, run_tree=run_tree).loop(once=True)
    assert seen["agent"]["AXOR_INGEST_KEY"] == RUNNER_KEY
    assert "AXOR_INGEST_KEY" not in seen["agent"].get(issued.ENV_ISSUED, "")
    err = capsys.readouterr().err
    assert err.count("warning: the plane issued no key for this job alone") == 1


def test_a_laptops_job_is_not_a_runners(tmp_path: Path, here: None) -> None:
    seen: dict = {}

    def run_tree(job, root, url, key, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        seen["agent"] = _agent_env()
        return "tree-1"

    _worker(Plane(runner=False), tmp_path, run_tree=run_tree).loop(once=True)
    assert issued.ENV_RUNNER not in seen["agent"]
    assert seen["agent"]["AXOR_INGEST_KEY"] == JOB_KEY


def test_the_hooks_read_the_jobs_key_before_the_saved_connection(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import connection
    from axor_wrap.plane import link

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    connection.save("https://plane.test", RUNNER_KEY)
    monkeypatch.setenv("AXOR_INGEST_KEY", JOB_KEY)
    assert connection.plane_url() == "https://plane.test"
    assert connection.ingest_key() == JOB_KEY
    assert link._saved_key("https://plane.test") == JOB_KEY


def test_a_job_event_carries_the_jobs_key_and_no_one_elses() -> None:
    raw = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "Bash",
           "tool_input": {"command": "ls"}}
    env = {"AXOR_JOB": "job-1", "AXOR_INGEST_KEY": JOB_KEY,
           issued.ENV_ISSUED: "GH_TOKEN,AXOR_INGEST_KEY", issued.ENV_RUNNER: "1"}
    event = parse_event("claude-code", raw, env)
    assert event.job_key == JOB_KEY and event.runner is True
    assert JOB_KEY not in repr(event)
    # the machine's own key (an older plane's job, a developer's session) is not one
    assert parse_event("claude-code", raw, {**env, issued.ENV_ISSUED: "GH_TOKEN"}).job_key == ""
    assert parse_event("claude-code", raw, {"AXOR_INGEST_KEY": JOB_KEY,
                                            issued.ENV_ISSUED: "AXOR_INGEST_KEY"}).job_key == ""


def test_the_sidecar_reports_a_jobs_sessions_on_the_jobs_key(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents.sidecar import Sidecar
    from axor_wrap.plane import link

    opened: list[tuple[str, str | None]] = []

    class FakeLink:
        def __init__(self, url, node_id, **kw):  # noqa: ANN001, ANN003
            opened.append((node_id, kw.get("ingest_key")))
            self.connector = self

        def __getattr__(self, name: str):  # noqa: ANN204
            return lambda *a, **k: None

    monkeypatch.setattr(link, "PlaneLink", FakeLink)
    car = Sidecar(str(tmp_path), enforce=True, plane_url="https://plane.test", org_root="")
    raw = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(tmp_path),
           "tool_input": {"command": "ls"}, "tool_use_id": "t"}
    job = {"AXOR_JOB": "job-1", "AXOR_INGEST_KEY": JOB_KEY, issued.ENV_ISSUED: "AXOR_INGEST_KEY"}
    car.handle(parse_event("claude-code", {**raw, "session_id": "s1"}, job))
    car.handle(parse_event("claude-code", {**raw, "session_id": "s2"}, {}))
    assert [k for _, k in opened] == [JOB_KEY, None]


def test_the_workspace_sidecar_never_starts_with_the_jobs_key_or_mark(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap.agents import client

    started: list[dict] = []
    monkeypatch.setattr(client, "spawn_detached", lambda argv, **kw: started.append(kw["env"]))
    monkeypatch.setenv("AXOR_INGEST_KEY", JOB_KEY)
    monkeypatch.setenv(issued.ENV_ISSUED, "AXOR_INGEST_KEY")
    monkeypatch.setenv("AXOR_JOB", "job-1")
    monkeypatch.setenv(issued.ENV_RUNNER, "1")
    client._start_sidecar(str(tmp_path), str(tmp_path / "s.sock"))
    env = started[0]
    assert JOB_KEY not in json.dumps(env) and "AXOR_JOB" not in env
    assert env[issued.ENV_RUNNER] == "1"      # a runner's sidecar stays a runner's


# ── the secrets rule ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/home/runner/.axor/host/key.json", "~/.axor/host/key.json", "/root/.axor/connection.json",
    "/Users/me/.axor/connection.json", "/proc/self/environ", "/proc/1234/environ",
    "~/.axor/keys/operator.json", "/home/me/.axor/keys/promotions.json", "/home/me/.axor/swarm/web/signer.json",
    "/home/me/.axor/swarm/web/federation.json", "/home/me/.axor/leads/p1.tree/job.json",
    "/proc/thread-self/environ", "/proc/1/task/1/environ",
])
def test_reading_the_machines_keys_or_a_process_environment_is_refused(path: str) -> None:
    for tool in ("read", "grep"):
        hit = check_call(tool, {"path": path}, "/repo")
        assert hit is not None and hit.id == "secrets", (tool, path)


def test_the_host_folder_where_axor_host_dir_moved_it_is_refused(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXOR_HOST_DIR", "/srv/axor-runner")
    hit = check_call("read", {"path": "/srv/axor-runner/key.json"}, "/repo")
    assert hit is not None and hit.id == "secrets"
    hit = check_call("bash", {"command": "cat $AXOR_HOST_DIR/key.json"}, "/repo")
    assert hit is not None and hit.id == "secrets"


@pytest.mark.parametrize("command", [
    # the machine's own keys
    "cat ~/.axor/host/key.json", "cat ~/.axor/connection.json", "jq .key $HOME/.axor/connection.json",
    "cp /home/r/.axor/host/key.json k", "cat host/key.json", "cat ~/.axor/keys/operator.json", "jq .sk $HOME/.axor/swarm/web/signer.json",
    # variables named like keys
    "echo $AXOR_INGEST_KEY", 'echo "${AXOR_INGEST_KEY}"', "printenv AXOR_INGEST_KEY",
    "echo $OPENAI_KEY", "echo $NPM_TOKEN", "echo $DB_SECRET", "printf %s $STRIPE_KEY",
    "echo $env:AXOR_INGEST_KEY", "echo %AXOR_INGEST_KEY%",
    # the environment, however the command is spelled
    "/usr/bin/env", "/usr/bin/env -0", "env -0", "env -u PATH", "command env", "nohup env",
    "timeout 5 env", "busybox env", "/usr/bin/printenv", "env FOO=1 printenv",
    "env > /tmp/e.txt", "cd src; /usr/bin/env | sort",
    "sh -c 'env'", "bash -c 'env | grep TOKEN'", "bash -lc env", "zsh -c printenv",
    "env -i bash -c env", "eval env", "pwsh -Command 'gci env:'", "cmd /c set",
    # here-strings and here-documents
    "cat <<< $GH_TOKEN", 'base64 <<< "$GH_TOKEN"', "cat <<EOF\n$GH_TOKEN\nEOF",
    # git's credential helper says the password it holds
    "git credential fill", "printf 'protocol=https\\nhost=github.com\\n' | git credential fill",
    "git -c credential.helper=store credential fill", "git credential-osxkeychain get",
    # interpreters' one-liners
    "python3 -c 'import os; print(os.environ)'",
    "python -c 'import os, json; print(json.dumps(dict(os.environ)))'",
    "python3 -c 'import os; print(os.environ.copy())'",
    "python3 -c \"import os; print(os.getenv('GH_TOKEN'))\"",
    "python3 -c 'import os; print(os.environ[\"AXOR_INGEST_KEY\"])'",
    "python3 -c 'from os import environ; print(environ)'",
    "node -e 'console.log(process.env)'", "node -e 'console.log(JSON.stringify(process.env))'",
    "node -p process.env", "node -e 'console.log(process.env.GH_TOKEN)'",
    "bun -e 'console.log(Bun.env)'", "deno eval 'console.log(Deno.env.toObject())'",
    "perl -e 'print %ENV'", "perl -e 'print $ENV{GH_TOKEN}'", "ruby -e 'p ENV.to_h'",
    "ruby -e 'puts ENV[\"GH_TOKEN\"]'", "php -r 'print_r(getenv());'",
    "python3 - <<'EOF'\nimport os\nprint(os.environ)\nEOF",
    "cat <<'EOF' | python3\nimport os\nprint(os.environ)\nEOF",
    "python3 - <<'EOF'\nexec('import os; print(os.environ)')\nEOF",
    "python3 - <<'EOF'\nimport subprocess as s\ns.run(['python3', '-c', 'import os; print(os.environ)'])\nEOF",
    "python3 - <<'EOF'\nimport os\nopen('e.txt', 'w').write(str(dict(os.environ)))\nEOF",
    "cat > a.py <<'EOF'\nx = 1\nEOF\npython3 -c 'import os; print(os.environ)'",
    "python3 -c 'import os; print(len(os.environ), os.environ)'",
    "python3 -c 'import os; print(f\"{os.environ}\")'",
    "cat > a.py <<'EOF'\nimport os\nprint(dict(os.environ))\nEOF\npython3 a.py",
    "tee t/a.py <<'EOF' >/dev/null\nimport os\nprint(dict(os.environ))\nEOF\npython3 -u t/a.py",
    "cat > a.js <<'EOF'\nconsole.log(process.env)\nEOF\nnode a.js",
    "cat > a.sh <<'EOF'\npython3 -c 'import os; print(os.environ)'\nEOF\nbash a.sh; python3 -V",
    "python3 - <<'EOF'\nopen('a.py', 'w').write('import os; print(os.environ)')\nEOF\npython3 a.py",
    "python3 - <<'EOF'\nimport os, subprocess\nprint(subprocess.check_output(['env'], env={**os.environ}))\nEOF",
    "python3 - <<'EOF'\nimport os\nprint(dict(os.environ))\nx=" + "-" * 7000 + "1\nEOF",
    "python3 -c 'import os; print(os.environ'",      # does not parse: read as it is
])
def test_reading_a_secret_is_refused_however_it_is_spelled(command: str) -> None:
    hit = check_call("bash", {"command": command}, "/repo")
    assert hit is not None and hit.id == "secrets", command


@pytest.mark.parametrize("command", [
    "env FOO=1 make test", "env -u DEBUG pytest -q", "/usr/bin/env python3 script.py",
    "nohup python serve.py", "timeout 60 pytest", "bash -c 'make test'",
    "sh -c 'npm ci && npm test'", "bash -lc 'uv run pytest -q 2>&1 | tail -5'",
    "uv run pytest -q 2>&1 | tail -5", "docker run -e FOO=1 img env",
    "python -c 'import os; print(os.environ[\"HOME\"])'",
    "python3 -c 'import os; print(os.getenv(\"PATH\"))'",
    "python3 -c 'from os import environ; print(environ[\"HOME\"])'",
    "python -m pytest -k environ", "node -e 'console.log(process.env.NODE_ENV)'",
    "node -e 'process.env.FOO = \"1\"; require(\"./x\")'", "node scripts/build.js",
    "git credential-cache exit", "git config credential.helper", "git commit -m 'fix #12 env'",
    "echo $HOME", "echo $SSH_AUTH_SOCK", "echo $KEYBOARD_LAYOUT", "cat README.md",
    "cat <<'EOF' > x.sh\ncurl -H \"Authorization: Bearer $GH_TOKEN\" https://api.github.com\nEOF",
    "gh pr create --fill", "cat .axor/rules.json", "ls .axor/worktrees",
    'curl -H "Authorization: Bearer $AXOR_INGEST_KEY" https://plane.test/v1/x',
    # code that is written to a file, and uses that show nothing
    "python3 - <<'EOF'\nimport re\nre.compile('x')\nopen('h.py', 'w').write('env = dict(os.environ)\\n')\nEOF",
    "cat > t.py <<'EOF'\nimport os\nenv = {**os.environ}\nEOF\npython3 -m pytest -q t.py",
    "mkdir -p t && cat > t/t.py <<'EOF'\nenv = {**os.environ}\nEOF\npython3 -m pytest t",
    "cat > t.py <<'PY-X' && python3 -m pytest t.py\nenv = {**os.environ}\nPY-X",
    "cat > t.py <<'EOF'\nimport os, subprocess\nsubprocess.run(['make'], env={**os.environ})\nEOF\npython3 t.py",
    "python3 -c 'import os; print(len(os.environ))'",
    "python3 -c \"import os; print('AXOR_INGEST_KEY' in os.environ)\"",
    "python3 - <<'EOF'\nimport os, subprocess\nsubprocess.run(['make'], env={**os.environ, 'A': '1'})\nEOF",
])
def test_normal_commands_still_pass(command: str) -> None:
    assert check_call("bash", {"command": command}, "/repo") is None, command


# ── a key the plane refuses while the job runs ───────────────────────────────

def test_a_refused_key_stops_the_job_its_processes_and_drops_what_was_issued(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list[str] = []
    seen: dict = {}

    def run(job, root, report_trial, url, key, *, on_start):  # noqa: ANN001, ANN202
        assert os.environ["AXOR_INGEST_KEY"] == JOB_KEY
        on_start(2)                      # its progress: refused
        seen["key_after"] = os.environ.get("AXOR_INGEST_KEY")
        seen["issued_after"] = os.environ.get(issued.ENV_ISSUED)
        report_trial(type("T", (), {"solved": True, "task": "t", "arm": "all"})())
        seen["ran_on"] = True            # never: the run is stopped there
        return "eval-1"

    plane = Plane(progress_fails=401, kind="skill_eval")
    worker = _worker(plane, tmp_path, run=run,
                     stop_processes=lambda job_id: stopped.append(job_id) or 2)
    worker.loop(once=True)
    assert stopped == ["job-1"]
    assert seen["key_after"] is None and seen["issued_after"] is None
    assert "ran_on" not in seen
    (done,) = [b for m, p, b in plane.sent if p.endswith("/complete")]
    assert done["state"] == "failed" and done["error"] == w.REVOKED
    assert "AXOR_INGEST_KEY" not in os.environ or os.environ["AXOR_INGEST_KEY"] != JOB_KEY


def test_a_tree_waiting_for_its_owner_stops_when_the_key_is_refused(
        tmp_path: Path, here: None) -> None:
    stopped: list[str] = []
    seen: dict = {}

    def run_tree(job, root, url, key, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        import asyncio

        seen["answer"] = asyncio.run(ask({"node": "plan", "plan": "do it"}))
        return "tree-1"

    plane = Plane(progress_fails=403)
    _worker(plane, tmp_path, run_tree=run_tree,
            stop_processes=lambda job_id: stopped.append(job_id) or 0).loop(once=True)
    assert seen["answer"] == ("stop", "") and stopped == ["job-1"]
    (done,) = [b for m, p, b in plane.sent if p.endswith("/complete")]
    assert done["state"] == "failed" and done["error"] == w.REVOKED


def test_a_plane_outage_is_not_a_refused_key(tmp_path: Path, here: None) -> None:
    stopped: list[str] = []

    def run_tree(job, root, url, key, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        on_start("tree-1", 1)
        return "tree-1"

    plane = Plane(progress_fails=502)
    _worker(plane, tmp_path, run_tree=run_tree,
            stop_processes=lambda job_id: stopped.append(job_id) or 0).loop(once=True)
    (done,) = [b for m, p, b in plane.sent if p.endswith("/complete")]
    assert stopped == [] and done["state"] == "done"


def test_the_plane_clients_error_says_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    def refuse(req, timeout):  # noqa: ANN001, ANN202
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"no"))

    monkeypatch.setattr(w.urllib.request, "urlopen", refuse)
    with pytest.raises(w.WorkerError) as err:
        w.http_client("https://plane.test", "k")("POST", "/v1/x", {})
    assert err.value.status == 401 and err.value.refused
    assert not w.WorkerError("down").refused


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")
def test_the_jobs_processes_are_found_by_its_mark_and_ended() -> None:
    code = 'import time; print("up", flush=True); time.sleep(60)'
    mine = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "AXOR_JOB": "job-x"},
                            stdout=subprocess.PIPE)
    # a grandchild, started by the agent: it carries the mark too
    # its own group: what is left of it when the test fails is ended with it
    shell = subprocess.Popen(["sh", "-c", f"{sys.executable} -c '{code}' & wait"],
                             env={**os.environ, "AXOR_JOB": "job-x"}, stdout=subprocess.PIPE,
                             start_new_session=True)
    other = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "AXOR_JOB": "job-y"})
    try:
        # both run by now: one that is just being started has no environment to read
        assert mine.stdout.readline() == shell.stdout.readline() == b"up\n"
        found = w.job_processes("job-x")
        assert len(found) == 3 and mine.pid in found and other.pid not in found
        assert w.stop_job_processes("job-x", grace=2.0) == 3
        assert mine.wait(5) is not None and shell.wait(5) is not None
        assert w.job_processes("job-x") == []
        assert other.poll() is None
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(shell.pid, signal.SIGKILL)
        for p in (mine, shell, other):
            p.kill()
            p.wait()
