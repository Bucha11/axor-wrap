"""Plan U1 (minimal): the signer on the Keys laptop, and a host that runs an
agent only on an order the swarm's signer signed for it, for as long as its
lease lasts."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
from axor_core.federation import org as fo

from axor_wrap import keys
from axor_wrap.agents import swarm_run
from axor_wrap.agents.signed import OrgTrust
from axor_wrap.agents.swarm_gateway import Inbox
from axor_wrap.agents.swarm_signer import HostInfo

SPEC = {"lanes": {"answers": {"replicas": 2, "focus": "fix the flaky test"}},
        "template": {"id": "worker", "version": "7"}, "pools": ["laptops"]}


class Proc:
    pid = 0

    def __init__(self, env: dict) -> None:
        self.env, self.code = env, None

    def poll(self):
        return self.code

    def terminate(self) -> None:
        self.code = -15
        self.terms = getattr(self, "terms", 0) + 1

    def kill(self) -> None:
        self.killed = True


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


MIX = {**SPEC, "lanes": {"answers": {"replicas": {"claude": 1, "gpt": 1}, "focus": "go"}},
       "variants": {"claude": {"runtime": "claude-code", "provider": "anthropic",
                               "model": "claude-sonnet-5-5"},
                    "gpt": {"runtime": "codex", "provider": "openai", "account_class": "api"}}}


@pytest.fixture
def world(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    owner = keys.init("acme", "ada")
    signer = swarm_run.make_signer(owner, "bot", {"h1": HostInfo("laptops")}, repo="acme/bot",
                                   main_sha=lambda: "a" * 40)
    spec = keys.sign_spec(owner, "bot", getattr(request, "param", SPEC), 1)
    docs = {"spec": {"doc": spec["doc"], "chain": spec["chain"]}, "org": spec["org"],
            "commands": []}
    swarm_run.run_signer(signer, lambda m, p, b: {**docs, "orders": []} if m == "GET" else {},
                         once=True)
    assert signer.effective is not None
    plane = {"orders": [], "reports": []}

    def call(method, path, body):
        if path.endswith("/documents"):
            return docs
        if method == "GET":
            return {"orders": plane["orders"]}
        plane["reports"].append(body)
        return {}

    clock = Clock()
    started: list[Proc] = []

    def start(env):
        started.append(Proc(env))
        return started[-1]

    host = swarm_run.SwarmHost(OrgTrust(owner["pinned"], tmp_path / "host-trust.json"), "bot",
                               "h1", "laptops", 2, call, start, clock=clock,
                               cursor_path=tmp_path / "cursor.json")
    return owner, signer, host, plane, started, clock


def _spawn(slot="answers/default/0", attempt=1):
    return {"kind": "spawn_order", "slot": slot, "lane": "answers", "variant": "default",
            "attempt": attempt, "host": "h1", "template": "worker@7"}


def test_a_signed_spawn_runs_an_agent_until_its_lease_lapses(world):
    _owner, signer, host, plane, started, clock = world
    env = signer.sign(_spawn())["signed"]
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": env}]
    host.step()
    assert [p.env["AXOR_SLOT"] for p in started] == ["answers/default/0"]
    assert started[0].env["AXOR_FOCUS"] == "fix the flaky test"
    assert plane["reports"][-1]["free"] == 1
    assert plane["reports"][-1]["slots"] == {"answers/default/0": {"attempt": 1, "turns": 0, "tokens": 0}}
    host.step()                                     # the same order is not run twice
    assert len(started) == 1

    # a lease renews it; past it, the agent stops
    lease = signer.sign({"kind": "lease_order", "slot": "answers/default/0", "attempt": 1,
                         "until": int(clock.t) + 800})["signed"]
    plane["orders"] = [{"pub": 2, "kind": "lease_order", "signed": lease}]
    clock.t += 850
    host.step()
    assert started[0].code is None
    clock.t += 1000
    plane["orders"] = []
    host.step()
    assert started[0].code == -15 and plane["reports"][-1]["free"] == 2


def test_a_fence_stops_the_agent(world):
    _owner, signer, host, plane, started, _clock = world
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    plane["orders"] = [{"pub": 2, "kind": "fence",
                        "fence": {"kind": "fence", "slot": "answers/default/0", "attempt": 1}}]
    host.step()
    assert started[0].code == -15 and not host.agents


def test_an_order_not_signed_by_the_swarm_s_signer_runs_nothing(world):
    owner, signer, host, plane, started, _clock = world
    now = int(time.time())
    # the operator's own key is not the signer's: an order is the signer's word
    forged = fo.sign({**_spawn(), "org": "acme", "swarm": "bot", "doc_id": "x", "seq": 1,
                      "issued_at": now, "not_after": now + 600,
                      "namespace": keys.namespace(owner, "bot")}, owner["sk"]["operator"])
    other = signer.sign(_spawn("answers/default/1"))["signed"]
    other["doc"]["body"]["host"] = "h2"             # tampered: the signature no longer holds
    plane["orders"] = [
        {"pub": 1, "kind": "spawn_order",
         "signed": {"doc": forged, "chain": [owner["certs"]["admin"], owner["certs"]["operator"]]}},
        {"pub": 2, "kind": "spawn_order", "signed": other}]
    host.step()
    assert started == [] and host.cursor == 2


def test_the_signer_key_is_made_once_and_certified_by_keys(world):
    owner, *_ = world
    sk, chain = swarm_run.signer_identity(owner, "bot")
    assert swarm_run.signer_identity(owner, "bot") == (sk, chain)
    assert chain[-1]["body"]["service_kind"] == "signer"


def test_an_agent_that_exited_has_its_group_ended_and_one_ignoring_sigterm_is_killed(world):
    _owner, signer, host, plane, started, clock = world
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    started[0].code = 0                       # the leader exited; what it started may not have
    plane["orders"] = []
    host.step()
    assert started[0].terms == 1 and not host.agents
    clock.t += 11
    host.step()
    assert started[0].killed


def test_a_restarted_host_kills_the_agents_it_left_behind(world, tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(swarm_run, "_killpg", lambda pgid, sig: killed.append((pgid, sig)))
    monkeypatch.setattr(swarm_run.proc_groups, "ours", lambda *said: said == (4242, "then", "bot"))
    (tmp_path / "left.json").write_text('{"after": 7, "groups": [4242, 1], "started": {"4242": "then"}}')
    host = swarm_run.SwarmHost(None, "bot", "h1", "laptops", 1, None, None,
                               cursor_path=tmp_path / "left.json")
    assert host.cursor == 7 and killed == [(4242, 9)]


@pytest.mark.parametrize("world", [MIX], indirect=True)
def test_h1_a_variant_s_labels_reach_the_agent_and_one_it_cannot_run_is_skipped(world):
    _owner, signer, host, plane, started, _clock = world
    sub = signer.sign({**_spawn("answers/claude/0"), "variant": "claude"})["signed"]
    api = signer.sign({**_spawn("answers/gpt/0"), "variant": "gpt"})["signed"]
    assert sub["doc"]["body"]["labels"]["runtime"] == "claude-code"   # the signer's word
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": sub},
                       {"pub": 2, "kind": "spawn_order", "signed": api}]
    inner = host.start

    def start(env):
        if env.get("AXOR_ACCOUNT_CLASS") == "api":
            raise swarm_run.CannotRun("no meter proxy")
        return inner(env)
    host.start = start
    host.step()
    assert len(started) == 1 and list(host.agents) == ["answers/claude/0"]
    env = started[0].env
    assert (env["AXOR_RUNTIME"], env["AXOR_PROVIDER"], env["AXOR_MODEL"],
            env["AXOR_ACCOUNT_CLASS"]) == ("claude-code", "anthropic", "claude-sonnet-5-5",
                                           "subscription")


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_windows_has_no_groups_to_know_and_is_asked_nothing(monkeypatch):
    monkeypatch.setattr(swarm_run.subprocess, "run", None)
    assert swarm_run.proc_groups.started(os.getpid()) == ""
    assert not swarm_run.proc_groups.ours(os.getpid(), "then", "bot")


def test_h3_the_host_runs_only_a_signed_in_cli_never_an_api_variant(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(swarm_run.subprocess, "Popen",
                        lambda argv, **kw: runs.append((argv, kw)) or Proc(kw["env"]))
    monkeypatch.setattr(swarm_run.proc_groups, "started", lambda pid: "then")     # no process to ask ps about
    start = swarm_run.variant_agent(("claude-code",), tmp_path)
    for env in ({}, {"AXOR_RUNTIME": "codex"},
                {"AXOR_RUNTIME": "claude-code", "AXOR_ACCOUNT_CLASS": "api"}):
        with pytest.raises(swarm_run.CannotRun):
            start(env)
    start({"AXOR_RUNTIME": "claude-code", "AXOR_ACCOUNT_CLASS": "subscription"})
    (argv, kw), = runs
    assert argv[-2:] == ["axor_wrap.agents.swarm_run", "agent"]
    assert kw["env"]["AXOR_SANDBOX"] == "1" and kw["start_new_session"]


def test_k1_a_swarm_agent_s_claude_runs_sandboxed_and_cannot_read_its_sign_in(monkeypatch):
    import json

    from axor_wrap.agents.runners import _claude_hooks

    monkeypatch.delenv("AXOR_SANDBOX", raising=False)
    assert "sandbox" not in json.loads(_claude_hooks())       # a laptop session: as before
    monkeypatch.setenv("AXOR_SANDBOX", "1")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    settings = json.loads(_claude_hooks())
    assert settings["sandbox"]["enabled"] and not settings["sandbox"]["allowUnsandboxedCommands"]
    assert settings["sandbox"]["failIfUnavailable"]
    assert "Read(~/.claude/**)" in settings["permissions"]["deny"]
    assert settings["sandbox"]["filesystem"]["denyRead"] == ["~/.claude", "~/.axor"]
    assert {"Read(~/.axor/**)", "Edit(~/.axor/**)"} <= set(settings["permissions"]["deny"])
    assert settings["hooks"]["PreToolUse"]


def test_k1_an_absolute_config_folder_is_denied_as_absolute(monkeypatch):
    import json

    from axor_wrap.agents.runners import _claude_hooks

    monkeypatch.setenv("AXOR_SANDBOX", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/srv/seat")
    settings = json.loads(_claude_hooks())
    assert "Read(//srv/seat/**)" in settings["permissions"]["deny"]
    assert settings["sandbox"]["filesystem"]["denyRead"] == ["/srv/seat", "~/.axor"]


def test_o2_the_org_ceiling_caps_the_swarm_on_the_signer(world, tmp_path):
    owner, signer, *_ = world
    ceiling = keys.sign_ceiling(owner, {"max_replicas_per_lane": 1}, 1)
    # the operator's key is not the org's admin: its ceiling is not the org's
    body = {**ceiling["doc"]["body"], "seq": 2, "ceiling": {"max_replicas_per_lane": 0}}
    forged = {"doc": fo.sign(body, owner["sk"]["operator"]),
              "chain": [owner["certs"]["admin"], owner["certs"]["operator"]]}
    assert signer.take_ceiling(forged)
    assert signer.take_ceiling(ceiling) is None
    assert signer.effective.lanes["answers"].replicas == {"default": 1}
    assert signer.effective.capped == ["answers/default: 2 → 1 replicas"]
    assert "signed" in signer.sign(_spawn())
    assert "beyond replicas" in signer.sign(_spawn("answers/default/1"))["refused"]
    assert signer.take_ceiling(ceiling)                 # not newer
    # a restart takes it again, verified
    again = swarm_run.make_signer(owner, "bot", {"h1": HostInfo("laptops")}, repo="acme/bot",
                                  main_sha=lambda: "a" * 40)
    assert again.effective.lanes["answers"].replicas == {"default": 1}


HOST = ["swarm", "host", "bot", "--name", "h1", "--pool", "laptops"]
RUN = ["program", "run", "bot", "--swarm", "bot", "--check", "true"]


@pytest.mark.parametrize("argv", [HOST, RUN], ids=["host", "program"])
@pytest.mark.parametrize("agent", [["--runtimes", "codex"], ["--agent", "true"]], ids=["runtimes", "agent"])
def test_agents_are_refused_on_windows_before_anything_is_asked(world, monkeypatch, capsys, argv, agent):
    from axor_wrap import cli, connection

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(connection, "plane_url", lambda: pytest.fail("it went on"))
    assert cli.main([*argv, *agent]) == 2
    assert "Windows has none: run axor-wrap and the repository in WSL" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [HOST, RUN], ids=["host", "program"])
def test_a_host_says_at_once_that_the_sandbox_lacks_a_tool(world, monkeypatch, capsys, argv):
    from axor_wrap import cli, connection

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("shutil.which", lambda _tool: None)
    monkeypatch.setattr(connection, "plane_url", lambda: "")
    assert cli.main([*argv, "--runtimes", "codex,claude-code"]) == 2
    assert "apt install bubblewrap socat" in capsys.readouterr().err
    assert cli.main([*argv, "--runtimes", "codex"]) == 2           # it needs neither: it goes on
    assert "not connected" in capsys.readouterr().err


def test_the_other_swarm_commands_still_run_on_windows(world, monkeypatch, capsys):
    from axor_wrap import cli, connection

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(connection, "plane_url", lambda: "")
    assert cli.main(["swarm", "signer", "bot"]) == 2
    assert "not connected" in capsys.readouterr().err


def test_a_locked_signer_is_reset_by_a_person(world, monkeypatch, capsys):
    import json

    from axor_wrap import cli, connection

    monkeypatch.setattr(connection, "plane_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(connection, "ingest_key", lambda: "k")
    path = swarm_run.state_dir("bot") / swarm_run.SIGNER_STATE
    path.write_text("{")
    monkeypatch.setattr("builtins.input", lambda _q: "")
    assert cli.main(["swarm", "reset-signer", "bot"]) == 1 and path.read_text() == "{"
    monkeypatch.setattr("builtins.input", lambda _q: "y")
    assert cli.main(["swarm", "reset-signer", "bot"]) == 0
    assert "forgets which agents it started" in capsys.readouterr().out
    assert json.loads(path.read_text())["attempts"] == {}
    assert cli.main(["swarm", "reset-signer", "other"]) == 2


def test_o2_keys_shows_the_ceiling_in_words():
    lines = keys.describe_ceiling({"max_replicas_per_lane": 5},
                                  {"max_replicas_per_lane": 3, "providers": ["anthropic"]})
    assert "  agents per lane: 3 (was 5)" in lines
    assert "  providers: anthropic (was no cap)" in lines


def test_f1_the_swarm_s_card_verifies_under_the_key_a_peer_declares(world):
    from axor_core.federation import ladder as ld
    from axor_core.federation import org as fo
    from axor_core.federation import swarm_card as sc
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    owner, *_ = world
    spec = keys.sign_spec(owner, "bot", {**SPEC, "peers": {"theirs": {
        "level": "L1", "public_key": "ab" * 32, "receive_lanes": ["answers"]}}}, 2)
    card = swarm_run.swarm_card("bot", {"spec": spec}, endpoint="https://bot.example")
    assert card == swarm_run.swarm_card("bot", {"spec": spec}, endpoint="https://bot.example",
                                        now=card["body"]["issued_at"])   # one key, kept
    assert card["body"]["entry_points"] == {"answers": {"type": "string"}}
    their = sw.parse_spec({**SPEC, "swarm": "theirs", "peers": {"bot": {
        "level": "L2", "governance_attested": True,
        "public_key": fo.public_of(swarm_run.federation_key("bot"))}}}, 1)
    grant = sc.channel(card, "bot", their.peers, now=time.time())
    assert grant.level == ld.L2 and grant.config_hash == ko.digest(spec["doc"]["body"])


def test_pg2_the_signed_spec_s_egress_opens_the_sandbox_to_those_hosts_only(monkeypatch):
    import json

    from axor_wrap.agents.runners import _claude_hooks

    monkeypatch.setenv("AXOR_SANDBOX", "1")
    monkeypatch.setenv("AXOR_EGRESS", "pypi.org,*.npmjs.org,evil.com\"],,")
    allowed = json.loads(_claude_hooks())["sandbox"]["network"]["allowedDomains"]
    assert allowed == ["github.com", "api.github.com", "codeload.github.com", "*.npmjs.org", "pypi.org"]
    # and no other: without it Claude Code asks, and a node's asks are all answered yes
    assert json.loads(_claude_hooks())["sandbox"]["network"]["strictAllowlist"] is True
    monkeypatch.delenv("AXOR_EGRESS")
    assert json.loads(_claude_hooks())["sandbox"]["network"]["allowedDomains"] == \
        ["github.com", "api.github.com", "codeload.github.com"]



TASKS = {**SPEC, "lanes": {"answers": {"replicas": 2}},
         "peers": {"program-auth": {"receive_lanes": ["answers"]}}}


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "base"],
                   check=True)
    return repo, git


def _head(path):
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.mark.parametrize("world", [TASKS], indirect=True)
def test_a_task_lane_runs_an_agent_per_task_each_in_its_own_worktree(world, tmp_path):
    _owner, signer, host, plane, started, _clock = world
    repo, git = _repo(tmp_path)
    host.workdir, host.inbox = repo, Inbox(tmp_path / "inbox.json")
    plane["orders"] = [{"pub": i + 1, "kind": "spawn_order",
                        "signed": signer.sign(_spawn(f"answers/default/{i}"))["signed"]}
                       for i in range(2)]
    host.step()
    assert started == [] and len(host.agents) == 2     # no task: the slots wait, run nothing
    assert {s: x["attempt"] for s, x in plane["reports"][-1]["slots"].items()} == {
        "answers/default/0": 1, "answers/default/1": 1}
    for k in ("k1", "k2", "k3"):
        host.inbox.add(k, "program-auth", "answers", '{"program": "auth", "n": "%s"}' % k)
    plane["orders"] = []
    host.step()
    trees = [Path(p.env["AXOR_WORKTREE"]) for p in started]
    assert len(started) == 2 and len(set(trees)) == 2 and repo not in trees
    subprocess.run([*git, "-C", str(trees[0]), "commit", "-q", "--allow-empty", "-m", "w"],
                   check=True)
    sha = _head(trees[0])
    started[0].code = 0
    host.step()                          # its result, then the next task at once
    [(key, item)] = host.inbox.done()
    assert item["result"]["digest"] == f"git:{sha}"
    assert len(started) == 3 and started[2].env["AXOR_ATTEMPT"] == "1"
    assert Path(started[2].env["AXOR_WORKTREE"]) not in trees
    assert not trees[0].exists()                         # its tree goes, its commit stays
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha]).returncode == 0
    assert _head(repo) != sha                            # the checkout never moves


def test_a_focus_lane_runs_its_focus_in_the_checkout_and_is_respawned_after(world, tmp_path):
    _owner, signer, host, plane, started, _clock = world
    repo, _ = _repo(tmp_path)
    host.workdir, host.inbox = repo, Inbox(tmp_path / "inbox.json")
    plane["orders"] = [{"pub": 1, "kind": "spawn_order", "signed": signer.sign(_spawn())["signed"]}]
    host.step()
    assert started[0].env["AXOR_FOCUS"] == "fix the flaky test"
    assert "AXOR_WORKTREE" not in started[0].env
    started[0].code = 0
    plane["orders"] = []
    host.step()
    assert host.agents == {}                             # the plane respawns it, as before
