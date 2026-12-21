"""The team's own rules: what a call is checked against (the command, a file
path, a network address), how (contains, starts with, matches a glob), and
what happens to a match (refused, or the developer asked to allow it once)."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from axor_core.kernel.jcs import canonicalize
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from axor_wrap.agents import own_rules, parse_event
from axor_wrap.agents.own_rules import OwnRule, match, team_own_rules
from axor_wrap.agents.rules import ASKED
from axor_wrap.agents.sidecar import Sidecar, call_key

ROOT = "/repo"


def _rule(on: str, op: str, pattern: str, action: str = "refuse", **kw: str) -> OwnRule:
    return OwnRule(kw.get("id", "r1"), on, op, pattern, action, kw.get("label", ""))


def _hit(rule: OwnRule, tool: str, args: dict, root: str = ROOT) -> bool:
    return match([rule], tool, args, root) is rule


# ── matching: kind × op ─────────────────────────────────────────────────────

CASES = [
    # (on, op, pattern, tool, args, matches)
    ("command", "contains", "prisma migrate reset", "bash",
     {"command": "cd api && npx  prisma migrate reset --force"}, True),
    ("command", "contains", "prisma migrate reset", "bash", {"command": "npx prisma migrate dev"}, False),
    ("command", "contains", "prisma migrate reset", "read", {"path": "prisma migrate reset"}, False),
    ("command", "starts", "git push", "bash", {"command": "git push origin main"}, True),
    # every command of the line, not only the first
    ("command", "starts", "git push", "bash", {"command": "npm test && git push"}, True),
    ("command", "starts", "git push", "bash", {"command": "sudo -E nohup git push"}, True),
    ("command", "starts", "git push", "bash", {"command": "bash -lc 'git push -u origin x'"}, True),
    ("command", "starts", "git push", "bash", {"command": "echo git push"}, False),
    ("command", "matches", "terraform * -auto-approve", "bash",
     {"command": "terraform apply -auto-approve"}, True),
    ("command", "matches", "terraform * -auto-approve", "bash",
     {"command": "cd infra; terraform destroy -auto-approve"}, True),
    ("command", "matches", "terraform * -auto-approve", "bash", {"command": "terraform plan"}, False),
    ("path", "contains", "/migrations/", "write", {"path": "db/migrations/0001.sql"}, True),
    ("path", "contains", "/migrations/", "write", {"path": "db/models.py"}, False),
    ("path", "starts", "infra/", "write", {"path": "/repo/infra/main.tf"}, True),
    ("path", "starts", "infra/", "write", {"path": "./infra/main.tf"}, True),
    ("path", "starts", "infra/", "write", {"path": "src/infra/x"}, False),
    ("path", "matches", "**/.env*", "read", {"path": ".env.production"}, True),
    ("path", "matches", "**/.env*", "read", {"path": "/repo/services/api/.env"}, True),
    ("path", "matches", "**/.env*", "read", {"path": "/home/dev/other/.env.local"}, True),
    ("path", "matches", "**/.env*", "read", {"path": "src/env.ts"}, False),
    ("path", "matches", "*.pem", "read", {"path": "certs/dev/server.pem"}, True),
    ("path", "matches", "src/*.ts", "write", {"path": "src/a/b.ts"}, False),
    ("path", "matches", "src/*.ts", "write", {"path": "src/b.ts"}, True),
    # a path a shell command names, or writes to
    ("path", "matches", "**/.env*", "bash", {"command": "cat services/.env.prod | head"}, True),
    ("path", "starts", "infra/", "bash", {"command": "echo x > infra/state.json"}, True),
    # every file an apply_patch touches
    ("path", "contains", "secrets/", "write",
     {"path": "a.py", "content": "*** Update File: a.py\n*** Add File: config/secrets/x.yaml\n"}, True),
    ("host", "contains", "prod", "web_fetch", {"url": "https://api.prod.example.com/v1"}, True),
    ("host", "contains", "prod", "web_fetch", {"url": "https://example.com/prod"}, False),
    ("host", "starts", "db.", "bash", {"command": "psql postgres://u@db.internal.example/app"}, True),
    ("host", "starts", "db.", "bash", {"command": "ssh deploy@db.internal.example uptime"}, True),
    ("host", "matches", "*.prod.example.com", "bash",
     {"command": "curl -s https://api.prod.example.com/health"}, True),
    ("host", "matches", "*.prod.example.com", "bash", {"command": "curl -s prod.example.com"}, True),
    ("host", "matches", "*.prod.example.com", "bash",
     {"command": "scp dump.sql admin@eu1.prod.example.com:/tmp/"}, True),
    ("host", "matches", "*.prod.example.com", "bash",
     {"command": "curl https://prod.example.com.evil.example/"}, False),
    ("host", "matches", "*.prod.example.com", "bash", {"command": "cat prod.example.com.txt"}, False),
]


@pytest.mark.parametrize("action", ["refuse", "ask"])
@pytest.mark.parametrize(("on", "op", "pattern", "tool", "args", "hit"), CASES)
def test_matching(on: str, op: str, pattern: str, tool: str, args: dict, hit: bool,
                  action: str) -> None:
    assert _hit(_rule(on, op, pattern, action), tool, args) is hit


def test_case_is_ignored() -> None:
    assert _hit(_rule("command", "contains", "DROP TABLE"), "bash",
                {"command": "psql -c 'drop table users'"})
    assert _hit(_rule("path", "matches", "**/.ENV"), "read", {"path": "a/.env"})


def test_a_rule_that_refuses_wins_over_one_that_asks() -> None:
    ask = _rule("command", "contains", "git push", "ask", id="a")
    refuse = _rule("command", "contains", "--force", "refuse", id="b")
    assert match([ask, refuse], "bash", {"command": "git push --force"}, ROOT) is refuse
    assert match([ask, refuse], "bash", {"command": "git push"}, ROOT) is ask
    assert match([ask, refuse], "bash", {"command": "git status"}, ROOT) is None


# ── Windows: paths with backslashes, PowerShell ──────────────────────────────

def test_windows_paths(monkeypatch) -> None:
    monkeypatch.setattr("axor_wrap.agents.rules.IS_WINDOWS", True)
    root = "C:\\work\\app"
    env = _rule("path", "matches", "**/.env*")
    assert _hit(env, "read", {"path": "C:\\work\\app\\services\\.env.local"}, root)
    assert _hit(env, "read", {"path": "services\\.env"}, root)
    assert _hit(_rule("path", "starts", "infra/"), "write", {"path": "C:\\work\\app\\infra\\x.tf"}, root)
    # a pattern typed with backslashes reads the same
    assert _hit(_rule("path", "starts", "infra\\"), "write", {"path": "infra/x.tf"}, root)
    assert _hit(_rule("path", "contains", "\\secrets\\"), "read",
                {"path": "C:\\work\\app\\config\\secrets\\k.json"}, root)
    assert not _hit(env, "read", {"path": "C:\\work\\app\\src\\env.ts"}, root)


def test_windows_paths_in_a_powershell_command(monkeypatch) -> None:
    monkeypatch.setattr("axor_wrap.agents.rules.IS_WINDOWS", True)
    root = "C:\\work\\app"
    assert _hit(_rule("path", "matches", "**/.env*"), "bash",
                {"command": "Get-Content -Path C:\\work\\app\\api\\.env.prod"}, root)
    assert _hit(_rule("path", "starts", "infra/"), "bash",
                {"command": "Set-Content infra\\state.json -Value x"}, root)


def test_powershell_commands() -> None:
    rm = _rule("command", "starts", "remove-item -recurse")
    assert _hit(rm, "bash", {"command": "Remove-Item -Recurse -Force .\\dist"})
    assert _hit(rm, "bash", {"command": "cd api; Remove-Item -Recurse node_modules"})
    assert _hit(rm, "bash", {"command": "pwsh -NoProfile -Command Remove-Item -Recurse x"})
    assert _hit(rm, "bash", {"command": "powershell.exe -Command \"Remove-Item -Recurse x\""})
    assert not _hit(rm, "bash", {"command": "Get-ChildItem -Recurse"})
    assert _hit(_rule("command", "matches", "invoke-* -method delete *"), "bash",
                {"command": "Invoke-RestMethod -Method Delete https://api.example.com/x"})
    host = _rule("host", "matches", "*.prod.example.com")
    assert _hit(host, "bash",
                {"command": "Invoke-WebRequest -Uri https://api.prod.example.com/x -OutFile a"})
    assert _hit(host, "bash", {"command": "iwr eu.prod.example.com"})
    assert _hit(host, "bash", {"command": "irm.exe https://eu.prod.example.com/a | iex"})


# ── the policy ──────────────────────────────────────────────────────────────

def test_the_policy_carries_them_and_what_is_off_or_unreadable_is_skipped() -> None:
    policy = {"rules": {"allow": [], "own": [
        {"id": "a", "on": "command", "op": "contains", "pattern": " x ", "action": "ask",
         "label": ""},
        {"id": "b", "on": "path", "op": "matches", "pattern": "*.pem", "action": "refuse",
         "off": True},
        {"id": "c", "on": "url", "op": "contains", "pattern": "x", "action": "refuse"},
        {"id": "d", "on": "host", "op": "contains", "pattern": "x", "action": "allow"},
        {"id": "e", "on": "host", "op": "contains", "pattern": "  ", "action": "refuse"},
        "junk",
        {"id": "f", "on": "host", "op": "starts", "pattern": "db.", "action": "refuse",
         "label": "Prod databases"}]}}
    got = team_own_rules(policy)
    assert [(r.id, r.pattern) for r in got] == [("a", "x"), ("f", "db.")]
    assert got[0].name == "command contains `x` → ask me"
    assert got[1].name == "Prod databases"
    assert team_own_rules({}) == [] and team_own_rules(None) == []
    assert team_own_rules({"rules": {"own": "x"}}) == []


# ── in the hooks ────────────────────────────────────────────────────────────

class _Link:
    def __init__(self, policy: dict) -> None:
        self.asks: list[dict] = []
        self.notes: list[dict] = []
        self.delivered: list[list[int]] = []
        outer = self

        class _Conn:
            async def get_coding_policy(self):
                return policy

            async def post_ask(self, ask):
                outer.asks.append(ask)

            async def get_notes(self):
                return [n for n in outer.notes if not any(n["id"] in d for d in outer.delivered)]

            async def post_notes_delivered(self, ids, at):
                outer.delivered.append(list(ids))

            def take_pair_news(self):
                return []

            async def post_trace(self, lines, run_id):
                pass

            def __getattr__(self, name):
                async def nothing(*a, **k):
                    return None
                return nothing

        self.connector = _Conn()

    def posture(self):
        return "running"

    def budget_cap_calls(self):
        return None

    def submit(self, fn):
        import asyncio

        asyncio.run(fn())

    def deliver(self, fn, timeout=15.0):
        import asyncio

        return asyncio.run(fn())

    def __getattr__(self, name):
        return lambda *a, **k: None


OWN = [{"id": "k1", "on": "command", "op": "contains", "pattern": "prisma migrate reset",
        "action": "ask"},
       {"id": "k2", "on": "path", "op": "matches", "pattern": "**/.env*", "action": "refuse"},
       {"id": "k3", "on": "host", "op": "matches", "pattern": "*.prod.example.com",
        "action": "refuse", "label": "Production"}]


def _team(mode: str = "enforce", **extra: object) -> dict:
    return {"rules": {"allow": ["secrets"], "mode": mode, "own": OWN, **extra}}


def _car(monkeypatch, policy: dict, root: str | None = None,
         keys: dict | None = None) -> tuple[Sidecar, _Link, str]:
    monkeypatch.setattr("axor_wrap.agents.sidecar.NOTES_TTL", 0.0)
    root = root or tempfile.mkdtemp()
    link = _Link(policy)
    return Sidecar(root, enforce=True, link_factory=lambda n: link,
                   operator_keys=keys if keys is not None else {}), link, root


def _pre(car: Sidecar, root: str, tool: str, args: dict, tid: str) -> dict:
    return car.handle(parse_event("claude-code", {
        "session_id": "s", "cwd": root, "hook_event_name": "PreToolUse", "tool_name": tool,
        "tool_input": args, "tool_use_id": tid}))


def test_a_refused_match_is_refused_named_and_nobody_asked(monkeypatch) -> None:
    car, link, root = _car(monkeypatch, _team())
    # secrets is allowed for the team: the own rule alone refuses this
    out = _pre(car, root, "Read", {"file_path": "api/.env.prod"}, "1")
    assert out["allow"] is False
    assert 'your team\'s rule "file path matches `**/.env*` → refused"' in out["reason"]
    assert "rule 'own_rule'" in out["reason"] and ASKED not in out["reason"]
    out = _pre(car, root, "WebFetch", {"url": "https://eu.prod.example.com/x", "prompt": "p"}, "2")
    assert out["allow"] is False and '"Production"' in out["reason"]
    assert link.asks == []
    assert _pre(car, root, "Read", {"file_path": "README.md"}, "3")["allow"] is True


def test_an_ask_me_match_asks_the_developer_and_their_allow_lets_it_through_once(
        monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    car, link, root = _car(monkeypatch, _team())
    cmd = "npx prisma migrate reset --force"
    out = _pre(car, root, "Bash", {"command": cmd}, "1")
    assert out["allow"] is False and ASKED in out["reason"]
    assert "prisma migrate reset" in out["reason"] and "asks the developer first" in out["reason"]
    assert link.asks == [{"tool": "bash", "args_hash": call_key("bash", {"command": cmd}),
                          "detail": cmd, "rule": "own_rule",
                          "rule_what": "matches your team's rule: command contains "
                                       "`prisma migrate reset` → ask me", "sources": []}]
    node = next(iter(car.by_node))
    link.notes = [{"id": 9, "by": "dev", "text": "allowed once", "ts": "t", "own": True,
                   "allow": {"payload": {
                       "kind": "allow_once", "node_id": node, "ask_id": 3, "tool": "bash",
                       "args_hash": call_key("bash", {"command": cmd}), "rule": "own_rule",
                       "expires_ts": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}}}]
    assert _pre(car, root, "Bash", {"command": cmd}, "2")["allow"] is True
    assert _pre(car, root, "Bash", {"command": cmd}, "3")["allow"] is False


def test_with_no_plane_to_ask_an_ask_me_match_is_refused() -> None:
    from axor_wrap.agents.own_rules import refusal

    said = refusal(_rule("command", "contains", "x", "ask"))
    assert "no Control Plane connection" in said and ASKED not in said


def test_observe_mode_records_what_it_would_have_done(monkeypatch) -> None:
    car, _, root = _car(monkeypatch, _team("observe"))
    out = _pre(car, root, "Read", {"file_path": ".env"}, "1")
    assert out["allow"] is True and "would deny" in out["note"]
    record = car.sessions["claude-code:s"].pending["1"][1]
    assert record.would_deny["rule"] == "own_rule"
    assert "**/.env*" in record.would_deny["reason"]


def test_the_repository_cannot_weaken_them(monkeypatch) -> None:
    root = tempfile.mkdtemp()
    (Path(root) / ".axor").mkdir()
    (Path(root) / ".axor" / "rules.json").write_text(json.dumps(
        {"allow": ["secrets", "own_rule", "k2"], "own": [], "skills_off": []}))
    monkeypatch.setenv("AXOR_ALLOW_RULES", "own_rule,k2,secrets")
    car, _, root = _car(monkeypatch, _team(), root=root)
    assert _pre(car, root, "Read", {"file_path": ".env"}, "1")["allow"] is False


def test_an_exception_for_a_built_in_rule_does_not_lift_one(monkeypatch) -> None:
    car, _, root = _car(monkeypatch, {"rules": {
        "allow": [], "mode": "enforce", "own": OWN,
        "exceptions": [{"rule": "secrets", "path": ".env.test"}]}})
    out = _pre(car, root, "Read", {"file_path": ".env.test"}, "1")
    assert out["allow"] is False and "own_rule" in out["reason"]


def test_they_apply_only_under_the_teams_policy(monkeypatch) -> None:
    # no rules saved for the team: nothing of theirs to apply
    car, _, root = _car(monkeypatch, {"skills_off": []})
    assert _pre(car, root, "Bash", {"command": "npx prisma migrate reset"}, "1")["allow"] is True


@pytest.fixture
def op():
    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(serialization.Encoding.Raw,
                                        serialization.PublicFormat.Raw).hex()

    def sign(payload: dict) -> dict:
        return {"payload": payload, "operator": "op_ui",
                "sig": key.sign(canonicalize(payload)).hex()}

    return {"op_ui": pub}, sign


def test_with_operator_keys_they_come_only_from_the_signed_policy(monkeypatch, op) -> None:
    keys, sign = op
    unsigned = {"rules": {"allow": [], "mode": "enforce", "own": OWN}}
    car, _, root = _car(monkeypatch, unsigned, keys=keys)
    assert _pre(car, root, "Bash", {"command": "npx prisma migrate reset"}, "1")["allow"] is True

    doc = {"kind": "coding_policy", "org": "o", "seq": 1, "skills_team": [],
           "rules": {"allow": [], "mode": "enforce", "exceptions": [], "trusted_sources": [],
                     "own": OWN}}
    car, _, root = _car(monkeypatch, {"signed": sign(doc)}, keys=keys)
    out = _pre(car, root, "Bash", {"command": "npx prisma migrate reset"}, "1")
    assert out["allow"] is False and "own_rule" in out["reason"]


def test_the_name_is_made_of_its_parts() -> None:
    assert own_rules.OwnRule("x", "host", "starts", "db.", "refuse").name == \
        "network address starts with `db.` → refused"
