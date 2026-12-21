"""Qwen Code as a third wrapped agent (``qwen-code``, the ``qwen`` CLI): its
hooks, its tool names under the same rules, its transcript in the phone's
chat, its permission and question dialogs as buttons, its accounts, a tree
node run non-interactively, and a provider account (Qwen / Model Studio)
starting it on the provider's OpenAI-compatible endpoint. The screens and the
transcript lines are what Qwen Code 0.29.4 wrote in a live run against a fake
OpenAI-compatible server (no real key)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap import issued
from axor_wrap import worker as w
from axor_wrap.agents import install as inst
from axor_wrap.agents import runners, skills, taxonomy, team_skills
from axor_wrap.agents.events import parse_event, render_decision
from axor_wrap.agents.rules import check_call
from axor_wrap.agents.sidecar import Sidecar, _said
from axor_wrap.agents.tree import TreeSpecError, parse_tree
from axor_wrap.remote import accounts, profiles, prompts, providers, registry, terminal, transcript
from axor_wrap.remote.devices import HostKey
from axor_wrap.remote.host import AGENT_BINARIES, Host
from tests.test_agents import pre

REAL_TRUST = accounts.trust_folder  # conftest stands it in for every test
SCREENS = Path(__file__).parent / "fixtures" / "screens"
KEY = "sk-fake-qwen-key-for-tests-000000000000"
MACHINE = "h-test"
ACCOUNT_ID = "claude-code:provider-qwen-a1b2c3"
SID = "943512c6-96a8-4179-904d-07be20b3c8fc"
TRANSCRIPT = [
    {"uuid": "u1", "type": "user", "timestamp": "2026-12-06T14:43:49Z",
     "message": {"role": "user", "parts": [{"text": "run echo"}]}},
    {"uuid": "s1", "type": "system", "subtype": "permission_context_snapshot",
     "message": {"role": "user", "parts": [{"text": "<system-reminder>\nEffective"}]}},
    {"uuid": "a1", "type": "assistant", "model": "qwen3-coder-plus",
     "message": {"role": "model", "parts": [
         {"text": "thinking it over", "thought": True},
         {"functionCall": {"id": "call_1", "name": "run_shell_command",
                           "args": {"command": "echo hello-from-qwen", "is_background": False,
                                    "description": "say hello"}}}]}},
    {"uuid": "r1", "type": "tool_result", "toolCallResult": {"callId": "call_1",
                                                              "status": "success"},
     "message": {"role": "user", "parts": [{"functionResponse": {
         "id": "call_1", "name": "run_shell_command",
         "response": {"output": "Command: echo hello-from-qwen\nExit Code: 0"}}}]}},
    {"uuid": "r2", "type": "tool_result", "toolCallResult": {"callId": "call_2",
                                                              "status": "error"},
     "message": {"role": "user", "parts": [{"functionResponse": {
         "id": "call_2", "name": "read_file",
         "response": {"error": "axor: this call reads secrets"}}}]}},
    {"uuid": "a2", "type": "assistant", "model": "qwen3-coder-plus",
     "message": {"role": "model", "parts": [{"text": "All done: the tool answered."}]}},
]


def _hook(event: str, **more: object) -> dict:
    return {"session_id": SID, "cwd": "/repo", "hook_event_name": event,
            "transcript_path": f"/home/ada/.qwen/projects/-repo/chats/{SID}.jsonl",
            "permission_mode": "default", **more}


# ── hooks: where they go, which events, how they are answered ────────────────
def test_install_writes_the_hooks_and_axor_pair_in_qwen_codes_settings(tmp_path: Path) -> None:
    path = inst.install("qwen-code", tmp_path)
    assert path == tmp_path / ".qwen" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["hooks"]) == {"PreToolUse", "PostToolUse", "PostToolUseFailure",
                                  "UserPromptSubmit", "Stop", "SessionStart", "SessionEnd",
                                  "SubagentStart", "SubagentStop", "Notification"}
    assert data["hooks"]["PreToolUse"][0]["matcher"] == "*"
    assert "hook qwen-code" in data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    inst.install_mcp("qwen-code", tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["axor_pair"]["args"] == ["-P", "-m", "axor_wrap.agents.pair_mcp"]
    assert "hooks" in data                       # one file: the hooks are kept
    assert inst.has_hooks("qwen-code", tmp_path)
    other = tmp_path / ".qwen-work"
    assert inst.install("qwen-code", tmp_path, user=True, config_dir=other) == \
        other / "settings.json"
    assert inst.mcp_config_path("qwen-code", tmp_path, True, other) == other / "settings.json"
    inst.uninstall("qwen-code", tmp_path)
    assert not inst.has_hooks("qwen-code", tmp_path)


def test_a_qwen_code_event_is_read_like_claude_codes_with_its_own_tool_names() -> None:
    e = parse_event("qwen-code", _hook("PreToolUse", tool_name="read_file",
                                       tool_input={"file_path": "/repo/.env"},
                                       tool_use_id="toolu_1", tool_call_id="call_1"),
                    {"OPENAI_BASE_URL": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                     "OPENAI_MODEL": "qwen3-coder-plus"})
    assert (e.kind, e.tool, e.tool_use_id) == ("pre_tool", "read_file", "toolu_1")
    assert e.transcript_path.endswith(f"{SID}.jsonl")
    assert e.backend == "Qwen · qwen3-coder-plus"
    failed = parse_event("qwen-code", _hook("PostToolUseFailure", tool_name="run_shell_command",
                                            tool_input={"command": "false"}, error="exit 1"))
    assert failed.kind == "post_tool" and failed.tool_response["is_error"] is True
    note = parse_event("qwen-code", _hook(
        "Notification", notification_type="permission_prompt",
        message="Qwen Code needs your permission to use run_shell_command"))
    assert note.kind == "notification"


def test_a_deny_a_stop_and_a_word_to_the_person_are_answered_as_qwen_code_reads_them() -> None:
    e = parse_event("qwen-code", _hook("PreToolUse", tool_name="run_shell_command",
                                       tool_input={"command": "cat .env"}))
    out = json.loads(render_decision(e, {"allow": False, "reason": "secrets", "halt": True})[0])
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["continue"] is False and out["stopReason"] == "secrets"
    stop = parse_event("qwen-code", _hook("Stop", last_assistant_message="done"))
    out = json.loads(render_decision(stop, {"allow": True, "continue_with": "the peer said"})[0])
    assert out == {"decision": "block", "reason": "the peer said"}
    told = json.loads(render_decision(e, {"allow": True, "user_message": "Axor: hi"})[0])
    assert told == {"systemMessage": "Axor: hi"}


@pytest.mark.parametrize(("tool", "args", "want"), [
    ("run_shell_command", {"command": "ls", "is_background": False}, ("bash", {"command": "ls"})),
    ("read_file", {"file_path": "/r/a.py", "offset": 1}, ("read", {"path": "/r/a.py"})),
    ("write_file", {"file_path": "/r/a.py", "content": "x"},
     ("write", {"path": "/r/a.py", "content": "x"})),
    ("edit", {"file_path": "/r/a.py", "old_string": "a", "new_string": "b"},
     ("write", {"path": "/r/a.py", "content": "b"})),
    ("grep_search", {"pattern": "TODO", "path": "/r"}, ("grep", {"pattern": "TODO", "path": "/r"})),
    ("list_directory", {"path": "/r"}, ("grep", {"pattern": "", "path": "/r"})),
    ("web_fetch", {"url": "https://x.example", "prompt": "p"},
     ("web_fetch", {"url": "https://x.example"})),
    ("web_search", {"query": "q"}, ("web_search", {"query": "q"})),
    ("agent", {"description": "d", "prompt": "do it"}, ("delegate", {"prompt": "do it"})),
    ("todo_write", {"todos": []}, ("todo", {})),
])
def test_qwen_codes_tools_in_the_kernels_terms(tool: str, args: dict, want: tuple,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    # the names, read as on Linux (on Windows /r/a.py is R:/a.py: test_windows_drive_paths)
    from axor_wrap.agents import rules

    monkeypatch.setattr(rules, "IS_WINDOWS", False)
    assert taxonomy.canonical("qwen-code", tool, args) == want


def test_axor_rules_refuse_a_secrets_read_in_a_qwen_code_session() -> None:
    tool, args = taxonomy.canonical("qwen-code", "read_file", {"file_path": "/repo/.env"})
    assert check_call(tool, args, "/repo").id == "secrets"
    tool, args = taxonomy.canonical("qwen-code", "run_shell_command", {"command": "cat .env"})
    assert check_call(tool, args, "/repo").id == "secrets"
    car = Sidecar("/repo", enforce=True, link_factory=lambda n: None)
    answer = car.handle(pre("qwen-code", "read_file", {"file_path": "/repo/.env"}))
    assert answer["allow"] is False and "secrets" in answer["reason"]
    # its own settings are agent config: writing them is refused like Claude Code's
    tool, args = taxonomy.canonical("qwen-code", "write_file",
                                    {"file_path": "/repo/.qwen/settings.json", "content": "{}"})
    assert check_call(tool, args, "/repo") is not None


# ── the chat: its transcript ─────────────────────────────────────────────────
def test_the_transcript_reads_as_chat_events(tmp_path: Path) -> None:
    path = tmp_path / f"{SID}.jsonl"
    path.write_bytes("".join(json.dumps(x) + "\n" for x in TRANSCRIPT).encode())
    events = transcript.Reader(str(path), "qwen-code").read()
    assert [(e["role"], e["text"], e["tool"], e["is_error"]) for e in events] == [
        ("user", "run echo", "", False),
        ("tool", "run_shell_command: echo hello-from-qwen", "run_shell_command", False),
        ("tool_result", "Command: echo hello-from-qwen\nExit Code: 0", "", False),
        ("tool_result", "axor: this call reads secrets", "", True),
        ("assistant", "All done: the tool answered.", "", False),
    ]
    assert transcript.topic(str(path), "qwen-code") == "run echo"
    assert transcript.model(str(path)) == "qwen3-coder-plus"
    assert _said(TRANSCRIPT[2]) == ""                       # a thought is not what it said
    assert _said(TRANSCRIPT[-1]) == "All done: the tool answered."


# ── what it asks, as buttons ─────────────────────────────────────────────────
def test_qwen_codes_permission_dialog_is_a_permission_card() -> None:
    screen = (SCREENS / "qwen-approval.txt").read_text(encoding="utf-8")
    calls = [{"tool": "run_shell_command",
              "input": {"command": "touch made-by-qwen.txt", "description": "make a file"}}]
    p = prompts.build("qwen-code:s1", "qwen-code", screen, calls, "run_shell_command")
    assert p["kind"] == "permission" and p["tool"] == "run_shell_command"
    assert p["title"] == "Allow execution of: 'touch'?"
    assert p["detail"] == "touch made-by-qwen.txt\n# make a file"
    assert [(o["key"], o["label"]) for o in p["options"]] == [
        ("1", "Yes, allow once"),
        ("2", "Always allow run 'touch *' commands in this project"),
        ("3", "Always allow run 'touch *' commands for this user"),
        ("4", "No, suggest changes")]
    assert p["options"][3]["text"] is True                  # what to do instead, typed
    assert all(o["key"] in terminal.KEY_BYTES for o in p["options"])


def test_qwen_codes_question_is_a_question_card() -> None:
    screen = (SCREENS / "qwen-ask-question.txt").read_text(encoding="utf-8")
    ask = {"tool": "ask_user_question", "input": {"questions": [{
        "question": "Which date library should we use?", "header": "Library",
        "multiSelect": False, "options": [{"label": "dayjs", "description": "small and fast"},
                                          {"label": "date-fns",
                                           "description": "functional helpers"}]}]}}
    p = prompts.build("qwen-code:s1", "qwen-code", screen, [ask])
    assert (p["kind"], p["title"], p["detail"]) == ("question", "Library",
                                                     "Which date library should we use?")
    assert [(o["key"], o["label"]) for o in p["options"]] == [
        ("1", "dayjs"), ("2", "date-fns"), ("3", "Type something...")]


def test_its_notifications_say_when_it_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path))
    env = {"HOME": str(tmp_path), "QWEN_HOME": str(tmp_path / ".qwen-work")}
    note = parse_event("qwen-code", _hook("Notification", notification_type="permission_prompt"))
    path = registry.record(note, env, message="permission_prompt Qwen Code needs your "
                                              "permission to use run_shell_command")
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["id"] == f"qwen-code:{SID}" and rec["status"] == "permission"
    assert rec["asked_tool"] == "run_shell_command"
    assert rec["profile_inputs"]["qwen_home"] == str(tmp_path / ".qwen-work")
    ask = parse_event("qwen-code", _hook("PreToolUse", tool_name="ask_user_question",
                                         tool_input={"questions": []}))
    registry.record(ask, env)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "asks"


# ── accounts ─────────────────────────────────────────────────────────────────
def test_qwen_code_homes_are_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".qwen").mkdir()
    (tmp_path / ".qwen-work").mkdir()
    (tmp_path / ".qwen-work" / "settings.json").write_bytes(b"{}")
    (tmp_path / ".qwen-empty").mkdir()
    found = [a for a in accounts.detect(tmp_path, {}) if a["agent"] == "qwen-code"]
    assert [(a["id"], a["name"], a["standard"]) for a in found] == [
        ("qwen-code:.qwen", "personal", True), ("qwen-code:.qwen-work", "work", False)]
    assert accounts.spawn_env(found[1]) == {"QWEN_HOME": str(tmp_path / ".qwen-work")}
    ins = profiles.inputs({"HOME": str(tmp_path), "QWEN_HOME": str(tmp_path / ".qwen-work")})
    assert accounts.of_session("qwen-code", ins, found) == "qwen-code:.qwen-work"
    # the folder picked on the phone is its owner's "trust this folder"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(accounts, "trust_folder", REAL_TRUST)
    repo = tmp_path / "repo"
    repo.mkdir()
    accounts.trust_folder("qwen-code", str(repo), {"QWEN_HOME": str(tmp_path / ".qwen-work")})
    trusted = json.loads((tmp_path / ".qwen-work" / "trustedFolders.json").read_text())
    assert trusted == {os.path.realpath(repo): "TRUST_FOLDER"}
    assert not (tmp_path / ".codex").exists()


def _qwen_account(key: HostKey, endpoint: str = "default") -> dict:
    return {"id": ACCOUNT_ID, "provider": "qwen", "endpoint": endpoint,
            "models": {"model": "qwen3-coder-plus"}, "state": "ready",
            "sealed": issued.seal(key.public_b64(), MACHINE, ACCOUNT_ID, KEY)}


@pytest.fixture
def host_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostKey:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    return HostKey(tmp_path / "host" / "key.json")


def test_a_qwen_provider_account_starts_qwen_code_on_its_openai_endpoint(
        host_key: HostKey) -> None:
    account = _qwen_account(host_key, "coding")
    assert providers.agents_of(account) == ["claude-code", "qwen-code"]
    assert providers.agents_of({"provider": "deepseek"}) == ["claude-code"]
    providers.PLANE.configure(lambda *a: {}, MACHINE, host_key.private)
    env = accounts.spawn_env(account, "qwen-code")
    assert env == {"OPENAI_BASE_URL": "https://coding-intl.dashscope.aliyuncs.com/v1",
                   "OPENAI_MODEL": "qwen3-coder-plus", "OPENAI_API_KEY": KEY}
    assert accounts.spawn_env(account)["ANTHROPIC_BASE_URL"].endswith("/apps/anthropic")
    # the console's presets name the OpenAI-compatible endpoint
    qwen = next(p for p in providers.public() if p["id"] == "qwen")
    assert qwen["endpoints"][1]["openai_base_url"] == "https://coding-intl.dashscope.aliyuncs.com/v1"
    assert providers.name_of("https://coding-intl.dashscope.aliyuncs.com/v1") == "Qwen"
    # a terminal's: the key sealed, opened by the process that becomes the agent
    launch = providers.launch_env(account, MACHINE, "qwen-code")
    assert "OPENAI_API_KEY" not in launch and KEY not in json.dumps(launch)
    providers.unseal_environ(launch, host_key.private())
    assert launch["OPENAI_API_KEY"] == KEY and launch[issued.ENV_ISSUED] == "OPENAI_API_KEY"
    deepseek = {**account, "provider": "deepseek", "endpoint": "default"}
    with pytest.raises(ValueError, match="OpenAI-compatible"):
        providers.env_for(deepseek, KEY, "qwen-code")


class _Plane:
    def __init__(self, commands: list[dict], accounts_: list[dict]) -> None:
        self.commands, self.accounts, self.calls = commands, accounts_, []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        self.calls.append((method, path, body))
        if path.endswith("/heartbeat"):
            return {"provider_rev": "r-qwen"}
        if path.endswith("/provider-accounts"):
            return {"accounts": self.accounts}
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


def test_new_session_starts_qwen_code_with_its_prompt_kept_open(
        host_key: HostKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "backends", lambda: [])
    monkeypatch.setattr(accounts, "trust_folder", lambda *a: None)
    monkeypatch.setattr("axor_wrap.remote.host._which", lambda b: b == "qwen")
    plane = _Plane([
        {"seq": 1, "type": "spawn", "agent": "qwen-code", "cwd": str(tmp_path),
         "prompt": "fix the tests", "account": ACCOUNT_ID},
        {"seq": 2, "type": "spawn", "agent": "qwen-code", "cwd": str(tmp_path), "prompt": "",
         "account": "qwen-code:.qwen"}],
        [_qwen_account(host_key)])
    spawner = _Spawner()
    own = {"id": "qwen-code:.qwen", "agent": "qwen-code", "name": "personal", "standard": True,
           "dir": str(tmp_path / ".qwen")}
    host = Host(plane, machine=MACHINE, backends=[], plaintext=True, load_profiles=lambda: None,
                load_accounts=lambda: [own], isdir=lambda p: True, spawner=spawner,
                host_key=host_key)
    host.heartbeat()
    beat = next(b for m, p, b in plane.calls if p.endswith("/heartbeat"))
    assert beat["agents"] == ["qwen-code"]
    assert [r["ok"] for r in host.poll_inbox()] == [True, True]
    agent, argv, env = spawner.spawned[0]
    assert agent == "qwen-code"
    assert argv == ["qwen", "--auth-type", "openai", "-i", "fix the tests"]
    assert env["OPENAI_BASE_URL"] == "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    assert env[providers.ENV_VAR] == "OPENAI_API_KEY" and KEY not in json.dumps(spawner.spawned)
    argv, env = spawner.spawned[1][1:]
    # nothing but what keeps its hooks on (axor_wrap.agents.hooks_on)
    assert argv == ["qwen"]
    assert set(env) == {"QWEN_CODE_SAFE_MODE", "QWEN_CODE_SYSTEM_SETTINGS_PATH"}
    assert AGENT_BINARIES["qwen-code"] == "qwen"


# ── a tree node, a skill's dry run, a job ────────────────────────────────────
def test_a_tree_node_runs_qwen_code_headless_with_the_hooks_in_its_settings(
        tmp_path: Path) -> None:
    argv = runners.default_argv("qwen-code", "qwen3-coder-plus", "review it", read_only=True)
    assert argv == ["qwen", "-p", "review it", "--output-format", "json", "--approval-mode",
                    "yolo", "--model", "qwen3-coder-plus", "--exclude-tools",
                    "write_file,edit,notebook_edit"]
    own = tmp_path / "system-defaults.json"
    own.write_bytes(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command",
                                                                 "command": "admin-audit"}]}]},
                                "model": {"name": "admin-pick"}}).encode())
    data = runners.qwen_settings({runners.QWEN_DEFAULTS_ENV: str(own)}, "/tmp/store.json")
    assert data["model"] == {"name": "admin-pick"}           # an administrator's are kept
    assert [h["command"] for e in data["hooks"]["Stop"] for h in e["hooks"]][0] == "admin-audit"
    assert "hook qwen-code" in data["hooks"]["Stop"][1]["hooks"][0]["command"]
    assert data["hooks"]["PreToolUse"][0]["matcher"] == "*"
    assert data["mcpServers"]["axor_context"]["args"][-1] == "/tmp/store.json"


def test_qwen_codes_json_output_is_the_nodes_answer() -> None:
    out = json.dumps([
        {"type": "system", "subtype": "init", "session_id": SID},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "All done.",
         "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}}])
    assert runners.parse_output("qwen-code", out) == (
        "All done.", {"input_tokens": 20, "output_tokens": 10})
    failed = json.dumps([{"type": "result", "subtype": "error_during_execution", "is_error": True,
                          "error": {"message": "401 Incorrect API key provided"}, "usage": {}}])
    assert runners.unavailable("qwen-code", 1, failed, "") == "login"
    assert runners.unavailable("qwen-code", 0, out, "") is None


@pytest.mark.skipif(sys.platform == "win32", reason="a shell-script agent: POSIX")
def test_a_node_hands_qwen_code_its_settings_then_removes_them(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "qwen"
    seen = tmp_path / "seen.txt"
    fake.write_bytes(b"#!/bin/sh\n"
                     b"printf '%s\\n%s\\n' \"$QWEN_CODE_SYSTEM_DEFAULTS_PATH\" \"$*\" > "
                     + str(seen).encode() + b"\n"
                     b"cat \"$QWEN_CODE_SYSTEM_DEFAULTS_PATH\" >> " + str(seen).encode() + b"\n"
                     b"echo '[{\"type\":\"result\",\"is_error\":false,\"result\":\"ok\","
                     b"\"usage\":{\"input_tokens\":1,\"output_tokens\":2}}]'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    node = runners.CliAgent("qwen-code", workspace=str(tmp_path), tree_run="tree-1", role="impl",
                            env={"PATH": os.environ["PATH"],
                                 "OPENAI_BASE_URL": "https://x.example/v1"})

    class Envelope:
        node_id, task, lineage = "qwen-code-n1", "do it", None

    async def run() -> list:
        return [e async for e in node.stream(Envelope())]

    events = asyncio.run(run())
    assert events[0].payload["text"] == "ok"
    where, first, settings = seen.read_text().split("\n", 2)
    assert first.startswith("--auth-type openai -p do it --output-format json")
    assert "hook qwen-code" in json.loads(settings)["hooks"]["PreToolUse"][0]["hooks"][0][
        "command"]
    assert where and not Path(where).exists()               # removed after the run


def test_a_tree_may_name_qwen_code_and_fall_back_to_it() -> None:
    spec = parse_tree({"task": "t", "nodes": {
        "read": {"agent": "qwen-code", "access": "read"},
        "impl": {"agent": "claude-code", "fallback": "qwen-code"}}})
    assert [n.agent for n in spec.nodes] == ["qwen-code", "claude-code"]
    with pytest.raises(TreeSpecError):
        parse_tree({"task": "t", "nodes": {"a": {"agent": "qwen"}}})


def test_skills_go_where_qwen_code_finds_them(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_bytes(b"---\nname: tidy\ndescription: tidy up\n---\nTidy.\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    work = skills.prepare(skill, "qwen-code", repo, tmp_path / "into")
    assert (work / ".qwen" / "skills" / "tidy" / "SKILL.md").exists()
    assert ".qwen/skills/tidy/SKILL.md" in skills.default_task("qwen-code", "tidy")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert team_skills.skills_dir("qwen-code") == tmp_path / ".qwen" / "skills"


def test_a_job_checks_qwen_is_here_and_keeps_codex_off_its_key(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_key: HostKey) -> None:
    monkeypatch.setattr(w.shutil, "which", lambda b: None)
    with pytest.raises(w.NotHere, match="Qwen Code is not installed"):
        w.need_agents("tree_run", {"nodes": {"a": {"agent": "qwen-code"}}})
    with pytest.raises(ValueError, match="claude-code, codex"):
        w.run_setup_health({"spec": {"agent": "qwen-code"}}, tmp_path, lambda r: None, "", "")
    account = {**_qwen_account(host_key), "agent": "claude-code",
               "agents": ["claude-code", "qwen-code"], "standard": False, "name": "Qwen"}
    providers.PLANE.configure(lambda *a: {}, MACHINE, host_key.private)
    monkeypatch.setattr(accounts, "detect", lambda *a, **k: [])
    monkeypatch.setattr(providers.PLANE, "accounts", lambda: [account])
    rules = {"defaults": {"qwen-code": ACCOUNT_ID, "claude-code": ACCOUNT_ID}}
    qwen_only = w.job_env({"job_id": "j1", "kind": "tree_run", "account_rules": rules,
                           "spec": {"nodes": {"a": {"agent": "qwen-code"}}}}, tmp_path)
    assert qwen_only["OPENAI_API_KEY"] == KEY
    assert qwen_only[issued.ENV_ISSUED] == "ANTHROPIC_AUTH_TOKEN,OPENAI_API_KEY"
    with_codex = w.job_env({"job_id": "j2", "kind": "tree_run", "account_rules": rules,
                            "spec": {"nodes": {"a": {"agent": "qwen-code"},
                                               "b": {"agent": "codex"}}}}, tmp_path)
    assert "OPENAI_API_KEY" not in with_codex
