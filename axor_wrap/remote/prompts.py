"""What a session waits on — a permission, a question, a plan — as buttons.

Claude Code, Codex and Qwen Code ask their person in a numbered menu on the terminal
("❯ 1. Yes / 2. Yes, and don't ask again … / 3. No, and tell Claude what to do
differently"). The phone used to see it only in the cut screen and answer
with the keys 1/2/3; here the menu is read off the pane's screen into a
``prompt`` frame — a title, what is asked about, one option per button — and
an ``answer`` from the phone becomes the keys that pick that option.

The screen is what decides: an option is offered only as the menu shows it,
and an answer is typed only while the pane still shows the very menu it
answers (the same ``id``). What the hooks saw (registry ``calls``: the tool
and its arguments) only says it better — the whole command rather than the
box's cut lines, a question's header and its options' descriptions, the plan.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# "❯ 1. Yes" (Claude Code), "› 1. Yes, proceed (y)" (Codex), "› 1. Yes, allow once"
# (Qwen Code), "  2. dayjs"
_OPTION = re.compile(r"^(?P<lead>\s*)(?P<cur>[❯›>▶]\s*)?(?P<n>[1-9])[.)]\s+(?P<rest>\S.*?)\s*$")
_CHECK = re.compile(r"^(?:\[(?P<box>[ xX✓✔])\]|(?P<glyph>[☐☒☑◯◉]))\s*")
_SHORTCUT = re.compile(r"\s*\((?P<key>[a-z]|esc)\)$")
_RULE = re.compile(r"^[\s─━═\-╌┄]{8,}$")
_BORDER = "│┃║╭╮╰╯─━═ "
# an option that leads to typing: what to do instead, an answer of one's own
_TEXT = re.compile(r"tell (?:Claude|Codex) what to do differently|^Type something|"
                   r"^No, keep planning|^No, suggest changes|^Other\b", re.I)
# the tools that put a question or a plan to the person: Claude Code's, Qwen Code's
_ASK_TOOLS = ("AskUserQuestion", "ask_user_question")
_PLAN_TOOLS = ("ExitPlanMode", "exit_plan_mode")
_ASKING = _ASK_TOOLS + _PLAN_TOOLS
MAX_DETAIL = 8000
MAX_TITLE = 300


def _clean(line: str) -> str:
    """A screen line without the box it is drawn in."""
    s = line.rstrip()
    while s.lstrip().startswith(("│", "┃", "║")):      # a box, or a box in a box
        s = s.lstrip()[1:]
        if s.rstrip().endswith(("│", "┃", "║")):
            s = s.rstrip()[:-1]
        s = s.rstrip()
    return s


def _border_only(line: str) -> bool:
    return bool(line.strip()) and not line.strip(_BORDER)


def parse_screen(text: str, agent: str = "claude-code") -> dict[str, Any] | None:
    """The menu the screen shows, if any: ``{title, detail, options, multi}``.
    The menu is the one the cursor (❯ / ›) is in: numbered from 1, at least
    two options, its lines one column; a plan's own numbered lines above it
    are not it."""
    raw = text.splitlines()
    lines = [_clean(r) for r in raw]
    cursor = None
    for i in range(len(lines) - 1, -1, -1):
        m = _OPTION.match(lines[i])
        if m and m["cur"]:
            cursor = i, m
            break
    if cursor is None:
        return None
    at, m = cursor
    col = m.start("n")

    def option_at(i: int) -> int | None:
        o = _OPTION.match(lines[i])
        return int(o["n"]) if o and o.start("n") == col else None

    def inside(i: int) -> bool:
        """A blank line, a rule, or a line further in than the numbers."""
        s = lines[i]
        return not s.strip() or bool(_RULE.match(s)) or len(s) - len(s.lstrip()) > col

    # up to option 1, down past the last one
    start, want = at, int(m["n"]) - 1
    i = at - 1
    while want >= 1 and i >= 0:
        n = option_at(i)
        if n == want:
            start, want = i, want - 1
        elif n is not None or not inside(i):
            return None
        i -= 1
    if want >= 1:
        return None
    end, want = at, int(m["n"]) + 1
    i = at + 1
    while i < len(lines):
        n = option_at(i)
        if n == want:
            end, want = i, want + 1
        elif n is not None or not inside(i):
            break
        i += 1
    # the last option's own lines (a wrapped label, a description)
    while end + 1 < len(lines) and lines[end + 1].strip() and option_at(end + 1) is None \
            and inside(end + 1) and not _RULE.match(lines[end + 1]):
        end += 1

    options: list[dict[str, Any]] = []
    for i in range(start, end + 1):
        o = _OPTION.match(lines[i])
        if o and o.start("n") == col:
            rest = o["rest"]
            opt: dict[str, Any] = {"n": int(o["n"]), "extra": []}
            c = _CHECK.match(rest)
            if c:
                opt["checked"] = (c["box"] or c["glyph"]) not in (" ", "☐", "◯")
                rest = rest[c.end():]
            s = _SHORTCUT.search(rest)
            if s:
                opt["shortcut"] = s["key"]
                rest = rest[:s.start()]
            opt["label"] = rest.strip()
            options.append(opt)
        elif lines[i].strip() and not _RULE.match(lines[i]) and options:
            options[-1]["extra"].append(lines[i].strip())
    if len(options) < 2:
        return None
    # a question of many choices ends in a "Submit" row under its options
    # (reached with the arrows, sent with Enter): not the last option's words
    submit = any("checked" in o for o in options) and options[-1]["extra"][-1:] == ["Submit"]
    if submit:
        options[-1]["extra"].pop()

    out = []
    for o in options:
        key = o.get("shortcut") if agent == "codex" and o.get("shortcut") else str(o["n"])
        item: dict[str, Any] = {"key": key, "label": o["label"]}
        if o["extra"]:
            item["more"] = " ".join(o["extra"])
        if "checked" in o:
            item["checked"] = o["checked"]
        if _TEXT.search(o["label"]):
            item["text"] = True
        out.append(item)

    # the title: the question just above the menu, else the nearest line
    above = [j for j in range(start - 1, max(start - 40, -1), -1)
             if lines[j].strip() and not _border_only(lines[j])]
    title_at = next((j for j in above[:12] if lines[j].strip().endswith("?")),
                    above[0] if above else None)
    title = lines[title_at].strip() if title_at is not None else ""
    # what it is about: between the title and the menu (Codex), else above
    # the title, up to the rule or box the dialog starts at (Claude Code)
    detail: list[str] = []
    if title_at is not None:
        detail = [lines[j] for j in range(title_at + 1, start) if not _border_only(lines[j])]
        if not any(s.strip() for s in detail):
            detail = []
            for j in range(title_at - 1, max(title_at - 30, -1), -1):
                if _RULE.match(lines[j]) or raw[j].startswith("╭"):
                    break
                if not _border_only(lines[j]):
                    detail.insert(0, lines[j])
    return {"title": title[:MAX_TITLE], "detail": _dedent(detail)[:MAX_DETAIL],
            "options": out, "multi": any("checked" in o for o in out),
            "submit": submit, "cursor": int(m["n"])}


def _dedent(lines: list[str]) -> str:
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    cut = min((len(s) - len(s.lstrip()) for s in lines if s.strip()), default=0)
    return "\n".join(s[cut:].rstrip() for s in lines)


def prompt_id(session: str, menu: dict[str, Any]) -> str:
    """What the menu is, not where its cursor or its ticks are: the same
    question keeps its id while the person moves through it."""
    words = json.dumps([session, menu["title"], [o["label"] for o in menu["options"]]],
                       ensure_ascii=False)
    return hashlib.sha256(words.encode()).hexdigest()[:16]


# ── what the hooks saw, to say it better ─────────────────────────────────────
def _norm(s: str) -> str:
    return " ".join(str(s).split())


def _what(call: dict[str, Any]) -> str:
    """A call's arguments, as a person reads them: the command, the file."""
    tool, args = call.get("tool", ""), call.get("input") or {}
    if not isinstance(args, dict):
        return str(args)[:MAX_DETAIL]
    if isinstance(args.get("command"), str):
        return args["command"] + (f"\n# {args['description']}" if args.get("description") else "")
    if isinstance(args.get("command"), list):          # Codex: argv
        return " ".join(str(a) for a in args["command"])
    for k in ("file_path", "notebook_path", "url", "query", "pattern", "path"):
        if isinstance(args.get(k), str):
            return args[k]
    return json.dumps(args, ensure_ascii=False, indent=1)[:MAX_DETAIL] if tool else ""


def _call_for(calls: list[dict[str, Any]], screen: str, asked: str) -> dict[str, Any] | None:
    """The call the dialog is about: the newest whose command or file the
    screen shows, else the newest of the tool the notice named."""
    flat = _norm(screen)
    for c in calls:
        sig = _norm(_what(c).split("\n")[0])[:40]
        if sig and sig in flat:
            return c
    return next((c for c in calls if asked and c.get("tool") == asked), None)


def build(session: str, agent: str, screen: str, calls: list[dict[str, Any]] | None = None,
          asked: str = "") -> dict[str, Any] | None:
    """The prompt the pane shows, said as well as the hooks allow; None when
    the screen shows no menu. ``calls``: the session's last tool calls, newest
    first (registry); ``asked``: the tool a permission notice named."""
    menu = parse_screen(screen, agent)
    if menu is None:
        return None
    calls = calls or []
    pid = prompt_id(session, menu)
    options = menu["options"]
    title, detail, tool = menu["title"], menu["detail"], ""
    ask = next((c for c in calls if c.get("tool") in _ASK_TOOLS), None)
    plan = next((c for c in calls if c.get("tool") in _PLAN_TOOLS), None)
    flat = _norm(screen)
    question = None
    if ask is not None:
        for q in (ask.get("input") or {}).get("questions") or []:
            if isinstance(q, dict) and q.get("question") and _norm(q["question"]) in flat:
                question = q
                break
    if question is not None:
        kind = "question"
        title = str(question.get("header") or "Question")[:MAX_TITLE]
        detail = str(question["question"])[:MAX_DETAIL]
        said = {_norm(o.get("label", "")): o for o in question.get("options") or []
                if isinstance(o, dict)}
        options = [{**o, **({"more": str(said[_norm(o["label"])]["description"])}
                            if said.get(_norm(o["label"]), {}).get("description") else {})}
                   for o in options]
        multi = bool(question.get("multiSelect")) or menu["multi"]
    elif plan is not None and isinstance((plan.get("input") or {}).get("plan"), str) \
            and any(o["label"].startswith("No, keep planning") for o in options):
        kind, multi = "plan", False
        detail = plan["input"]["plan"][:MAX_DETAIL]
    else:
        call = _call_for([c for c in calls if c.get("tool") not in _ASKING], screen, asked)
        looks_asked = agent == "codex" or re.search(r"\b(proceed|allow|permission|run|make this)\b",
                                                    title, re.I) or any(
            o["label"].startswith(("Yes", "No")) for o in options)
        kind = "permission" if call is not None or looks_asked else "question"
        multi = menu["multi"]
        if call is not None:
            tool, detail = str(call.get("tool") or ""), _what(call)[:MAX_DETAIL] or detail
    if kind in ("permission", "plan"):
        # a long label wraps onto the next line: one label again
        options = [{**{k: v for k, v in o.items() if k != "more"},
                    "label": f"{o['label']} {o['more']}" if o.get("more") else o["label"]}
                   for o in options]
    out: dict[str, Any] = {"id": pid, "kind": kind, "title": title, "detail": detail,
                           "options": options}
    if tool:
        out["tool"] = tool
    if multi:
        out["multi"] = True
        if menu["submit"]:
            out["submit"] = True
    return out


# ── a screen that takes no message: a sign-in, a dialog ─────────────────────
# Claude Code's message box: a rule, then the line its cursor is on
_BOX = re.compile(r"^\s*❯(?:\s|$)")
# its top rule, with the session's name in it when it has one ("──── Billing plan ─")
_BOX_RULE = re.compile(r"^\s*─{8,}(?:\s.*\s─+)?\s*$")
# Claude Code asks its person to sign in: its login menu, its browser step,
# the notice under its box. Only the box and what is under it is read (or, with
# no box, the screen): an old "Please run /login" up in the chat is history.
_LOGIN = re.compile(r"Select login method:|Paste code here if prompted|Browser didn't open\?|"
                    r"(?:Not logged in|Login expired|OAuth token revoked|Invalid API key)"
                    r" · |Please run /login")


def _box_at(lines: list[str]) -> int | None:
    """Where Claude Code's message box starts: the last rule with its ❯ line
    right under it."""
    for i in range(len(lines) - 2, -1, -1):
        if _BOX_RULE.match(lines[i]) and _BOX.match(lines[i + 1]):
            return i
    return None


def takes_message(screen: str, agent: str) -> bool:
    """Whether the screen shows the agent's message box, so typed text goes
    to it. Claude Code only: a dialog (a login, a menu) has none, and text
    typed into it is lost or picks an option."""
    if agent != "claude-code":
        return True
    return _box_at(screen.splitlines()) is not None


def wants_login(screen: str, agent: str) -> bool:
    """Whether Claude Code, as the screen shows it now, waits for a sign-in."""
    if agent != "claude-code":
        return False
    lines = screen.splitlines()
    at = _box_at(lines)
    return bool(_LOGIN.search("\n".join(lines if at is None else lines[at:])))
