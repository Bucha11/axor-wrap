"""The team's own rules: chosen on the Control Plane, not coded.

A rule names what it checks (the command, a file path, a network address),
how (``contains``, ``starts`` with, ``matches`` a glob) and what happens to a
call that matches: ``refuse`` (refused outright, nobody is asked) or ``ask``
(refused and the developer asked to allow exactly that call once — the same
"allow once" the built-in rules use). There is no "allow": letting a call
through a built-in rule is an exception, which names the rule it opens and
matches a command whole (rules.excepted), never a substring.

They travel in the team's policy (``rules.own``), signed with the rest of it
where operators sign. A repository's ``.axor/rules.json`` and
``AXOR_ALLOW_RULES`` name built-in rules only: they cannot turn these off.
Matching is local and only narrows, so it reads broadly: case is ignored,
``\\`` is ``/``, and every command of a line is checked, a shell's ``-c``
script too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from axor_wrap.agents import rules as _r
from axor_wrap.agents.taxonomy import _PATCH_FILE

KINDS = {"command": "command", "path": "file path", "host": "network address"}
OPS = {"contains": "contains", "starts": "starts with", "matches": "matches"}
ACTIONS = {"refuse": "refused", "ask": "ask me"}
# the id an ask and a trace name these by (the rule's name says which one)
RULE_ID = "own_rule"


@dataclass(frozen=True)
class OwnRule:
    id: str
    on: str
    op: str
    pattern: str
    action: str
    label: str = ""

    @property
    def name(self) -> str:
        """The label the team gave it, else its parts in words:
        ``command contains `prisma migrate reset` → ask me``."""
        if self.label:
            return self.label
        return f"{KINDS[self.on]} {OPS[self.op]} `{self.pattern}` → {ACTIONS[self.action]}"


def team_own_rules(policy: dict | None) -> list[OwnRule]:
    """The team's own rules that are on, as the policy carries them; one this
    sidecar cannot read is skipped."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    raw = team.get("own") if isinstance(team, dict) else None
    out: list[OwnRule] = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or e.get("off") or e.get("on") not in KINDS \
                or e.get("op") not in OPS or e.get("action") not in ACTIONS:
            continue
        pattern = str(e.get("pattern") or "").strip()
        if pattern:
            out.append(OwnRule(str(e.get("id") or ""), e["on"], e["op"], pattern, e["action"],
                               str(e.get("label") or "").strip()))
    return out


# ── what a call shows of each kind ───────────────────────────────────────────

def _glob(pattern: str, kind: str) -> re.Pattern[str]:
    """A glob as a regex. In a path ``*`` stays within a folder, ``**`` crosses
    them and ``**/`` may be none; in a command or a host ``*`` is anything."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i) and kind == "path":
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*" if kind == "path" else ".*")
        elif c == "?":
            out.append("[^/]" if kind == "path" else ".")
        elif c == "[" and (end := pattern.find("]", i + 2)) != -1:
            body = pattern[i + 1:end]
            neg = body.startswith("!")
            out.append("[" + ("^" if neg else "") + re.escape(body[1:] if neg else body) + "]")
            i = end + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out), re.S)


def _segments(command: str, depth: int = 0) -> list[str]:
    """Each command of a shell line on its own, as written and as the shell
    reads it, without the wrappers before it (``sudo``, ``nohup``, ``FOO=1``)
    — and the script a shell is given (``bash -c '…'``, ``pwsh -Command …``)."""
    out = [s.strip() for s in re.split(r"&&|\|\||;|\||\n", command) if s.strip()]
    for words in _r._chunks(command) + _r._commands(command):
        words = _r._unwrap(words)
        while words and (words[0] in ("sudo", "doas", "&", "env")
                         or re.fullmatch(r"[A-Za-z_]\w*=\S*", words[0])):
            wrapper, words = words[0], words[1:]
            # sudo's and env's options, and the user or folder some take
            while wrapper != "&" and words and words[0].startswith("-"):
                words = words[2:] if words[0] in ("-u", "-g", "-C", "--chdir") else words[1:]
            words = _r._unwrap(words)
        if not words:
            continue
        out.append(" ".join(words))
        inner = _r._inner_script(words[0].replace("\\", "/").rsplit("/", 1)[-1].lower(), words)
        if inner and depth < 3:
            out += _segments(inner, depth + 1)
    return out


def _paths(tool: str, args: dict, root: str) -> list[str]:
    """The paths a call names, each as written, absolute, and relative to the
    repository when inside it — ``/`` for ``\\``."""
    raw: list[str] = []
    if tool in ("read", "write", "grep", "glob") and args.get("path"):
        raw.append(str(args["path"]))
    if tool == "write":
        # apply_patch: every file it adds, changes or deletes
        raw += _PATCH_FILE.findall(str(args.get("content") or ""))
    if tool == "bash":
        cmd = str(args.get("command") or "")
        raw += _r._write_targets(cmd)
        for words in _r._chunks(cmd) + _r._commands(cmd):
            raw += [w for w in words[1:] if w and not w.startswith("-")]
        # as written: a Windows path keeps its backslashes (the shell's
        # reading above takes them for escapes)
        raw += [w for w in re.split(r"[\s;&|<>()]+", cmd) if w and not w.startswith("-")]
    out: list[str] = []
    base = root.replace("\\", "/").rstrip("/") + "/"
    for p in raw:
        p = p.strip().strip("'\"").replace("\\", "/")
        if not p:
            continue
        out.append(p.removeprefix("./"))
        full = p if re.match(r"^[A-Za-z]:/", p) else _r._resolve(p, root).replace("\\", "/")
        out.append(full)
        # relative to the repository (case aside: matching ignores it)
        if full.casefold().startswith(base.casefold()):
            out.append(full[len(base):])
    return out


_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^/@\s'\"]*@)?(\[[0-9a-f:]+\]|[^/:?#\s'\"]+)", re.I)
_HOSTNAME = re.compile(r"^(?:[\w.-]+@)?((?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+|\d{1,3}(?:\.\d{1,3}){3})"
                       r"(?::[^\s]*)?(?:/\S*)?$")
_NET_TOOLS = frozenset({"curl", "wget", "ssh", "scp", "rsync", "sftp", "nc", "ncat", "netcat",
                        "telnet", "ftp", "ping", "http", "https", "xh", "socat", "iwr", "irm",
                        "invoke-webrequest", "invoke-restmethod", "test-netconnection",
                        "test-connection", "start-bitstransfer"})


def _hosts(tool: str, args: dict) -> list[str]:
    """The hosts a call talks to: a fetch's URL, every URL on a shell line,
    and the places a network tool there is given (``ssh deploy@db1.example``,
    ``scp f host:``, ``iwr example.com``)."""
    out: list[str] = []
    if args.get("url"):
        url = str(args["url"])
        try:
            host = urlsplit(url if "://" in url else f"https://{url}").hostname
        except ValueError:
            host = None
        if host:
            out.append(host)
    if tool == "bash":
        cmd = str(args.get("command") or "")
        out += [m.group(1).strip("[]") for m in _URL.finditer(cmd)]
        for words in _r._chunks(cmd) + _r._commands(cmd):
            words = _r._unwrap(words)
            head = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") \
                if words else ""
            if head not in _NET_TOOLS:
                continue
            for w in words[1:]:
                m = _HOSTNAME.match(w)
                if m and not w.startswith("-") and (head not in ("scp", "rsync") or ":" in w):
                    out.append(m.group(1))
    return [h.lower().rstrip(".") for h in out if h]


def _texts(rule: OwnRule, tool: str, args: dict, root: str) -> tuple[list[str], list[str]]:
    """(what ``contains`` and ``matches`` read, what ``starts`` reads)."""
    if rule.on == "command":
        if tool != "bash":
            return [], []
        line = _r._norm(str(args.get("command") or ""))
        if not line:
            return [], []
        segs = [_r._norm(s) for s in _segments(line)]
        return [line, *segs], segs or [line]
    if rule.on == "path":
        paths = _paths(tool, args, root)
        return paths, paths
    hosts = _hosts(tool, args)
    return hosts, hosts


def matches(rule: OwnRule, tool: str, args: dict, root: str) -> bool:
    texts, starts = _texts(rule, tool, args, root)
    if not texts:
        return False
    pattern = rule.pattern.casefold()
    if rule.on == "path":
        pattern = pattern.replace("\\", "/")
        pattern = pattern.removeprefix("./")
    if rule.op == "contains":
        return any(pattern in t.casefold() for t in texts)
    if rule.op == "starts":
        return any(t.casefold().startswith(pattern) for t in starts)
    glob = _glob(pattern, rule.on)
    for t in (t.casefold() for t in texts):
        if glob.fullmatch(t):
            return True
        # a path glob with no folder names the file anywhere (``*.pem``)
        if rule.on == "path" and "/" not in pattern and glob.fullmatch(t.rsplit("/", 1)[-1]):
            return True
        # ``*.prod.example.com`` is the name itself too
        if rule.on == "host" and pattern.startswith("*.") and t == pattern[2:]:
            return True
    return False


def match(own: list[OwnRule], tool: str, args: dict, root: str) -> OwnRule | None:
    """The first rule this call matches — one that refuses before one that
    asks. A rule that cannot read the call never matches it."""
    args = {k: (v if isinstance(v, str) else str(v)) for k, v in (args or {}).items()}
    for action in ("refuse", "ask"):
        for rule in own:
            if rule.action != action:
                continue
            try:
                if matches(rule, tool, args, root):
                    return rule
            except Exception:  # noqa: BLE001, S112 - never breaks a call it cannot read
                continue
    return None


def what(rule: OwnRule) -> str:
    """What the ask card says the call did."""
    return f"matches your team's rule: {rule.name}"


def refusal(rule: OwnRule, *, asked: bool = False) -> str:
    """The reason the agent is given — it names the rule. An "ask me" rule's
    call waits for the developer's allow once (``asked``: they were asked);
    a refused one is never asked."""
    said = f"this call matches your team's rule \"{rule.name}\" (rule '{RULE_ID}')"
    if rule.action == "refuse":
        return (f"{said} — your team refuses it. Only an admin can change the rule, on the "
                "Control Plane, under Policy → Your rules.")
    if asked:
        # the sidecar's ask adds what the agent does meanwhile (rules.ASKED)
        return f"{said} — your team asks the developer first."
    return (f"{said} — your team asks the developer first, and there is no Control Plane "
            "connection to ask them: refused.")
