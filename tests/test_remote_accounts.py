"""A laptop's agent accounts: found on disk, hooked, named on each session,
and the one a new session from the phone starts with. A temporary home only."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from axor_wrap.agents.events import parse_event
from axor_wrap.remote import accounts, profiles, registry, terminal
from axor_wrap.remote.host import Host

REAL_REPORT = accounts.report      # conftest stands it in for every other test
REAL_TRUST = accounts.trust_folder  # and this one


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv(profiles.ENV_FILE, str(tmp_path / "profiles.json"))
    (home / ".claude").mkdir()
    (home / ".claude-work").mkdir()
    (home / ".claude-work" / ".credentials.json").write_text("{}")
    (home / ".claude-old").mkdir()           # no config in it: not an account
    (home / ".codex").mkdir()
    return home


def _ids(found: list[dict]) -> list[str]:
    return [a["id"] for a in found]


def test_every_claude_config_folder_is_an_account(home: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "rogii-claude"
    elsewhere.mkdir()
    found = accounts.detect(home, {"CLAUDE_CONFIG_DIR": str(elsewhere)})
    assert _ids(found) == ["claude-code:.claude", "claude-code:.claude-work",
                           "claude-code:rogii-claude", "codex:.codex"]
    assert [a["name"] for a in found] == ["personal", "work", "rogii-claude", "personal"]
    assert [a["standard"] for a in found] == [True, False, False, True]
    # the heartbeat says no folder, no email, no key
    assert set(accounts.wire(found)[1]) == {"id", "agent", "name", "standard", "skills"}
    # CLAUDE_CONFIG_DIR naming a folder already found is not a second account
    assert len(accounts.detect(home, {"CLAUDE_CONFIG_DIR": str(home / ".claude-work")})) == 3


def test_each_account_says_the_skills_in_its_own_folder(home: Path, tmp_path: Path) -> None:
    def skill(folder: Path, name: str, md: str = "SKILL.md") -> None:
        (folder / "skills" / name).mkdir(parents=True)
        (folder / "skills" / name / md).write_text(f"# {name}")

    skill(home / ".claude", "test-first")
    skill(home / ".claude", "review")
    skill(home / ".claude", "notes", md="README.md")     # no SKILL.md: not a skill
    (home / ".claude" / "skills" / ".hidden").mkdir()
    skill(home / ".claude-work", "jira-triage")
    skill(home / ".codex", "lint-fix")
    elsewhere = tmp_path / "rogii-claude"
    skill(elsewhere, "release-notes")
    said = {a["id"]: a["skills"] for a in accounts.wire(
        accounts.detect(home, {"CLAUDE_CONFIG_DIR": str(elsewhere)}))}
    assert said == {"claude-code:.claude": ["review", "test-first"],
                    "claude-code:.claude-work": ["jira-triage"],
                    "claude-code:rogii-claude": ["release-notes"],
                    "codex:.codex": ["lint-fix"]}
    # and the heartbeat carries them
    assert {a["id"]: a["skills"] for a in REAL_REPORT()}["claude-code:.claude"] == ["review", "test-first"]


def test_a_session_belongs_to_the_account_its_hooks_saw(home: Path) -> None:
    found = accounts.detect(home, {})
    work = profiles.inputs({"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude-work")})
    own = profiles.inputs({"HOME": str(home)})
    assert accounts.of_session("claude-code", work, found) == "claude-code:.claude-work"
    assert accounts.of_session("claude-code", own, found) == "claude-code:.claude"
    assert accounts.of_session("codex", own, found) == "codex:.codex"
    gone = profiles.inputs({"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude-x")})
    assert accounts.of_session("claude-code", gone, found) is None


def test_hooks_go_into_every_accounts_folder_keeping_its_settings(home: Path) -> None:
    from axor_wrap.agents.install import MCP_NAME, has_hooks, install

    work = home / ".claude-work"
    (work / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "a@b.c"}}))
    (work / "settings.json").write_text(json.dumps({"model": "opus", "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}))
    found = accounts.detect(home, {})
    # the heartbeat writes nothing for an agent never connected here
    assert REAL_REPORT() and not has_hooks("claude-code", home, config_dir=work)
    install("claude-code", home, user=True)             # connect: the agent's own folder
    REAL_REPORT()                                       # the next heartbeat: the others too
    settings = json.loads((work / "settings.json").read_text())
    assert settings["model"] == "opus"
    assert [h["hooks"][0]["command"] for h in settings["hooks"]["Stop"]][0] == "say done"
    assert has_hooks("claude-code", home, config_dir=work)
    state = json.loads((work / ".claude.json").read_text())
    assert MCP_NAME in state["mcpServers"] and state["oauthAccount"]
    before = (work / "settings.json").read_text()
    accounts.install_hooks([a for a in found if a["agent"] == "claude-code"])  # idempotent
    assert (work / "settings.json").read_text() == before
    assert not (home / ".claude-old" / "settings.json").exists()
    assert not has_hooks("codex", home, user=True)      # codex was not connected


def test_connect_hooks_every_account_of_an_agent_on_path(home: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import cli
    from axor_wrap.agents import install

    monkeypatch.setattr(install, "agent_on_path", lambda a: a == "claude-code")
    monkeypatch.setattr(cli, "_repos_here", lambda: [])
    cli._install_hooks()  # noqa: SLF001
    assert install.has_hooks("claude-code", home, user=True)
    assert install.has_hooks("claude-code", home, config_dir=home / ".claude-work")
    # no .claude.json there: none is made (it would start Claude Code's onboarding)
    assert not (home / ".claude-work" / ".claude.json").exists()
    assert not (home / ".codex" / "hooks.json").exists()


# ── the host ─────────────────────────────────────────────────────────────────
class _Plane:
    def __init__(self, commands: list[dict]) -> None:
        self.posted: list[dict] = []
        self.commands = commands

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up"):
            self.posted.extend(body["frames"])
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": out[-1]["seq"] if out else 0}
        return {}


class _Spawner:
    conf: dict = {}

    def __init__(self) -> None:
        self.spawned: list[tuple] = []

    def choose(self, asked: object, recent: object) -> str:
        return "wezterm"

    def spawn(self, name: str, agent: str, cwd: str, argv: list, env: dict, panes: list) -> None:
        self.spawned.append((agent, argv, env))


def test_the_host_names_each_sessions_account_and_starts_one_with_it(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "backends", lambda: [])
    found = accounts.detect(home, {})
    registry.record(parse_event("claude-code", {"hook_event_name": "UserPromptSubmit",
                                                "session_id": "w1", "cwd": "/w"}),
                    {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude-work")})
    registry.record(parse_event("claude-code", {"hook_event_name": "UserPromptSubmit",
                                                "session_id": "p1", "cwd": "/p"}),
                    {"HOME": str(home)})
    plane = _Plane([
        {"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": "/w", "prompt": "",
         "account": "claude-code:.claude-work"},
        {"seq": 2, "type": "spawn", "agent": "claude-code", "cwd": "/p", "prompt": "",
         "account": "claude-code:.claude"},
        {"seq": 3, "type": "spawn", "agent": "claude-code", "cwd": "/p", "prompt": "",
         "account": "claude-code:.claude-gone"},
        {"seq": 4, "type": "spawn", "agent": "codex", "cwd": "/p", "prompt": "",
         "account": "claude-code:.claude-work"},
    ])
    spawner = _Spawner()
    host = Host(plane, machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: found, isdir=lambda p: True, spawner=spawner)
    by_id = {s["id"]: s for s in host.snapshot()}
    assert by_id["claude-code:w1"]["account"] == "claude-code:.claude-work"
    assert by_id["claude-code:p1"]["account"] == "claude-code:.claude"
    assert by_id["claude-code:w1"]["profile"] == profiles.DEFAULT      # no profiles.json needed
    results = host.poll_inbox()
    assert [r["ok"] for r in results] == [True, True, False, False]
    assert [env for _, _, env in spawner.spawned] == [
        {"CLAUDE_CONFIG_DIR": str(home / ".claude-work")}, {}]
    assert "no account 'claude-code:.claude-gone'" in results[2]["error"]
    assert "personal, work" in results[2]["error"]
    assert "not a codex account" in results[3]["error"]


def test_the_daemons_heartbeat_reports_the_accounts(home: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import worker

    monkeypatch.setattr(accounts, "report", REAL_REPORT)
    sent: list[dict] = []
    worker.Worker(lambda m, p, b: sent.append(b) or {}, None, plane_url="https://p.test",
                  key="k", kinds=[], machine="h-1").heartbeat()
    assert [a["id"] for a in sent[0]["accounts"]] == [
        "claude-code:.claude", "claude-code:.claude-work", "codex:.codex"]


# ── the folder picked on the phone is trusted, the home folder refused ───────
def test_a_spawn_marks_its_folder_trusted_in_the_accounts_own_config(
        home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Code asks "Is this a project you trust?" in a folder its config
    has no ``projects[<path>].hasTrustDialogAccepted`` for, and nobody at the
    laptop answers: the spawn writes that answer into the config the session
    starts with (CLAUDE_CONFIG_DIR's .claude.json, else ~/.claude.json),
    keeping all else. Codex: ``[projects."<path>"] trust_level``."""
    monkeypatch.setattr(accounts, "trust_folder", REAL_TRUST)
    monkeypatch.setattr(terminal, "backends", lambda: [])
    import os

    def claude_key(p: Path) -> str:
        return os.path.realpath(p).replace("\\", "/") if os.name == "nt" else os.path.realpath(p)

    def codex_key(p: Path) -> str:
        real = os.path.realpath(p)
        return real[0].lower() + real[1:] if os.name == "nt" and real[1:2] == ":" else real

    api, web = tmp_path / "work" / "api", tmp_path / "work" / "web"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    api.mkdir(parents=True)
    web.mkdir()
    own = {"numStartups": 3, "oauthAccount": {"emailAddress": "a@b.c"},
           "projects": {"/elsewhere": {"allowedTools": ["Bash"], "hasTrustDialogAccepted": True}}}
    (home / ".claude.json").write_text(json.dumps(own))
    (home / ".claude-work" / ".claude.json").write_text(json.dumps({"userID": "w"}))
    (home / ".codex" / "config.toml").write_text(
        f'model = "o3"\n\n[projects.{json.dumps(codex_key(elsewhere))}]\ntrust_level = "untrusted"\n')
    found = accounts.detect(home, {})
    spawner = _Spawner()
    host = Host(_Plane([
        {"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": str(api), "prompt": "",
         "account": "claude-code:.claude-work"},
        {"seq": 2, "type": "spawn", "agent": "claude-code", "cwd": str(web), "prompt": "",
         "account": "claude-code:.claude"},
        {"seq": 3, "type": "spawn", "agent": "codex", "cwd": str(web), "prompt": "",
         "account": "codex:.codex"},
        {"seq": 4, "type": "spawn", "agent": "codex", "cwd": str(elsewhere), "prompt": "",
         "account": "codex:.codex"},
    ]), machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None,
        load_accounts=lambda: found, isdir=lambda p: True, spawner=spawner)
    assert [r["ok"] for r in host.poll_inbox()] == [True] * 4

    work = json.loads((home / ".claude-work" / ".claude.json").read_text())
    assert work == {"userID": "w", "projects": {claude_key(api): {"hasTrustDialogAccepted": True}}}
    personal = json.loads((home / ".claude.json").read_text())
    assert personal == {**own, "projects": {**own["projects"],
                                            claude_key(web): {"hasTrustDialogAccepted": True}}}
    import tomllib

    codex = tomllib.loads((home / ".codex" / "config.toml").read_text())
    assert codex == {"model": "o3", "projects": {codex_key(elsewhere): {"trust_level": "untrusted"},
                                                 codex_key(web): {"trust_level": "trusted"}}}


def test_a_missing_claude_config_is_not_made(home: Path, tmp_path: Path) -> None:
    """No .claude.json: none is made (it is Claude Code's whole state)."""
    REAL_TRUST("claude-code", str(tmp_path), {"CLAUDE_CONFIG_DIR": str(home / ".claude-work")})
    REAL_TRUST("claude-code", str(tmp_path), {})
    assert not (home / ".claude-work" / ".claude.json").exists()
    assert not (home / ".claude.json").exists()


def test_a_spawn_in_the_home_folder_or_a_drives_root_is_refused(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Code asks again for the home folder every time (it never records
    that trust): a session there would wait on a prompt nobody answers."""
    monkeypatch.setattr(accounts, "trust_folder", REAL_TRUST)
    monkeypatch.setattr(terminal, "backends", lambda: [])
    (home / ".claude.json").write_text("{}")
    spawner = _Spawner()
    host = Host(_Plane([
        {"seq": 1, "type": "spawn", "agent": "claude-code", "cwd": str(home), "prompt": ""},
        {"seq": 2, "type": "spawn", "agent": "claude-code", "cwd": "~", "prompt": ""},
        {"seq": 3, "type": "spawn", "agent": "codex", "cwd": str(home) + "/", "prompt": ""},
        {"seq": 4, "type": "spawn", "agent": "claude-code", "cwd": "/", "prompt": ""},
    ]), machine="h-test", backends=[], plaintext=True, load_profiles=lambda: None,
        load_accounts=lambda: [], isdir=lambda p: True, spawner=spawner)
    for sid, cwd in (("h1", str(home)), ("p1", str(home / "api"))):
        registry.record(parse_event("claude-code", {"hook_event_name": "UserPromptSubmit",
                                                    "session_id": sid, "cwd": cwd}),
                        {"HOME": str(home)})
    # the phone leaves a session's folder out of New session when it is the home
    assert {s["session_id"]: s["home_folder"] for s in host.snapshot()} == {
        "h1": True, "p1": False}
    results = host.poll_inbox()
    assert [r["ok"] for r in results] == [False] * 4
    assert all("pick a project folder" in r["error"] for r in results)
    assert spawner.spawned == []
    assert json.loads((home / ".claude.json").read_text()) == {}
