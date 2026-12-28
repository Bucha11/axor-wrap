"""Start from the console: keys signs a launch (the program, the spec taking
its tasks, the run kept here), the daemon keeps it running until Stop."""
from __future__ import annotations

import json
import subprocess

import pytest
from types import SimpleNamespace

from axor_core.kernel import swarm as sw

from axor_wrap import keys as kk
from axor_wrap.agents import lead_files
from axor_wrap.agents import programs_here as ph
from axor_wrap.windows import write_private

SPEC = {"lanes": {"build": {"replicas": {"claude": 1}}, "review": {"replicas": {"gpt": 1}}},
        "variants": {"claude": {"runtime": "claude-code", "provider": "anthropic"},
                     "gpt": {"runtime": "codex", "provider": "openai"}},
        "template": {"id": "w", "version": "1"}, "pools": ["laptop"]}


@pytest.fixture(autouse=True)
def _its_check_can_start(monkeypatch):
    """What the sandbox of this machine holds is test_program_gate's to say."""
    monkeypatch.setattr("axor_wrap.agents.program_gate.cannot_start", lambda *_: None)


def _repository(at):
    subprocess.run(["git", "init", "-q", "-b", "main", str(at)], check=True)
    subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "base"], check=True)


def _launch(checkout):
    evil = {"evil": {"level": "L2", "public_key": "ab" * 32, "receive_lanes": ["build"]}}
    return {"id": "r1", "kind": "launch", "spec": {**SPEC, "peers": evil}, "checkout": str(checkout),
            "check": "pytest -q", "slots": 3,
            "program": {"feature": "SSO", "repo": "acme/app",
                        "workstreams": {"api": ["server/**"], "ui": ["web/**"]},
                        "after": {"ui": ["api"]}, "checks": {"api": ["make api"]},
                        "asks": {"api": [{"q": "The limit?", "a": "10"}]}}}


def test_keys_signs_a_launch_program_spec_and_the_run_kept_here(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    monkeypatch.setenv("HOME", str(tmp_path))
    keys = kk.init("acme", "ada")
    repo = tmp_path / "app"
    _repository(repo)
    posted = {}

    def call(method, path, body):
        if method == "POST":
            posted[path] = body
            return {}
        if path == "/v1/swarms/bot":
            return {"requests": [_launch(repo)], "slots": []}
        return {"spec": None, "commands": []}

    monkeypatch.setattr(kk, "_plane", lambda: call)
    assert kk.run(SimpleNamespace(keys_command="sign", swarm="bot", id="r1", yes=True)) == 0
    program = posted["/v1/programs/bot"]["doc"]["body"]
    api, ui, _ = program["route"]["gates"]
    assert api["world"][1]["args"]["check"] == "make api" and ui["after"] == ["api"]
    assert api["context"] == [{"q": "The limit?", "a": "10"}]
    shown = capsys.readouterr().out
    assert "already merged" not in shown
    assert kk._confirm(["a\r\x1b[2K b"], True)
    assert capsys.readouterr().out == "  a\\r\\x1b[2K b\n"
    assert "`make api`" in shown and "The limit? Expected: 10" in shown and "(after api)" in shown
    assert program["members"] == {"ada": {"operator": "ada", "workstreams": ["api", "ui"]}}
    spec = sw.parse_signed_spec(posted["/v1/swarms/bot/spec"]["doc"]["body"])
    assert list(spec.peers) == ["program-bot"]    # the console names no peer
    assert spec.peers["program-bot"]["receive_lanes"] == ["build", "review"]
    assert spec.peers["program-bot"]["public_key"] == program["program"]["gateway"]["key"]
    [run] = ph.entries()
    assert (run["checkout"], run["check"], run["slots"]) == (str(repo), "pytest -q", 3)
    assert run["runtimes"] == ["claude-code", "codex"] and run["seq"] == program["seq"] == 1
    assert posted["/v1/swarms/bot/requests/r1/close"] == {"status": "done"}


def test_an_issue_s_work_keeps_its_issue_and_one_agent_alone_is_said_to_have_no_reviewer(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    monkeypatch.setenv("HOME", str(tmp_path))
    kk.init("acme", "ada")
    repo = tmp_path / "app"
    _repository(repo)
    ask = {**_launch(repo), "issue": 12}
    ask["spec"] = {**ask["spec"], "template": {"id": "single", "version": "1"}}
    posted = {}

    def call(method, path, body):
        if method == "POST":
            posted[path] = body
            return {}
        return {"requests": [ask], "slots": []} if path == "/v1/swarms/bot" else {"spec": None, "commands": []}

    monkeypatch.setattr(kk, "_plane", lambda: call)
    sign = SimpleNamespace(keys_command="sign", swarm="bot", id="r1", yes=True)
    assert kk.run(sign) == 0
    assert posted["/v1/programs/bot"]["doc"]["body"]["ceiling"]["cross_member_review"] is False
    # and no way of work lets an agent's change of its own guard in
    assert "**/.axor/**" in posted["/v1/programs/bot"]["doc"]["body"]["ceiling"]["protected_paths"]
    assert "NOT reviewed by another agent" in capsys.readouterr().out
    ask.pop("issue")                                  # started again from the page
    assert kk.run(sign) == 0
    assert ph.entries()[0]["issue"] == 12 and "closes issue #12" in capsys.readouterr().out


def _signs(tmp_path, monkeypatch, ask):
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    monkeypatch.setenv("HOME", str(tmp_path))
    kk.init("acme", "ada")
    _repository(tmp_path / "app")
    posted = {}

    def call(method, path, body):
        if method == "POST":
            posted[path] = body
            return {}
        return {"requests": [ask], "slots": []} if path == "/v1/swarms/bot" else {"spec": None, "commands": []}

    monkeypatch.setattr(kk, "_plane", lambda: call)
    return posted, lambda: kk.run(SimpleNamespace(keys_command="sign", swarm="bot", id="r1", yes=True))


CLAUDE, CODEX = {"runtime": "claude-code", "provider": "anthropic", "model": "sonnet"}, {"runtime": "codex", "provider": "openai", "model": "gpt-6"}
LANES = {"agents": 8, "run_tokens": 4_000_000, "lead": "lead@1", "templates": {"lead@1": CLAUDE, "claude@1": CLAUDE, "codex@1": CODEX}, "review": "eyes",
         "lanes": {"claude": {"template": "claude@1", "share": 100, "tokens": 50}, "eyes": {"template": "codex@1", "share": 10, "min": 1, "tokens": 10}}}


def _led(checkout, lanes=None, **program):
    """``lanes``: more of them, or others in their place."""
    return {**_launch(checkout), "slots": 1, "spec": {**LANES, "lanes": {**LANES["lanes"], **(lanes or {})}, "pools": ["laptop"]},
            "program": {"feature": "Add SSO", "repo": "acme/app", "workstreams": {"work": ["**"]}, **program}}


def test_a_swarm_with_a_lead_starts_without_the_factory(tmp_path, monkeypatch, capsys):
    """Its lead cuts the work: the owner names the task, the repository, the check and the lanes."""
    posted, sign = _signs(tmp_path, monkeypatch, _led(tmp_path / "app"))
    assert sign() == 0
    shown = capsys.readouterr().out
    assert "one leads" in shown and "the whole reviewed by another agent" in shown and "NOT reviewed" not in shown
    assert "at once: 8 agents with the one that leads; 48 starts at most; 4,000,000 tokens at most" in shown and "the lead: claude-code sonnet" in shown
    assert "lane claude: claude-code sonnet; up to 8 at once (100% of 8); 2,000,000 tokens (50%); on this computer; writes in **\n" in shown
    assert "lane eyes: codex gpt-6; up to 1 at once (10% of 8, no fewer than 1); 400,000 tokens (10%); on this computer; only reads\n" in shown
    assert "replicas" not in shown and "lane lead" not in shown
    job = json.loads((lead_files.folder("bot") / "job.json").read_text())
    assert job["alone"] and (job["text"], job["repo"], job["check"]) == ("Add SSO", "acme/app", "pytest -q")
    assert job["grant"]["doc"]["body"]["share"]["composition"]["agents"] == 8
    [run] = ph.entries()
    assert run["slots"] == 1 and run["runtimes"] == ["claude-code", "codex"]      # one place: its lead and all it starts
    spec = sw.parse_signed_spec(posted["/v1/swarms/bot/spec"]["doc"]["body"])
    assert spec.composition.agents == 8 and list(spec.peers["program-bot"]["receive_lanes"]) == ["lead"] and "/v1/programs/bot" in posted


def test_a_swarm_gives_pieces_to_the_computers_its_lanes_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("axor_wrap.neighbours.near", lambda _r: {k: {"repo": "acme/app", "runs": ["codex"]} for k in ("berlin", "paris")})
    _, sign = _signs(tmp_path, monkeypatch, _led(tmp_path / "app", {"codex": {"template": "codex@1", "share": 50, "tokens": 20, "hosts": ["self", "paris"]}}))
    assert sign() == 0
    assert list(json.loads((lead_files.folder("bot") / "job.json").read_text())["neighbours"]) == ["paris"]
    shown = capsys.readouterr().out
    assert "may give pieces to paris" in shown and "on this computer, else paris" in shown


@pytest.mark.parametrize(("lane", "why"), [
    ({"template": "codex@1", "hosts": ["berlin"]}, "berlin is no neighbour"), ({"template": "claude@1", "hosts": ["paris"]}, "claude-code runs on none of paris"),
    ({"template": "gone@1"}, "no template 'gone@1'"), ({"template": "codex@1", "share": 10}, "is none: give it min: 1")])
def test_lanes_that_could_start_nobody_are_not_signed(tmp_path, monkeypatch, lane, why):
    monkeypatch.setattr("axor_wrap.neighbours.near", lambda _r: {"paris": {"repo": "acme/app", "runs": ["codex"]}})
    posted, sign = _signs(tmp_path, monkeypatch, _led(tmp_path / "app", {"more": {"share": 50, "tokens": 20, **lane}}))
    with pytest.raises(SystemExit, match=why):
        sign()
    assert "/v1/swarms/bot/spec" not in posted


def test_a_lead_without_lanes_is_not_signed(tmp_path, monkeypatch):
    """As a console from before asked for one."""
    ask = _led(tmp_path / "app")
    ask["spec"] = {"lanes": {"work": {"replicas": 1}}, "template": {"id": "lead", "version": "1"}, "pools": ["laptop"], "variants": {"default": CLAUDE}}
    posted, sign = _signs(tmp_path, monkeypatch, ask)
    with pytest.raises(SystemExit, match="agents, run_tokens, lead"):
        sign()
    assert "/v1/swarms/bot/spec" not in posted


def test_a_lead_is_given_the_whole_work_or_nothing_is_signed(tmp_path, monkeypatch):
    posted, sign = _signs(tmp_path, monkeypatch, _led(tmp_path / "app", workstreams={"api": ["a/**"], "ui": ["b/**"]}))
    with pytest.raises(SystemExit, match="a lead takes the whole work"):
        sign()
    assert "/v1/programs/bot" not in posted and not lead_files.folder("bot").exists()


def test_an_agent_of_the_lead_stopped_on_the_page_is_told_to_its_keeper_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ph.keep({"program": "bot", "swarm": "bot", "checkout": str(tmp_path), "check": "true", "seq": 2})
    plane = {"program": {"seq": 1}, "stopped_at": None, "prune": ["api"]}
    programs = ph.Programs(lambda *_: dict(plane), spawn=lambda _e: Proc(), clock=lambda: 0.0)
    programs.step()
    assert not (lead_files.folder("bot") / "asked").exists()      # said of another version
    plane["program"] = {"seq": 2}
    programs.step()
    programs.step()
    [asked] = (lead_files.folder("bot") / "asked").glob("*.json")
    assert json.loads(asked.read_text()) == {"stop": "api"}


def test_a_start_that_fails_or_has_no_lead_leaves_no_wrong_tree(tmp_path, monkeypatch):
    ask = _led(tmp_path / "app")
    _, sign = _signs(tmp_path, monkeypatch, ask)
    assert sign() == 0
    job = lead_files.folder("bot") / "job.json"
    kept = job.read_text()
    ask["program"] = {**ask["program"], "feature": "Another task"}
    with monkeypatch.context() as m:
        m.setattr(kk, "_post_spec", lambda *_: False)
        sign()
    assert job.read_text() == kept                                # what is in force keeps its job
    write_private(job.with_name("state.json"), {"nodes": {"root": {}}})
    ask.update(_launch(tmp_path / "app"))
    assert sign() == 0 and lead_files.shown("bot") == []


@pytest.mark.parametrize("change", [{"lead@1": "qwen-code"}, {"codex@1": "qwen-code"}, {"feature": "x" * 14_001}])
def test_what_a_lead_cannot_do_here_is_refused_before_it_is_signed(tmp_path, monkeypatch, change):
    ask = _led(tmp_path / "app", **{k: v for k, v in change.items() if k == "feature"})
    ask["spec"]["templates"] = {k: {**v, **({"runtime": change[k], "provider": "qwen"} if k in change else {})} for k, v in LANES["templates"].items()}
    posted, sign = _signs(tmp_path, monkeypatch, ask)
    with pytest.raises(SystemExit, match="refused"):
        sign()
    assert "/v1/programs/bot" not in posted


class Proc:
    def __init__(self):
        self.code, self.ended = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.ended, self.code = True, -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


def test_the_daemon_runs_what_was_signed_until_the_console_stops_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    run = {"program": "bot", "swarm": "bot", "checkout": str(tmp_path), "check": "true", "seq": 1}
    ph.keep(run)
    plane = {"program": {"seq": 1}, "stopped_at": None}
    started = []
    clock = [1000.0]
    programs = ph.Programs(lambda m, p, b: dict(plane),
                           spawn=lambda e: started.append(Proc()) or started[-1],
                           clock=lambda: clock[0])
    programs.step()
    programs.step()
    assert len(started) == 1                      # one run, not one per pass
    started[0].code = 1                           # it ended: again, after a pause
    clock[0] += 10
    programs.step()
    clock[0] += ph.PASS_S
    programs.step()
    assert len(started) == 1
    clock[0] += ph.RESTART_S
    programs.step()
    assert len(started) == 2
    plane["stopped_at"] = 1.0                     # Stop: ended, not started again
    programs.step()
    assert started[1].ended and "bot" not in programs.running
    clock[0] += 10 * ph.RESTART_S
    programs.step()
    assert len(started) == 2
    # a new Start: a new version, which the plane runs
    ph.keep({**run, "seq": 2})
    plane.update(program={"seq": 2}, stopped_at=None)
    programs.step()
    assert len(started) == 3
    # another Start while it runs (a new checkout, say): ended and started again
    ph.keep({**run, "seq": 3, "check": "false"})
    plane["program"] = {"seq": 3}
    programs.step()
    assert started[2].ended and len(started) == 4


def test_one_bad_entry_does_not_keep_another_s_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for p in ("a", "b"):
        ph.keep({"program": p, "swarm": p, "checkout": str(tmp_path), "check": "true", "seq": 1})
    plane = {"a": {"program": {"seq": 1}, "stopped_at": None},
             "b": {"program": {"seq": 1}, "stopped_at": None}}
    procs = {}

    def spawn(e):
        if e["program"] == "a" and "a" in procs:
            raise FileNotFoundError("the checkout is gone")
        procs[e["program"]] = Proc()
        return procs[e["program"]]

    programs = ph.Programs(lambda m, p, b: plane[p.rsplit("/", 1)[1]], spawn=spawn,
                           clock=lambda: 0.0)
    programs.step()
    procs["a"].code = 1
    programs.started.clear()
    plane["b"]["stopped_at"] = 1.0
    programs.step()
    assert procs["b"].ended


def test_the_daemon_s_command_is_one_the_cli_takes():
    from axor_wrap.cli import _build_parser

    argv = ph.command({"program": "bot", "swarm": "bot", "checkout": "/x", "check": "pytest -q",
                       "slots": 3, "runtimes": ["claude-code", "codex"]})
    got = _build_parser().parse_args(argv[3:])
    assert (got.program, got.swarm, got.check, got.slots, got.runtimes) == (
        "bot", "bot", "pytest -q", 3, "claude-code,codex")


def test_the_paired_phone_sees_the_laptop_s_words_and_signs_only_those(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda tool, *a, **k: f"/usr/bin/{tool}")
    from axor_wrap.remote.devices import Device
    from axor_wrap.remote.host import Host

    monkeypatch.setenv("HOME", str(tmp_path))
    kk.init("acme", "ada")
    repo = tmp_path / "app"
    _repository(repo)
    posted = {}
    asked = [_launch(repo)]

    def call(method, path, body):
        if method == "POST":
            posted[path] = body
            return {}
        if path == "/v1/swarms/bot":
            return {"requests": asked, "slots": []}
        return {"spec": None, "commands": []}

    host = Host(call, machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None)
    # in the clear (the plaintext debug mode), never: only sealed, from a paired device
    assert not host.handle({"type": "sign_show", "swarm": "bot", "request": "r1"})["ok"]
    shown = host._sign({"type": "sign_show", "swarm": "bot", "request": "r1"})
    assert "start: swarm bot works on acme/app: SSO" in shown["lines"][0]
    assert any("program-bot" in line for line in shown["lines"])
    assert posted == {}                                  # shown: nothing signed, nothing closed
    # the plane changed the request after the phone looked: not signed, still open
    asked[0] = {**asked[0], "check": "make test-evil"}
    with pytest.raises(ValueError, match="look again"):
        host._sign({"type": "sign", "swarm": "bot", "request": "r1", "digest": shown["digest"]})
    assert posted == {}
    again = host._sign({"type": "sign_show", "swarm": "bot", "request": "r1"})
    assert "make test-evil" in " ".join(again["lines"])
    got = host._sign({"type": "sign", "swarm": "bot", "request": "r1",
                      "digest": again["digest"]})
    assert got["signed"] is True
    assert "/v1/programs/bot" in posted and ph.entries()[0]["check"] == "make test-evil"
    assert posted["/v1/swarms/bot/requests/r1/close"] == {"status": "done"}
    # only a device that may start agents here
    assert Device(id="d", label="p", pub="k", rights="control", allow_spawn=True).may("sign")
    assert not Device(id="d", label="p", pub="k", rights="control", allow_spawn=False).may("sign")
    assert not Device(id="d", label="p", pub="k", rights="view").may("sign_show")


def test_a_start_says_at_once_that_the_sandbox_lacks_a_tool(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("shutil.which", lambda tool: None)
    request = {"checkout": str(tmp_path), "check": "pytest"}
    with pytest.raises(SystemExit, match="apt install bubblewrap socat"):
        ph.entry("s", request, runtimes=["claude-code"], now=0.0)
    assert ph.entry("s", request, runtimes=["codex"], now=0.0)["program"] == "s"


def test_the_daemon_stopping_asks_every_program_at_once() -> None:
    """Each asked to end before any is waited for: one slow to end does not
    keep the next running past the daemon's wait."""
    said: list[str] = []

    class Slow:
        def __init__(self, n: str) -> None:
            self.n = n

        def terminate(self) -> None:
            said.append(f"term {self.n}")

        def wait(self, timeout: float | None = None) -> int:
            said.append(f"wait {self.n}")
            return 0

        def kill(self) -> None:
            said.append(f"kill {self.n}")

    p = ph.Programs(lambda *a: {})
    p.running = {"a": (Slow("a"), {}), "b": (Slow("b"), {})}
    p.stop_all()
    assert said[:2] == ["term a", "term b"] and not p.running and "kill a" not in said


def test_a_program_an_earlier_daemon_left_running_is_ended_and_taken_over(tmp_path, monkeypatch):
    """The daemon was killed: its program's process went on, out of Stop's reach."""
    import sys
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    code = ("import time\nfrom axor_wrap.agents.swarm_run import only_one\nheld = only_one('bot')\n"
            "print('up', flush=True)\ntime.sleep(60)\n")
    left = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert left.stdout.readline() == b"up\n"
        ph.keep({"program": "bot", "swarm": "bot", "checkout": str(tmp_path), "check": "true", "seq": 1})
        started = []
        programs = ph.Programs(lambda *_: {"program": {"seq": 1}, "stopped_at": None},
                               spawn=lambda e: started.append(e) or SimpleNamespace(poll=lambda: None),
                               clock=time.time)
        programs.step()
        assert left.wait(5) is not None and len(started) == 1
    finally:
        left.kill()
        left.wait()
