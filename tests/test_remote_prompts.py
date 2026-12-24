"""A session's dialog as buttons on the phone (axor_wrap.remote.prompts).

The screens under fixtures/screens are what the panes show — Claude Code's
permission menu (boxed and not), its AskUserQuestion (one choice and many),
its plan approval, Codex's approval, and an idle prompt that is no menu.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from axor_wrap.agents.events import parse_event  # noqa: E402
from axor_wrap.remote import e2e, prompts, registry, terminal  # noqa: E402
from axor_wrap.remote.devices import Device, Devices  # noqa: E402
from axor_wrap.remote.host import Host  # noqa: E402

SCREENS = Path(__file__).parent / "fixtures" / "screens"
MACHINE = "h-test"


def screen(name: str) -> str:
    return (SCREENS / name).read_text(encoding="utf-8")


def labels(menu: dict) -> list[tuple[str, str]]:
    return [(o["key"], o["label"]) for o in menu["options"]]


# ── the menu, off the screen ─────────────────────────────────────────────────
def test_claude_codes_permission_menu() -> None:
    menu = prompts.parse_screen(screen("claude-permission-bash.txt"))
    assert menu is not None
    assert menu["title"] == "Do you want to proceed?"
    assert labels(menu) == [
        ("1", "Yes"),
        ("2", "Yes, and don't ask again for npm test commands in /home/ada/shop-api"),
        ("3", "No, and tell Claude what to do differently")]
    assert [o.get("text", False) for o in menu["options"]] == [False, False, True]
    assert menu["detail"] == "Bash command\n\n  npm test -- --watch=false\n  Run the unit tests"
    assert not menu["multi"]


def test_a_boxed_permission_menu_with_a_wrapped_option() -> None:
    p = prompts.build("claude-code:s1", "claude-code", screen("claude-permission-boxed.txt"))
    assert p is not None and p["kind"] == "permission"
    assert p["title"] == "Do you want to make this edit to app.ts?"
    assert labels(p) == [("1", "Yes"),
                         ("2", "Yes, allow all edits during this session (shift+tab)"),
                         ("3", "No, and tell Claude what to do differently")]
    assert "src/app.ts" in p["detail"] and "│" not in p["detail"]


def test_claude_codes_question_menu() -> None:
    menu = prompts.parse_screen(screen("claude-ask-question.txt"))
    assert menu is not None
    assert menu["title"] == "Which date library should we use?"
    # the divider before "Chat about this" is inside the menu, the hint line is not
    assert labels(menu) == [("1", "date-fns"), ("2", "dayjs"), ("3", "Type something."),
                            ("4", "Chat about this")]
    assert menu["options"][0]["more"] == "Small, tree-shakeable, functional API"
    assert menu["options"][2]["text"] is True


def test_a_question_of_many_choices_says_which_are_ticked() -> None:
    menu = prompts.parse_screen(screen("claude-ask-multi.txt"))
    assert menu is not None and menu["multi"]
    assert labels(menu) == [("1", "Dark mode"), ("2", "Offline cache"), ("3", "Push notices"),
                            ("4", "Type something")]
    assert [o["checked"] for o in menu["options"]] == [True, False, False, False]


def test_a_plans_own_numbered_lines_are_not_the_menu() -> None:
    menu = prompts.parse_screen(screen("claude-plan.txt"))
    assert menu is not None
    assert menu["title"] == "Would you like to proceed?"
    assert labels(menu) == [("1", "Yes, and auto-accept edits"),
                            ("2", "Yes, and manually approve edits"), ("3", "No, keep planning")]
    assert menu["options"][2]["text"] is True
    assert "1. Wrap fetch in a retry helper" in menu["detail"]


def test_codexs_approval_answers_by_its_own_shortcuts() -> None:
    p = prompts.build("codex:s9", "codex", screen("codex-approval.txt"))
    assert p is not None and p["kind"] == "permission"
    assert p["title"] == "Would you like to run the following command?"
    assert labels(p) == [
        ("y", "Yes, proceed"),
        ("p", "Yes, and don't ask again for commands that start with `cargo test`"),
        ("esc", "No, and tell Codex what to do differently")]
    assert p["detail"] == "Reason: run the core tests to check the fix\n\n$ cargo test -p codex-core"
    assert all(o["key"] in terminal.KEY_BYTES for o in p["options"])


@pytest.mark.parametrize("text", [
    screen("claude-idle.txt"),                                   # the input prompt: one line
    "❯ 1. only one option\n",
    "  1. first\n  2. second\n",                                 # no cursor: a list, not a menu
    "❯ 2. Yes\n  3. No\n",                                       # does not start at 1
    "",
])
def test_no_menu_no_prompt(text: str) -> None:
    assert prompts.parse_screen(text) is None
    assert prompts.build("claude-code:s1", "claude-code", text) is None


def test_the_id_is_the_question_not_where_its_cursor_is() -> None:
    a = screen("claude-permission-bash.txt")
    b = a.replace(" ❯ 1. Yes", "   1. Yes").replace("   2. Yes,", " ❯ 2. Yes,")
    pa = prompts.build("claude-code:s1", "claude-code", a)
    pb = prompts.build("claude-code:s1", "claude-code", b)
    assert pa is not None and pb is not None and pa["id"] == pb["id"]
    other = prompts.build("claude-code:s2", "claude-code", a)
    assert other is not None and other["id"] != pa["id"]       # another session's


# ── what the hooks saw, preferred to the cut screen ─────────────────────────
def _record(kind: str, session: str = "s1", agent: str = "claude-code", **extra: object) -> None:
    """As the hook does (agents/client.py _remember)."""
    message = f"{extra.get('notification_type', '')} {extra.get('message', '')}" \
        if kind == "Notification" else ""
    registry.record(parse_event(agent, {"hook_event_name": kind, "session_id": session,
                                        "cwd": "/w", **extra}),
                    {"HOME": "/h", "WEZTERM_PANE": "7"}, message=message)


def _rec(session: str = "s1") -> dict:
    (rec,) = [r for r in registry.load_all() if r["session_id"] == session]
    return rec


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import windows

    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))
    monkeypatch.setenv("AXOR_PROFILES", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(windows, "IS_WINDOWS", False)


LONG = "npm test -- --watch=false --reporter=verbose --testPathPattern='src/(api|db)/.*' " * 3


def test_a_permission_says_the_whole_command_the_hook_saw() -> None:
    _record("PreToolUse", tool_name="Bash", tool_use_id="t1",
            tool_input={"command": LONG.strip(), "description": "Run the unit tests"})
    _record("PreToolUse", tool_name="Read", tool_use_id="t2", tool_input={"file_path": "/w/a.py"})
    _record("Notification", notification_type="permission_prompt",
            message="Claude needs your permission to use Bash")
    rec = _rec()
    assert rec["status"] == "permission" and rec["asked_tool"] == "Bash"
    assert [c["tool"] for c in rec["calls"]] == ["Read", "Bash"]
    # the box shows the command cut; the card shows all of it
    cut = screen("claude-permission-bash.txt").replace(
        "npm test -- --watch=false", LONG[:60])
    p = prompts.build("claude-code:s1", "claude-code", cut, rec["calls"], rec["asked_tool"])
    assert p is not None and p["kind"] == "permission" and p["tool"] == "Bash"
    assert p["detail"] == LONG.strip() + "\n# Run the unit tests"


def test_a_question_says_its_header_and_its_options_descriptions() -> None:
    questions = [
        {"question": "Which date library should we use?", "header": "Library", "multiSelect": False,
         "options": [{"label": "date-fns", "description": "Small, tree-shakeable"},
                     {"label": "dayjs", "description": "Tiny"}]},
        {"question": "Which features do you want to enable?", "header": "Features",
         "multiSelect": True, "options": [{"label": "Dark mode", "description": "Theme"}]}]
    _record("PreToolUse", tool_name="AskUserQuestion", tool_use_id="q1",
            tool_input={"questions": questions})
    rec = _rec()
    assert rec["status"] == "asks"
    p = prompts.build("claude-code:s1", "claude-code", screen("claude-ask-question.txt"),
                      rec["calls"])
    assert p is not None
    assert (p["kind"], p["title"], p["detail"]) == ("question", "Library",
                                                    "Which date library should we use?")
    assert [o.get("more") for o in p["options"]] == ["Small, tree-shakeable", "Tiny", None, None]
    assert "multi" not in p
    # the second question, once the first is answered: the same call says it
    p2 = prompts.build("claude-code:s1", "claude-code", screen("claude-ask-multi.txt"), rec["calls"])
    assert p2 is not None and (p2["title"], p2["multi"]) == ("Features", True)


def test_a_plan_says_the_plan_the_hook_saw() -> None:
    plan = "# Add retries\n\n1. Wrap fetch\n2. Tests\n" + "detail line\n" * 40
    _record("PreToolUse", tool_name="ExitPlanMode", tool_use_id="p1", tool_input={"plan": plan})
    p = prompts.build("claude-code:s1", "claude-code", screen("claude-plan.txt"), _rec()["calls"])
    assert p is not None and p["kind"] == "plan" and p["detail"] == plan


def test_a_huge_argument_is_not_kept_whole() -> None:
    _record("PreToolUse", tool_name="Write", tool_use_id="w1",
            tool_input={"file_path": "/w/big.txt", "content": "x" * 200_000})
    (call,) = _rec()["calls"]
    assert call["input"]["file_path"] == "/w/big.txt"
    assert len(json.dumps(call)) < 5000


# ── a laptop and a paired phone ──────────────────────────────────────────────
class Phone:
    def __init__(self, host_pub: str, device_id: str = "d-0123456789abcdef") -> None:
        self.id = device_id
        priv = e2e.new_private()
        self.pub = e2e.b64e(e2e.public_raw(priv))
        self.key = e2e.pair_key(e2e.shared_secret(priv, host_pub), MACHINE, device_id)
        self.n = e2e.Counter()

    def send(self, message: dict, seq: int = 1) -> dict:
        return {"type": "sealed", "from": self.id, "seq": seq,
                **e2e.seal(self.key, e2e.D2H, MACHINE, self.id, self.n.next(), message)}

    def read(self, posted: list[dict]) -> list[dict]:
        return [e2e.open_sealed(self.key, e2e.H2D, MACHINE, self.id, f)
                for f in posted if f["type"] == "sealed" and f["to"] == self.id]


class Plane:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.commands: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/up"):
            self.posted.extend(body["frames"])
        if "/inbox" in path:
            out, self.commands = self.commands, []
            return {"commands": out, "next": 0}
        return {}


class Wez(terminal.WezTerm):
    def available(self) -> bool:
        return True


class Pane:
    """WezTerm with pane 7, the agent in front, showing ``self.screen``."""

    def __init__(self, text: str, agent: str = "claude") -> None:
        self.screen = text
        self.agent = agent
        self.typed: list[str] = []

    def __call__(self, argv: list[str], env: dict | None = None) -> str:
        if argv[2] == "send-text":
            self.typed.append(("key:" if "--no-paste" in argv else "text:") + argv[-1])
        return {"list": '[{"pane_id": 7, "tty_name": "/dev/pts/7"}]', "get-text": self.screen,
                "stat=,comm=": f"Ss -zsh\nS+ {self.agent}\n"}.get(argv[2], "")


def _laptop(pane: Pane, rights: str = "control") -> tuple[Host, Phone, Plane]:
    plane = Plane()
    host = Host(plane, machine=MACHINE, backends=[Wez(pane)], load_profiles=lambda: None,
                plaintext=False)
    host._sleep = lambda _s: None
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights=rights))
    return host, phone, plane


def _asking_bash() -> None:
    _record("PreToolUse", tool_name="Bash", tool_use_id="t1",
            tool_input={"command": "npm test -- --watch=false", "description": "Run the unit tests"})
    _record("Notification", notification_type="permission_prompt",
            message="Claude needs your permission to use Bash")


def _answer(host: Host, plane: Plane, phone: Phone, **command: object) -> dict:
    plane.posted.clear()
    plane.commands = [phone.send({"type": "answer", "session": "claude-code:s1", "id": "c-1",
                                  **command})]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    return result


def test_a_permission_goes_to_the_phone_as_a_prompt_and_away_when_answered() -> None:
    _asking_bash()
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    frames = phone.read(plane.posted)
    (prompt,) = [f for f in frames if f["type"] == "prompt"]
    assert prompt["session"] == "claude-code:s1" and prompt["kind"] == "permission"
    assert prompt["tool"] == "Bash"
    assert prompt["detail"] == "npm test -- --watch=false\n# Run the unit tests"
    assert labels(prompt)[0] == ("1", "Yes")
    (sessions,) = [f for f in frames if f["type"] == "sessions"]
    assert sessions["sessions"][0]["prompt"] == prompt["id"]
    assert isinstance(sessions["folders"], list)         # where New session may start
    # the plane reads none of it
    assert "npm test" not in json.dumps(plane.posted)

    plane.posted.clear()
    host.tick()
    assert not [f for f in phone.read(plane.posted) if f["type"] == "prompt"]   # said once

    assert _answer(host, plane, phone, prompt_id=prompt["id"], choice="1")["ok"]
    assert pane.typed == ["key:1"]

    pane.screen = "⏺ Running the tests…\n"
    plane.posted.clear()
    host.tick()
    frames = phone.read(plane.posted)
    assert {"type": "prompt_gone", "session": "claude-code:s1", "id": prompt["id"]} in frames
    assert [f for f in frames if f["type"] == "sessions"][0]["sessions"][0]["prompt"] == ""


def test_a_question_of_many_choices_is_sent_from_the_phone_with_its_submit_row() -> None:
    _record("PreToolUse", tool_name="AskUserQuestion", tool_use_id="q1", tool_input={"questions": [
        {"question": "Which features do you want to enable?", "header": "Features", "multiSelect": True,
         "options": [{"label": "Dark mode", "description": "Follow the system theme"},
                     {"label": "Offline cache", "description": "Keep the last chats"}]}]})
    _record("Notification", notification_type="elicitation_dialog", message="Claude asks")
    pane = Pane(screen("claude-ask-multi-submit.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    assert prompt["multi"] and prompt["submit"]
    # the Submit row is not the last option's description
    assert labels(prompt)[-1] == ("3", "Type something else") and "more" not in prompt["options"][-1]
    assert [o["checked"] for o in prompt["options"]] == [False, True, False]
    # the cursor on option 2 of 3: two rows down is Submit
    assert _answer(host, plane, phone, prompt_id=prompt["id"], choice="submit")["ok"]
    assert pane.typed == ["key:\x1b[B", "key:\x1b[B", "key:\r"]


def test_a_question_with_no_submit_row_refuses_a_submit() -> None:
    _asking_bash()
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    got = _answer(host, plane, phone, prompt_id=prompt["id"], choice="submit")
    assert not got["ok"] and "no Submit" in got["error"] and pane.typed == []


def test_telling_claude_what_to_do_instead_picks_the_option_then_types_it() -> None:
    _asking_bash()
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    assert _answer(host, plane, phone, prompt_id=prompt["id"], choice="3",
                   text="run only the api tests")["ok"]
    assert pane.typed == ["key:3", "text:run only the api tests", "key:\r"]


@pytest.mark.parametrize(("change", "command", "error"), [
    # the dialog on the pane is another one now: nothing is typed
    (lambda p: setattr(p, "screen", screen("claude-plan.txt")), {"choice": "1"}, "question changed"),
    (lambda p: setattr(p, "screen", "⏺ Done.\n"), {"choice": "1"}, "question changed"),
    (None, {"choice": "1", "prompt_id": "0123456789abcdef"}, "question changed"),
    (None, {"choice": "7"}, "not one of the question's options"),
    (None, {"choice": "enter"}, "not one of the question's options"),
    (None, {"choice": "1", "text": "and also rm -rf"}, "takes no text"),
])
def test_an_answer_to_a_question_no_longer_asked_is_refused(change: object, command: dict,
                                                            error: str) -> None:
    _asking_bash()
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    if change is not None:
        change(pane)
    result = _answer(host, plane, phone, **{"prompt_id": prompt["id"], **command})
    assert not result["ok"] and error in result["error"]
    assert pane.typed == []


def test_a_view_only_device_may_not_answer() -> None:
    _asking_bash()
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane, rights="view")
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]  # it may look
    result = _answer(host, plane, phone, prompt_id=prompt["id"], choice="1")
    assert not result["ok"] and "may not answer" in result["error"]
    assert pane.typed == []


def test_codexs_approval_shows_while_it_works_and_takes_its_shortcut() -> None:
    _record("PreToolUse", agent="codex", tool_name="shell", tool_use_id="x1",
            tool_input={"command": ["cargo", "test", "-p", "codex-core"]})
    pane = Pane(screen("codex-approval.txt"), agent="codex")
    host, phone, plane = _laptop(pane)
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    assert prompt["session"] == "codex:s1" and prompt["detail"] == "cargo test -p codex-core"
    plane.posted.clear()
    plane.commands = [phone.send({"type": "answer", "session": "codex:s1", "id": "c-2",
                                  "prompt_id": prompt["id"], "choice": "p"})]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    assert result["ok"] and pane.typed == ["key:p"]


def test_a_working_claude_session_is_not_read_for_dialogs() -> None:
    _record("PreToolUse", tool_name="Bash", tool_use_id="t1", tool_input={"command": "ls"})
    pane = Pane(screen("claude-permission-bash.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    assert not [f for f in phone.read(plane.posted) if f["type"] == "prompt"]


def test_a_phone_that_syncs_gets_the_open_prompt_again() -> None:
    _asking_bash()
    host, phone, plane = _laptop(Pane(screen("claude-permission-bash.txt")))
    host.tick()
    plane.posted.clear()
    plane.commands = [phone.send({"type": "sync", "id": "c-s"})]
    host.poll_inbox()
    assert [f["type"] for f in phone.read(plane.posted)] == ["sessions", "prompt", "result"]


# ── a screen that takes no message: Claude Code's sign-in, a dialog ─────────
@pytest.mark.parametrize("name", ["claude-login-menu.txt", "claude-not-logged-in.txt"])
def test_claude_codes_sign_in_is_seen(name: str) -> None:
    assert prompts.wants_login(screen(name), "claude-code")


def test_an_old_login_error_up_in_the_chat_is_history() -> None:
    signed_in = screen("claude-not-logged-in.txt").replace("Not logged in · run /login", "")
    assert "Please run /login" in signed_in             # up in the chat
    assert not prompts.wants_login(signed_in, "claude-code")
    assert prompts.takes_message(signed_in, "claude-code")


@pytest.mark.parametrize("name", ["claude-idle.txt", "claude-not-logged-in.txt"])
def test_claude_codes_message_box_takes_a_message(name: str) -> None:
    assert prompts.takes_message(screen(name), "claude-code")


def test_a_named_sessions_box_takes_a_message() -> None:
    named = "⏺ Done.\n\n──────────────── Billing plan ─\n❯\xa0\n────────────────\n" \
            "  ⏵⏵ auto mode on (shift+tab to cycle)\n"
    assert prompts.takes_message(named, "claude-code")


@pytest.mark.parametrize("name", ["claude-login-menu.txt", "claude-first-run.txt",
                                  "claude-permission-bash.txt", "claude-ask-question.txt",
                                  "claude-plan.txt"])
def test_a_dialog_takes_no_message(name: str) -> None:
    assert not prompts.takes_message(screen(name), "claude-code")


def test_other_agents_screens_are_not_judged() -> None:
    assert prompts.takes_message(screen("codex-approval.txt"), "codex")
    assert not prompts.wants_login(screen("claude-login-menu.txt"), "codex")


def _say(host: Host, plane: Plane, phone: Phone, text: str = "hello") -> dict:
    plane.posted.clear()
    plane.commands = [phone.send({"type": "text", "session": "claude-code:s1", "text": text,
                                  "mid": "m-1"})]
    host.poll_inbox()
    (result,) = [f for f in phone.read(plane.posted) if f["type"] == "result"]
    return result


@pytest.mark.parametrize(("name", "words"), [
    ("claude-login-menu.txt", "needs a login — run /login"),
    ("claude-not-logged-in.txt", "needs a login — run /login"),
    ("claude-permission-bash.txt", "shows a menu, not its message box"),
])
def test_a_message_is_not_typed_where_the_agent_cannot_take_it(name: str, words: str) -> None:
    _record("SessionStart")
    pane = Pane(screen(name))
    host, phone, plane = _laptop(pane)
    host.tick()
    result = _say(host, plane, phone)
    assert not result["ok"] and words in result["error"]
    assert "nothing was typed" in result["error"]
    assert pane.typed == []

    pane.screen = screen("claude-idle.txt")              # signed in: the same message goes
    assert _say(host, plane, phone)["ok"]
    assert pane.typed == ["text:hello", "key:\r"]


class Pushes(Plane):
    def __init__(self) -> None:
        super().__init__()
        self.pushed: list[dict] = []

    def __call__(self, method: str, path: str, body: dict | None) -> dict:
        if path.endswith("/notify"):
            self.pushed.append(body)
        return super().__call__(method, path, body)


def test_a_new_session_stopped_at_its_sign_in_is_told_once(tmp_path: Path) -> None:
    _record("SessionStart", transcript_path=str(tmp_path / "s1.jsonl"))   # no message yet
    pane = Pane(screen("claude-login-menu.txt"))
    plane = Pushes()
    host = Host(plane, machine=MACHINE, backends=[Wez(pane)], load_profiles=lambda: None,
                plaintext=False)
    phone = Phone(host.host_key.public_b64())
    Devices().add(Device(id=phone.id, label="iPhone", pub=phone.pub, rights="control"))
    now = [1000.0]
    host._clock = lambda: now[0]
    host.tick()
    (push,) = plane.pushed
    assert push["kind"] == "session_waiting" and push["device"] == phone.id
    inner = e2e.open_sealed(phone.key, e2e.H2P, MACHINE, phone.id, push["sealed"])
    assert inner["title"].startswith("Needs a login · ")

    now[0] += 60
    host.tick()
    assert len(plane.pushed) == 1                       # once

    # a session already under way, or one whose screen takes messages: nothing
    (tmp_path / "s2.jsonl").write_text("{}\n")
    _record("SessionStart", session="s2", transcript_path=str(tmp_path / "s2.jsonl"))
    now[0] += 60
    host.tick()
    assert len(plane.pushed) == 1


def _model_from_phone(host: Host, plane: Plane, phone: Phone) -> None:
    plane.commands = [phone.send({"type": "text", "session": "claude-code:s1", "id": "c-0",
                                  "text": "/model sonnet"})]
    host.poll_inbox()


def test_the_dialog_a_slash_command_opens_goes_to_the_phone() -> None:
    # "/model" in a cached conversation asks "Switch model?" with its session
    # "done" and no hook to say so: the phone waited until its send ran out
    _record("PreToolUse", tool_name="Bash", tool_use_id="t1", tool_input={"command": "npm test"})
    _record("Stop")
    pane = Pane(screen("claude-idle.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    _model_from_phone(host, plane, phone)
    plane.posted.clear()
    host.tick()                                     # its dialog is not drawn yet
    assert not [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    pane.screen = screen("claude-switch-model.txt")
    host.tick()
    (prompt,) = [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
    assert prompt["title"] == "Switch model?" and "tool" not in prompt
    assert "full history gets" in prompt["detail"]
    assert labels(prompt) == [("1", "Yes, switch to Sonnet 5.6"), ("2", "No, go back")]
    # a plane that restarted, long after: still asked
    clock = host._clock
    host._clock = lambda: clock() + 100
    host.tick()
    host._clock = lambda: clock() + 200
    host._stale = True
    plane.posted.clear()
    host.tick()
    assert [f["id"] for f in phone.read(plane.posted) if f["type"] == "prompt"] == [prompt["id"]]
    pane.typed.clear()
    assert _answer(host, plane, phone, prompt_id=prompt["id"], choice="1")["ok"]
    assert pane.typed == ["key:1"]
    pane.screen = screen("claude-idle.txt")
    plane.posted.clear()
    host.tick()
    assert [f for f in phone.read(plane.posted) if f["type"] == "prompt_gone"]


def test_a_menu_quoted_in_the_chat_after_a_slash_command_is_no_dialog() -> None:
    _record("Stop")
    pane = Pane("● It asks:\n  ❯ 1. Yes\n    2. No\n\n" + screen("claude-idle.txt"))
    host, phone, plane = _laptop(pane)
    host.tick()
    _model_from_phone(host, plane, phone)
    host.tick()
    assert not [f for f in phone.read(plane.posted) if f["type"] == "prompt"]
