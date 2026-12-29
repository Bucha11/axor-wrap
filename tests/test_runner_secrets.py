"""A team runner's secrets (axor_wrap.issued): sealed to the runner's host key
in the admin's browser, opened here in memory as the job starts, in the job's
environment as GH_TOKEN and nowhere else — not on disk, not in what goes back
to the plane, not in the sidecar, not after the job. A job on a runner starts
from a clean environment: nothing personal of whoever installed it."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from axor_wrap import issued
from axor_wrap import worker as w
from axor_wrap.remote import accounts, e2e
from axor_wrap.remote.devices import HostKey

TOKEN = "github_pat_11TESTONLY0000000000_thisisnotarealtokenjustforthetests42"
PERSONAL = "AXOR_TEST_PERSONAL_API_KEY"
TREE = {"task": "open a PR", "nodes": {"fix": {"agent": "claude-code"}}}

# sealed by the console's own code (frontend/src/runnerSeal.ts, run in Node's
# WebCrypto) to a key made for this vector: what the browser sends, the runner opens
VECTOR = {
    "private_d_b64url": "i2vy-inaxGk4Twf00fqVebYuDJjgr6aWiayCHG01E04",
    "seal_key": "BM6jlNcisp-8a3T6iio4ykTyZPOwUSD5n4EQb2mfLzOzUU3lXCEeOvT4u_82gVZWepW7xcGYB0fs4ZY09MyiH9E",
    "machine_id": "m-vector", "name": "GH_TOKEN",
    "value": "github_pat_VECTOR_not_a_real_token_000000000000",
    "sealed": "BLCqCIaeKEnftvS3xTiq/IukMYEmhMINgi/fN3aC0kWbuUSpg+7L4JqsM4E7q8fC7dKlE5XiNjYiyAfn7Z4EW7T1"
              "CWgCTyL4L5fnBiBorxExLg5hlQ84KhHJ3JDpESXEfUfe3uX/AYrFYFQY2IN8QCodY9HMaN+Q3Mz/7CJO1B+7IQrytVP"
              "e+SumT+I=",
}


def test_what_the_console_seals_opens_on_the_runner() -> None:
    key = e2e.private_from_int(int.from_bytes(e2e.b64d(VECTOR["private_d_b64url"]), "big"))
    assert e2e.b64e(e2e.public_raw(key)) == VECTOR["seal_key"]
    assert issued.open_sealed(key, VECTOR["machine_id"], VECTOR["name"], VECTOR["sealed"]) \
        == VECTOR["value"]


def test_a_sealed_value_opens_for_its_runner_machine_and_name_only(tmp_path: Path) -> None:
    key = HostKey(tmp_path / "key.json")
    sealed = issued.seal(key.public_b64(), "m-runner", "GH_TOKEN", TOKEN)
    assert TOKEN not in sealed
    assert issued.open_all(key.private(), "m-runner", {"GH_TOKEN": sealed, "OTHER": sealed}) \
        == {"GH_TOKEN": TOKEN}
    other = HostKey(tmp_path / "other.json").private()
    for args in ((other, "m-runner", "GH_TOKEN"), (key.private(), "m-two", "GH_TOKEN"),
                 (key.private(), "m-runner", "NPM_TOKEN")):
        with pytest.raises(issued.IssuedError, match="set it again in Settings → runners"):
            issued.open_sealed(*args, sealed)
    with pytest.raises(issued.IssuedError, match="cannot read"):
        issued.open_sealed(key.private(), "m-runner", "GH_TOKEN", "not base64!")


class Plane:
    """The plane's side of a runner: the job, its secrets sealed to the runner."""

    def __init__(self, sealed: dict | None, *, runner: bool = True) -> None:
        self.sealed, self.runner = sealed, runner
        self.sent: list[tuple[str, str, dict | None]] = []
        self.job: dict = {}

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        self.sent.append((method, path, body))
        if path.endswith("/jobs"):
            job = {"job_id": "job-1", "created_by": "dev@acme.io", "kind": "tree_run", "spec": TREE, **self.job}
            return {"jobs": [{**job, **({"runner": True} if self.runner else {})}]}
        if path.endswith("/claim"):
            extra = {"runner": True, "secrets": self.sealed} if self.runner else {}
            return {"job_id": "job-1", "state": "running", **extra}
        return {}


@pytest.fixture
def here(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(w.shutil, "which", lambda b, *a, **k: f"/usr/bin/{b}")


def _agent_env() -> dict:
    """What an agent the job starts sees."""
    out = __import__("subprocess").run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _worker(plane: Plane, root: Path, key: HostKey, run_tree) -> w.Worker:  # noqa: ANN001
    worker = w.Worker(plane, root, plane_url="https://plane.test", key="k", run_tree=run_tree,
                      kinds=["tree_run"], machine="m-runner", sleep=lambda _s: None, host_key=key)
    worker.heartbeat = lambda: None
    return worker


def test_a_runner_job_gets_its_token_alone_and_nothing_is_left(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERSONAL, "sk-personal-0000")
    monkeypatch.setenv("HOME", str(tmp_path))
    key = HostKey(tmp_path / ".axor" / "host" / "key.json")
    plane = Plane({"GH_TOKEN": issued.seal(key.public_b64(), "m-runner", "GH_TOKEN", TOKEN)})
    seen: dict = {}

    def run_tree(job, root, url, k, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        seen["agent"] = _agent_env()
        seen["beside"] = accounts.own_environ()       # a session from the phone meanwhile
        # an agent that printed it anyway: what goes back is redacted
        on_note(f"gh said {TOKEN}")
        on_result({"diff": f"+token = {TOKEN}", "notes": [TOKEN]})
        return "tree-1"

    _worker(plane, tmp_path, key, run_tree).loop(once=True)

    agent = seen["agent"]
    assert agent["GH_TOKEN"] == TOKEN and agent[issued.ENV_ISSUED] == "GH_TOKEN"
    assert agent["AXOR_JOB"] == "job-1"
    # a clean base: nothing personal of whoever installed it
    assert PERSONAL not in agent and "PATH" in agent and agent["HOME"] == str(tmp_path)
    assert seen["beside"].get(PERSONAL) == "sk-personal-0000" and "GH_TOKEN" not in seen["beside"]
    # gone when the job ends; the runner's own environment is back
    assert "GH_TOKEN" not in os.environ and issued.ENV_ISSUED not in os.environ
    assert os.environ[PERSONAL] == "sk-personal-0000"
    # never in what went back to the plane
    sent = json.dumps(plane.sent)
    assert TOKEN not in sent and issued.REDACTED in sent
    (done,) = [b for m, p, b in plane.sent if p.endswith("/complete")]
    assert done["state"] == "done" and done["result"]["diff"] == f"+token = {issued.REDACTED}"
    # nor written anywhere on the runner
    for p in tmp_path.rglob("*"):
        if p.is_file():
            assert TOKEN.encode() not in p.read_bytes(), p


def _asked_on_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: object, **job: object) -> tuple[dict, list]:
    """A job asked for on GitHub, run with a ``gh`` that answers ``said``; what came back, and gh's calls."""
    from axor_wrap import github_writer
    from axor_wrap.agents import tree

    calls = []

    def run(argv, **_k):  # noqa: ANN001, ANN202
        calls.append((argv, os.environ.get("GH_TOKEN")))
        if isinstance(said, Exception):
            raise said
        code, out = said
        return SimpleNamespace(returncode=code, stdout=out if not code else "", stderr=out if code else "")

    monkeypatch.setattr(github_writer, "subprocess", SimpleNamespace(
        run=run, DEVNULL=None, SubprocessError=__import__("subprocess").SubprocessError))
    # the first thing after the check: reached only when it passed
    monkeypatch.setattr(tree, "parse_tree", lambda _s: (_ for _ in ()).throw(w.Said("it went on")))
    monkeypatch.setenv("HOME", str(tmp_path))
    key = HostKey(tmp_path / ".axor" / "host" / "key.json")
    plane = Plane({"GH_TOKEN": issued.seal(key.public_b64(), "m-runner", "GH_TOKEN", TOKEN)})
    plane.job = {"created_by": "github:ada", "spec": {**TREE, "github": {"repo": "acme/api", "login": "ada"}}, **job}
    _worker(plane, tmp_path, key, w.run_tree_job).loop(once=True)
    return next(b for _m, p, b in plane.sent if p.endswith("/complete")), calls


@pytest.mark.parametrize("said, runs", [
    ((0, '{"permission": "admin"}'), True), ((0, '{"permission": "write"}'), True),
    ((0, '{"permission": "read", "role_name": "triage"}'), False), ((0, '{"permission": "none"}'), False),
    ((1, "gh: ada is not a user (HTTP 404)"), False), ((1, "gh: Forbidden (HTTP 403)"), None),
    ((0, "not json"), None), ((0, "[]"), None), (FileNotFoundError("gh"), None)])
def test_a_job_asked_for_on_github_runs_only_for_who_may_write_there(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch, said: object, runs: bool | None) -> None:
    done, calls = _asked_on_github(tmp_path, monkeypatch, said)
    # asked with the runner's own token, of the repository and person the job names
    assert calls == [(["gh", "api", "repos/acme/api/collaborators/ada/permission"], TOKEN)]
    assert done["state"] == "failed"
    want = {True: "It went on", False: "GitHub does not show that @ada may write to acme/api",
            None: "GitHub did not say whether ada may write to acme/api"}[runs]
    assert done["error"].startswith(want)


@pytest.mark.parametrize("job", [
    {"spec": TREE},                                                      # by github, and it does not say who
    {"created_by": "github:bob"},                                        # another than the job names
    {"created_by": "dev@acme.io"}, {"spec": {**TREE, "github": "ada"}},
    {"created_by": "github:", "spec": {**TREE, "github": {"repo": "acme/api"}}}])
def test_a_job_from_github_that_does_not_say_who_asked_does_not_run(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch, job: dict) -> None:
    done, calls = _asked_on_github(tmp_path, monkeypatch, (0, '{"permission": "admin"}'), **job)
    assert not calls and done["state"] == "failed" and "does not say who asked" in done["error"]


def test_a_laptops_job_keeps_its_owners_environment_and_is_issued_nothing(
        tmp_path: Path, here: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERSONAL, "sk-personal-0000")
    key = HostKey(tmp_path / "key.json")
    plane = Plane({"GH_TOKEN": issued.seal(key.public_b64(), "m-runner", "GH_TOKEN", TOKEN)},
                  runner=False)
    seen: dict = {}

    def run_tree(job, root, url, k, *, on_start, ask, on_note, on_result, **_):  # noqa: ANN001, ANN202
        seen["agent"] = _agent_env()
        return "tree-1"

    _worker(plane, tmp_path, key, run_tree).loop(once=True)
    assert seen["agent"][PERSONAL] == "sk-personal-0000" and "GH_TOKEN" not in seen["agent"]


def test_a_token_sealed_to_another_key_stops_the_job_and_says_what_to_do(
        tmp_path: Path, here: None) -> None:
    key = HostKey(tmp_path / "key.json")
    old = HostKey(tmp_path / "old.json")
    plane = Plane({"GH_TOKEN": issued.seal(old.public_b64(), "m-runner", "GH_TOKEN", TOKEN)})
    ran: list[str] = []
    _worker(plane, tmp_path, key, lambda *a, **k: ran.append("x")).loop(once=True)
    (done,) = [b for m, p, b in plane.sent if p.endswith("/complete")]
    assert ran == [] and done["state"] == "failed"
    assert "set it again in Settings → runners" in done["error"]


def test_the_heartbeat_says_the_key_to_seal_to(tmp_path: Path) -> None:
    key = HostKey(tmp_path / "key.json")
    plane = Plane(None)
    w.Worker(plane, None, plane_url="https://plane.test", key="k", kinds=["tree_run"],
             machine="m-runner", host_key=key).heartbeat()
    (_, path, body) = plane.sent[0]
    assert path == "/v1/machines/heartbeat" and body["seal_key"] == key.public_b64()


def test_the_clean_base_keeps_what_runs_things_and_drops_the_rest() -> None:
    env = {"PATH": "/usr/bin", "HOME": "/home/r", "LANG": "C.UTF-8", "LC_ALL": "C", "HTTPS_PROXY": "p",
           "AXOR_PLANE_URL": "https://plane", "SystemRoot": "C:\\Windows", "IS_SANDBOX": "1",
           "ANTHROPIC_API_KEY": "sk", "OPENAI_API_KEY": "sk", "AWS_SECRET_ACCESS_KEY": "x",
           "GITHUB_TOKEN": "ghp_x", "AXOR_ALLOW_RULES": "secrets", "AXOR_ENFORCE": "0", "NPM_TOKEN": "n"}
    assert set(issued.clean_base(env)) == {"PATH", "HOME", "LANG", "LC_ALL", "HTTPS_PROXY",
                                           "AXOR_PLANE_URL", "SystemRoot", "IS_SANDBOX"}


def test_the_sidecar_never_holds_an_issued_secret(monkeypatch: pytest.MonkeyPatch,
                                                  tmp_path: Path) -> None:
    from axor_wrap.agents import client

    started: list[dict] = []
    monkeypatch.setattr(client, "spawn_detached", lambda argv, **kw: started.append(kw["env"]))
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setenv(issued.ENV_ISSUED, "GH_TOKEN")
    client._start_sidecar(str(tmp_path), str(tmp_path / "s.sock"))
    assert "GH_TOKEN" not in started[0] and issued.ENV_ISSUED not in started[0]
    assert TOKEN not in json.dumps(started[0])


def test_a_hook_event_reaches_the_sidecar_without_the_value(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    from axor_wrap.agents import client

    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path))
    monkeypatch.setenv("AXOR_JOB", "job-1")
    monkeypatch.setenv("GH_TOKEN", "an-issued-value-that-is-not-token-shaped")
    monkeypatch.setenv(issued.ENV_ISSUED, "GH_TOKEN")
    seen: list = []
    monkeypatch.setattr(client, "decide", lambda event: seen.append(event) or {"allow": True})
    raw = json.dumps({"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": str(tmp_path),
                      "tool_name": "Bash", "tool_use_id": "t1",
                      "tool_input": {"command": "gh api user"},
                      "tool_response": {"stdout": "token an-issued-value-that-is-not-token-shaped "
                                                  f"and {TOKEN}"}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    client.hook_main("claude-code")
    (event,) = seen
    assert "an-issued-value" not in json.dumps(event.tool_response) and TOKEN not in json.dumps(
        event.tool_response)
    assert event.tool_response["stdout"] == f"token {issued.REDACTED} and {issued.REDACTED}"


async def test_what_the_plane_client_sends_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from axor_wrap.plane import client

    monkeypatch.setenv("GH_TOKEN", "an-issued-value-that-is-not-token-shaped")
    monkeypatch.setenv(issued.ENV_ISSUED, "GH_TOKEN")
    got: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        got.append(request.content)
        return httpx.Response(200, json={})

    mod = client._httpx()
    async with mod.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await c.post("https://plane.test/v1/plane/n/telemetry",
                     json={"events": [{"payload": {"output": "an-issued-value-that-is-not-token-shaped",
                                                   "said": f"here: {TOKEN}"}}]})
    body = got[0].decode()
    assert "an-issued-value" not in body and TOKEN not in body and body.count(issued.REDACTED) == 2


@pytest.mark.parametrize("command", [
    "echo $GH_TOKEN", 'echo "${GH_TOKEN}"', 'printf %s "$GH_TOKEN"', "env", "env | grep GH",
    "cd src && env", "printenv", "printenv GH_TOKEN", "set", "export", "export -p", "declare -x",
    "gh auth token", "gh auth status -t", "gh auth status --show-token", "cat /proc/self/environ",
    "tr '\\0' '\\n' < /proc/$$/environ", "x=$(env)", "echo $env:GH_TOKEN", "echo %GH_TOKEN%",
    "Get-ChildItem env:", "gci env:",
])
def test_reading_the_token_is_refused(command: str) -> None:
    from axor_wrap.agents.rules import check_call

    hit = check_call("bash", {"command": command}, "/repo")
    assert hit is not None and hit.id == "secrets"


@pytest.mark.parametrize("command", [
    "gh pr create --fill", "gh auth status", "gh api repos/acme/api/pulls",
    'curl -H "Authorization: Bearer $GH_TOKEN" https://api.github.com/user',
    "env FOO=1 make test", "export FOO=bar", "npm run env-check", "git push origin axor/12",
])
def test_using_the_token_passes(command: str) -> None:
    from axor_wrap.agents.rules import check_call

    assert check_call("bash", {"command": command}, "/repo") is None
