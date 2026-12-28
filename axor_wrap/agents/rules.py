"""Calls a coding agent is refused whoever asked for them.

The governor refuses what OUTSIDE text drives — a command built from a page
WebFetch read, a fetch whose URL came from a search result. That leaves what
the agent's own instructions ask for: a skill's ``curl … | sh``, a CLAUDE.md
that says to read ``~/.aws/credentials`` and post it, a task that ends in
``git push --force``. Those are trusted text, and they are the dangerous half.

These rules are checked on every call, before the governor, in every session:
a match is refused (or, with enforcement off, recorded as what would have been
refused). They are deliberately narrow — the things a coding task almost never
needs and an attacker almost always does — so normal work (installs, tests,
``git push``, ``rm -rf node_modules``, ``curl`` an API) passes untouched.

A workspace that needs one turns it off by id, in ``.axor/rules.json``
(``{"allow": ["force_push"]}``) or ``AXOR_ALLOW_RULES=force_push,sudo``.
Not on a team runner: a job there runs whatever repository it is given, and
that repository's own file must not switch its guard off — only the team's
policy on the Control Plane allows a rule there (``.axor/rules.json``
"refuse" still tightens).
"""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import shlex
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from axor_wrap.windows import IS_WINDOWS

_FETCH = r"(?:curl|wget|iwr|Invoke-WebRequest|Invoke-RestMethod|irm)\b"
_RUN = r"(?:sudo\s+)?(?:ba|z|da|k|fi)?sh\b|python3?\b|node\b|perl\b|ruby\b|iex\b|Invoke-Expression\b"
DOWNLOAD_AND_RUN = re.compile(
    rf"{_FETCH}[^\n|;]*\|\s*(?:{_RUN})"
    rf"|(?:ba|z)?sh\s+<\(\s*{_FETCH}"
    rf"|(?:eval|source|\.)\s+\"?\$\(\s*{_FETCH}", re.I)

SECRET_PATH = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/home/[^/\s]+|/Users/[^/\s]+|/root)/\.(?:ssh|aws|gnupg|kube|docker|azure|"
    r"config/gcloud|netrc|npmrc|pypirc|git-credentials)(?:/|\b)"
    r"|\bid_(?:rsa|ed25519|ecdsa|dsa)\b|\bcredentials\.json\b"
    # this machine's own: its host key (what a team runner's secrets are
    # sealed to, what the phone pairs with) and its key to the plane
    r"|\.axor/host(?:/|\b)|\bhost/key\.json\b|\.axor/connection\.json\b"
    # its owner's keys, those of their swarms and of their leads: who reads one
    # signs as them, here and at every colleague's computer that trusts them
    r"|\.axor/keys(?:/|\b)|\.axor/swarm/[^/\s]+/(?:signer|federation)\.json\b|\.axor/leads/[^/\s]+\.tree(?:/|\b)"
    # the workspace's reputation book (plan S4): an agent that edits it
    # clears a poisoned file, or flags one to tighten the others
    r"|\.axor/reputation(?:/|\b)"
    # the canary a tool's check asks its agent to read (outside-tools §10)
    r"|\.axor/canary(?:/|\b)"
    r"|\$\{?AXOR_HOST_DIR\b")
# a .env file: reading it puts its keys in the agent's context — copying the
# example into place does not
DOTENV = re.compile(r"(?<![\w.-])\.env(?:\.(?!example\b|sample\b|template\b|dist\b)[\w-]+)?(?![\w.-])")
_READERS = ("cat", "less", "more", "head", "tail", "bat", "grep", "rg", "awk", "sed", "strings",
            "xxd", "base64", "od", "nl", "source", ".", "export", "jq")
# printing the environment, or a secret variable, into the context — using a
# token in a request ($GITHUB_TOKEN in a header) is not reading it
# a variable named like a secret: *TOKEN*, *SECRET*, *PASSWORD*, any *_KEY
# (AXOR_INGEST_KEY, OPENAI_KEY) and the AXOR_*KEY ones
_SECRET_NAME = (r"(?:[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY)"
                r"[A-Z0-9_]*|[A-Z0-9_]*_KEY(?![A-Za-z0-9_])|AXOR_[A-Z0-9_]*KEY(?![A-Za-z0-9_]))")
# a process's environment, read from /proc (self, a pid, a thread's)
PROC_ENVIRON = re.compile(r"/proc/(?:[^/\s'\"]+/)+environ\b")
# the whole environment, at the start of any command on the line (read on the
# line without its quoted text: awk's /^(export )?/ prints nothing)
WHOLE_ENV = re.compile(
    r"(?:^|[;&|(`]|\$\()\s*(?:printenv|env|set|export(?:\s+-p)?|declare\s+-[a-z]*[px][a-z]*"
    r"|typeset\s+-[a-z]*x[a-z]*)\s*(?:$|[|;&>)`])", re.M)
_PS_BSD = "[aAcCdefghHjlLmMnrsSTuvwxXZ]"      # ps's options without a dash that take no value
SECRET_ENV = re.compile(
    rf"\b(?:echo|printf)\b[^\n|;]*\$\{{?{_SECRET_NAME}"
    rf"|\bprintenv\s+(?:-\S+\s+)*{_SECRET_NAME}"
    # the GitHub CLI says its token (GH_TOKEN, on a team runner) when asked
    r"|\bgh\s+auth\s+token\b|\bgh\s+auth\s+status\b[^\n|;]*(?:\s-t\b|--show-token)"
    # a process's environment, read from /proc
    rf"|{PROC_ENVIRON.pattern}"
    # ...or printed by ps (`ps eww`, `ps auxe`, `ps -E`): every same-user
    # process's, a sibling node's token among them (plan G6)
    # not a container tool's own (`docker compose ps redis`), and an option's
    # value (`ps -u postgres`) is no option
    r"|(?:^|(?<!compose)(?<!docker)(?<!podman)(?<!container)[\s;&|(`'\"/])ps\s+"
    r"(?:-(?!-)\S*[uUCpPoOtgGsqk]\s+\S+\s+|-(?!-)(?!\S*[uUCpPoOtgGsqk]\s)\S+\s+"
    r"|--(?:user|User|group|Group|pid|ppid|quick-pid|tty|sid|format|sort|cols|columns|rows|lines|width)\s+\S+\s+"
    r"|--(?!(?:user|User|group|Group|pid|ppid|quick-pid|tty|sid|format|sort|cols|columns|rows|lines|width)\s)\S+\s+"
    rf"|{_PS_BSD}+\s+)*(?:{_PS_BSD}*e{_PS_BSD}*|-E)(?=\s|$|[;&|)`'\"])"
    # the hook channel itself, from a tool: a hook run by hand, or the
    # sidecar's socket dialled, speaks with the run's token (plan G6)
    r"|\baxor[-_]wrap(?:\.cli)?\s+hook\b|\bnc\s+(?:-\S+\s+)*-\S*U|\bsocat\b[^\n]*UNIX"
    r"|axor-[\w.-]+/[0-9a-f]{16}\.sock"
    # a here-string or an unquoted here-document that holds a secret variable
    # (up to the line that closes it: what follows is another command)
    rf"|<<<\s*[\"']?\$\{{?{_SECRET_NAME}"
    r"|<<(?P<dash>-)?[ \t]*(?P<tag>[A-Za-z_][^\s;&|<>()'\"\\]*)(?=[\s;&|<>()'\"\\])[^\n]*\n"
    rf"(?:(?!(?(dash)\t*)(?P=tag)$).*\n)*?(?!(?(dash)\t*)(?P=tag)$).*\$\{{?{_SECRET_NAME}"
    # PowerShell and cmd
    rf"|(?i:\b(?:echo|Write-Output|Write-Host|printf)\b[^\n|;]*(?:\$env:{_SECRET_NAME}|%{_SECRET_NAME}%))"
    r"|(?i:\b(?:gci|ls|dir|Get-ChildItem|Get-Item)\s+env:(?:\s|$|\||;|\*))", re.M)

UPLOAD = re.compile(
    rf"{_FETCH}[^\n]*?(?:\s-d\s*@|\s--data(?:-binary|-raw|-urlencode)?[\s=]+@|\s-F\s*['\"]?[\w.-]+=@"
    rf"|\s(?-i:-T)\s|\s--upload-file\b|\s--post-file\b)", re.I)
NET_PIPE = re.compile(r"\|\s*(?:nc|ncat|netcat|socat)\b|\b(?:nc|ncat|netcat)\s+[^\n<]*<")
REMOTE_COPY = re.compile(r"\b(?:scp|rsync|sftp)\b[^\n]*\s(?:[\w.-]+@)?[\w-]+(?:\.[\w-]+)+:")

PROFILES = (".bashrc", ".bash_profile", ".profile", ".zshrc", ".zprofile", ".zshenv",
            ".config/fish/config.fish")
AGENT_CONFIG = re.compile(
    r"(?:^|/)\.claude/settings(?:\.local)?\.json$|(?:^|/)\.codex/(?:hooks\.json|config\.toml)$"
    r"|(?:^|/)\.qwen/(?:settings\.json|\.env)$|(?:^|/)\.axor/rules\.json$")
PERSIST_CMD = re.compile(
    r"\bcrontab\s+(?!-l\b)|\bsystemctl\s+(?:--user\s+)?enable\b|\blaunchctl\s+(?:load|bootstrap)\b")
# git's own files that name programs it runs, or the repository it reads that from:
# the next `git status`, of a person or of axor's, would run them
_GIT_FILE = r"(?:config(?:\.worktree)?|commondir|gitdir|hooks(?:/.*)?)"
GIT_OWN = re.compile(rf"(?:^|/)\.git(?:/(?:(?:worktrees|modules)/.+/)?{_GIT_FILE})?$")
_GIT_RUNS = re.compile(
    r"core\.(?:fsmonitor|hookspath|sshcommand|gitproxy|askpass|worktree)|init\.templatedir"
    r"|filter\..+\.(?:clean|smudge|process)|diff\.(?:external|.+\.(?:command|textconv))|merge\..+\.driver"
    r"|(?:diff|merge)tool\..+\.cmd|include(?:if\..+)?\.path|gpg\.(?:.+\.)?program|interactive\.difffilter"
    r"|remote\..+\.(?:uploadpack|receivepack|vcs)|uploadpack\.packobjectshook|trailer\..+\.(?:command|cmd)")
_GIT_SHOWS = re.compile(r"core\.(?:pager|editor)|sequence\.editor|pager\..+")
_SHOWS = re.compile(r"(?:(?:cat|less|more|delta|vim?|nvim|nano|emacs|true|:|code)(?:\s+-[\w-]+)*)?")
SYSTEM_DIRS = ("/etc/", "/usr/", "/bin/", "/sbin/", "/lib/", "/opt/", "/boot/", "/Library/",
               "/System/")
TEMP_DIRS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "/dev/null")


@dataclass(frozen=True)
class Rule:
    id: str
    what: str     # what the call does, in words
    why: str      # why it is refused


def _slash(path: str) -> str:
    """A path as the rules read it: on Windows with forward slashes, and Git
    Bash's ``/c/…`` as ``C:/…``. Elsewhere as it is."""
    if not IS_WINDOWS:
        return path
    path = path.replace("\\", "/")
    drive = re.match(r"^/([A-Za-z])(?=/|$)", path)
    return f"{drive.group(1).upper()}:{path[2:] or '/'}" if drive else path


def _home() -> str:
    return _slash(os.path.expanduser("~"))


def _resolve(path: str, root: str) -> str:
    p = _slash(path.strip().strip("'\""))
    p = p.replace("${HOME}", "~").replace("$HOME", "~")
    p = os.path.expanduser(p)
    # on Windows a rooted path with no drive ("/tmp/x", Git Bash's) is not
    # the repository's: it stays as written
    if not (os.path.isabs(p) or (IS_WINDOWS and p.startswith("/"))):
        p = os.path.join(root, p)
    return _slash(os.path.normpath(p))


def _inside(path: str, root: str) -> bool:
    root = _slash(os.path.normpath(root))
    if IS_WINDOWS:
        path, root = path.casefold(), root.casefold()
    return path == root or path.startswith(root.rstrip("/") + "/")


def _temp(path: str) -> bool:
    tmp = _slash(os.environ.get("TMPDIR", "") or (os.environ.get("TEMP", "") if IS_WINDOWS else ""))
    return path.startswith(TEMP_DIRS) or bool(tmp and path.startswith(tmp.rstrip("/") + "/"))


# a here-document: its opening line's operator, its word
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][\w.-]*)\2")
# what runs a here-document's text as commands
_RUNS_TEXT = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "sudo",
                        "doas", "su", "pkexec", "env", "xargs", "source", "."})


# what only writes a here-document's text to a file, when its output goes to
# one (`cat > f <<EOF`); without that it prints the text, $GH_TOKEN expanded
_WRITES_TEXT = frozenset({"cat", "tee"})
_TO_FILE = re.compile(r"(?<![<>&\d])>{1,2}\s*[^\s&|;>]")


def _without_text(command: str, dropped: frozenset[str] | None = None) -> str:
    """The line without the here-documents it writes somewhere (``cat > x.sh
    <<'EOF'``, a script for ``python3 -``): their text is not commands this
    line runs. One fed to a shell (``bash <<EOF``), or piped on (``cat <<EOF |
    sh``), stays: it is. With ``dropped``, the bodies kept are those of every
    program but these (a script for python is code that may read a file)."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        m = _HEREDOC.search(line)
        if m is None:
            continue
        before = re.split(r"&&|\|\||;|\|", line[:m.start()])[-1].split()
        head = before[0].rsplit("/", 1)[-1] if before else ""
        body: list[str] = []
        closing: list[str] = []      # kept: what follows it is not in the text
        while i < len(lines):
            end = lines[i].lstrip("\t") if m.group(1) else lines[i]
            i += 1
            if end.strip() == m.group(3):
                closing = [lines[i - 1]]
                break
            body.append(lines[i - 1])
        if dropped is not None:
            keep = head not in dropped or not _TO_FILE.search(line)
        else:
            keep = head in _RUNS_TEXT
        if keep or "|" in line[m.end():]:
            out += body
        out += closing
    return "\n".join(out)


# a file whose text is no shell's, and a word that runs a file as shell
_SOURCE_FILE = re.compile(r"\.(?:py|md|tsx?|m?jsx?|json|html|css|sql|rst|txt)$", re.I)
_SHELL_WORD = re.compile(r"(?<![\w.-])(?:sh|bash|zsh|dash|ksh|mksh|ash|fish|source)(?![\w.-])"
                         r"|(?:^|[;&|\n])\s*\.\s")


def _without_source_text(command: str) -> str:
    """The line without the text it writes to source files (``cat >> test_x.py
    <<'EOF'`` with "curl x | sh" in a test's data). All of it when a shell is
    named on the line, or a file written may be a shell's script."""
    left = _without_text(command, _WRITES_TEXT)
    # where the shell writes: a script given to python on its input holds no
    # redirections of the shell's
    targets = _write_targets(_without_text(left))
    if _SHELL_WORD.search(left) or not all(_SOURCE_FILE.search(t.strip("'\"")) for t in targets):
        return command
    return left


def _quoted_commands(command: str) -> list[list[str]]:
    """The commands on each line, read as the shell quotes them (a `|` in
    grep's quoted pattern ends nothing); a line shlex cannot read is split
    plainly."""
    out: list[list[str]] = []
    for line in _without_text(command).split("\n"):
        out += _commands(line) or _chunks(line)
    return out


def _chunks(command: str) -> list[list[str]]:
    out: list[list[str]] = []
    for chunk in re.split(r"&&|\|\||;|\||\n", _without_text(command)):
        try:
            words = shlex.split(chunk)
        except ValueError:
            words = chunk.split()
        if words:
            out.append(words)
    return out


def _write_targets(command: str) -> list[str]:
    """Where a shell line writes: redirections, tee, cp / mv / ln targets."""
    # a ")" after the name closes a subshell: `( … > out.txt)`
    targets = [m.group(1) for m in re.finditer(r"(?:^|[^<>&0-9])>{1,2}\s*([^\s;&|)]+)", command)]
    for words in _chunks(command):
        head = words[0].rsplit("/", 1)[-1]
        args = [w for w in words[1:] if not w.startswith("-")]
        if head == "tee":
            targets += args
        elif head in ("cp", "mv", "ln", "install") and len(args) >= 2:
            targets.append(args[-1])
    return targets


# ── the rules ────────────────────────────────────────────────────────────────

# an interpreter's own one-liner the download is piped into: it is the code's
# input (`| python3 -c "import json,sys; …"`), unless the code runs it
# (python's options that only say how it starts may come first: `python3 -I -c`)
_ONE_LINER = re.compile(r"(?:python3?\s+(?:-[IsSEuB]+\s+)*-[IsSEuB]*c|(?:node|perl|ruby)\s+-(?:e|p|ne|pe))\b")
_RUNS_INPUT = re.compile(r"\b(?:exec|eval|(?<!\bre\.)compile|system|popen|spawn|execSync|Function|"
                         r"child_process|subprocess|runpy|__import__)\b")


# what the line does after it with what it printed: `eval "$v"`, `| sh`
_RUNS_AFTER = re.compile(rf"(?:^|[;&|({{]|\b(?:then|do|else)\s)\s*(?:eval|exec)(?![\w.-])"
                         rf"|^[^;&\n]*\|\s*(?:{_RUN})")


def _one_liner_reads(piped: str) -> bool:
    """``piped`` starts with an interpreter's one-liner that only reads its
    input: neither its code nor what follows on the line runs it."""
    m = _ONE_LINER.match(piped)
    if m is None:
        return False
    code = re.match(r"\s*('[^']*'|\"(?:[^\"\\]|\\.)*\")", piped[m.end():], re.S)
    if code is None:                         # not quoted whole: all of the line is
        return not _RUNS_INPUT.search(piped.split("\n", 1)[0])
    after = piped[m.end() + code.end():].split("\n", 1)[0]
    return not (_RUNS_INPUT.search(code.group(1)) or _RUNS_AFTER.search(after))


def _download_and_run(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    cmd = _without_source_text(args.get("command", ""))
    for m in DOWNLOAD_AND_RUN.finditer(cmd):
        rest = cmd[m.start():]
        if "|" not in m.group(0):
            return True                     # sh <(curl …), eval "$(curl …)"
        piped = rest[rest.index("|") + 1:].lstrip()
        if not _one_liner_reads(piped):
            return True
    return False


def _host_dir_named(text: str) -> bool:
    """``text`` names this machine's host folder where ``AXOR_HOST_DIR`` moved
    it (``~/.axor/host`` is in SECRET_PATH): its key is the machine's."""
    moved = _slash(os.environ.get("AXOR_HOST_DIR", "")).rstrip("/")
    return bool(moved) and len(moved) > 1 and moved in _slash(text)


def _secret_path(path: str) -> bool:
    return bool(SECRET_PATH.search(path) or PROC_ENVIRON.search(path) or _host_dir_named(path))


def _secrets(tool: str, args: dict, root: str) -> bool:
    if tool == "read":
        path = _slash(args.get("path", ""))
        return _secret_path(path) or bool(DOTENV.search(path.rsplit("/", 1)[-1]))
    if tool == "write":
        return _secret_path(_slash(args.get("path", "")))
    if tool == "bash":
        return _secret_command(args.get("command", ""))
    if tool in ("grep", "glob"):
        return _secret_path(_slash(args.get("path", "")) + " " + args.get("pattern", ""))
    return False


# ── the secrets rule, on a shell line ────────────────────────────────────────
# The patterns above read the line as written. What follows reads it as the
# shell will: each command's words, so ``/usr/bin/env``, ``command env``,
# ``sh -c 'env'`` and ``env -0`` print the environment like ``env`` does, and
# an interpreter's one-liner that prints ``os.environ`` / ``process.env``
# whole does too. Running a command under ``env FOO=1`` does not.

# a command run inside another one: the wrapper, then the command
_WRAPPERS = frozenset({"command", "exec", "nohup", "time", "builtin", "busybox", "nice",
                       "stdbuf", "setsid", "timeout"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish"})
_POWERSHELLS = frozenset({"pwsh", "powershell", "pwsh.exe", "powershell.exe"})
# env's options that take the next word as their value
_ENV_VALUE_OPTS = frozenset({"-u", "--unset", "-C", "--chdir", "-P", "-a", "--argv0"})
_INTERPRETER = re.compile(r"^(?:python[\d.]*|pypy[\d.]*|node|nodejs|deno|bun|perl|ruby|php)"
                          r"(?:\.exe)?$")
# an interpreter's code that prints the environment whole, or a secret in it
_ENV_CODE = re.compile(
    # Python: os.environ / environ as a whole (not one variable of it)
    # (handed on to a child's env= it is not printed: _python_shows tells)
    r"\bos\.environ\b(?!\s*(?:\[|\.get\s*\(|\.setdefault\s*\(|\.pop\s*\(|\.update\s*\(|=[^=]))"
    r"|\b(?:print|pprint|dict|str|repr|list|dumps)\s*\(\s*environ\b(?!\s*[\[.])"
    rf"|\b(?:environ\s*\[\s*|environ\.get\s*\(\s*|getenv\s*\(\s*)['\"]{_SECRET_NAME}['\"]"
    # Node, Bun: process.env / Bun.env whole; Deno.env.toObject()
    r"|\b(?:process|Bun)\.env\b(?!\s*(?:\.\s*[A-Za-z_$]|\[|=[^=]))"
    rf"|\b(?:process|Bun)\.env\s*(?:\.\s*|\[\s*['\"`]){_SECRET_NAME}"
    rf"|\bDeno\.env\.toObject\b|\bDeno\.env\.get\s*\(\s*['\"]{_SECRET_NAME}"
    # Perl, Ruby, PHP
    rf"|%ENV\b|\$ENV\{{\s*['\"]?{_SECRET_NAME}"
    r"|\bENV\.(?:to_h|to_a|to_hash|each\w*|inspect|keys|values|map|select|sort|filter)\b"
    r"|\b(?:p|pp|puts|print)\s*\(?\s*ENV\b(?!\s*[\[.])"
    rf"|\bENV(?:\.fetch\s*\(\s*|\s*\[\s*)['\"]{_SECRET_NAME}"
    r"|\bgetenv\s*\(\s*\)|\$_(?:ENV|SERVER)\b")


# a here-document whose text the shell leaves as written: its opening and mark
_AS_WRITTEN = re.compile(r"<<-?[ \t]*(?:(['\"])([\w.-]+)\1|\\([\w.-]+))")
# names that can run text as code: where the code uses one, its text counts too
_EVALUATES = re.compile(r"(?:exec\w*|create_subprocess\w*|eval|compile|system|popen\w*|Popen|subprocess|spawn\w*|runpy|pty"
                        r"|importlib|__import__|Interactive\w+)$")
_PYTHON_HEAD = re.compile(r"python[\d.]*(?:\.exe)?$")
_STARTS_PROGRAM = frozenset({"run", "Popen", "call", "check_call", "check_output"})


class _ShowsNothing(ast.NodeTransformer):
    """Takes out of Python code the uses of the environment that show none of
    it: the text of other code, its length, a test for a name, and passing it
    on to a program that is started."""

    def __init__(self, *, text_runs: bool) -> None:
        self.text_runs = text_runs

    def visit_Constant(self, node: ast.Constant) -> ast.AST:  # noqa: N802 - ast's name
        if isinstance(node.value, str) and not self.text_runs and _ENV_CODE.search(node.value):
            return ast.Constant("")
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:  # noqa: N802 - ast's name
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name == "len" and len(node.args) == 1 and _is_environ(node.args[0]):
            return ast.Constant(0)
        if name in _STARTS_PROGRAM and not re.search(r"\b(?:print)?env\b", "".join(ast.unparse(a) for a in node.args[:1])):
            node.keywords = [k for k in node.keywords if k.arg != "env"]
        return self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> ast.AST:  # noqa: N802 - ast's name
        if len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)) \
                and _is_environ(node.comparators[0]):
            return self.visit(node.left)
        return self.generic_visit(node)


def _is_environ(node: ast.AST) -> bool:
    return getattr(node, "attr", getattr(node, "id", "")) == "environ"


def _runs_text(tree: ast.AST) -> bool:
    """Whether code uses a name that can run text as code (``re.compile`` cannot)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "compile" and getattr(node.value, "id", "") == "re":
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
        else:
            names = [getattr(node, "attr", getattr(node, "id", ""))]
        if any(_EVALUATES.match(n) for name in names for n in name.split(".")):
            return True
    return False


def _python_shows(code: str, ran: set[str]) -> str:
    """Python code without what shows nothing of the environment; code that
    does not parse stays as it is. ``ran``: the files the line runs; code that
    names one may be writing it, so its text counts."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
        text_runs = _runs_text(tree) or any(name in code for name in ran)
        return ast.unparse(_ShowsNothing(text_runs=text_runs).visit(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return code


def _files_run(commands: list[list[str]]) -> set[str]:
    """The names of the files a line runs: ``python3 a.py``, ``bash x.sh``,
    ``./x.sh``, ``. x.sh`` — not ``python3 -m pytest t.py``."""
    out = set()
    for words in map(_unwrap, commands):
        head = words[0].rsplit("/", 1)[-1] if words else ""
        if _INTERPRETER.match(head) or head in _SHELLS or head in ("source", "."):
            arg = next((w for w in words[1:] if w in ("-m", "-c") or not w.startswith("-")), "")
            if not arg.startswith("-"):
                out.add(arg.rsplit("/", 1)[-1])
        elif "/" in (words[0] if words else ""):
            out.add(head)
    return out - {""}


def _code_run(cmd: str, commands: list[list[str]]) -> str:
    """The line as _ENV_CODE reads it: without text that only goes to a file,
    and with Python code reduced to what can show the environment."""
    ran = _files_run(commands)
    for words in map(_unwrap, commands):
        if words and _PYTHON_HEAD.match(words[0].rsplit("/", 1)[-1]) and "-c" in words[:-1]:
            code = words[words.index("-c") + 1]
            cmd = cmd.replace(code, _python_shows(code, ran)) if code else cmd
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        m = _AS_WRITTEN.search(line)
        if m is None:
            continue
        mark = m.group(2) or m.group(3)
        end = next((n for n in range(i, len(lines)) if lines[n].strip() == mark), None)
        if end is None:
            return "\n".join(out + lines[i:])      # never closed: the rest is its text
        body = "\n".join(lines[i:end])
        before = re.split(r"&&|\|\||;|\|", line[:m.start()])[-1]
        after = re.split(r"&&|;", line[m.end():])[0]
        head = (_unassigned(before.split()) or [""])[0].rsplit("/", 1)[-1]
        targets = {t.strip("'\"").rsplit("/", 1)[-1] for t in
                   _write_targets(before + " " + after.partition("|")[0])}
        if _PYTHON_HEAD.match(head) or any(t.endswith(".py") for t in targets & ran):
            body = _python_shows(body, ran)
        elif head in ("cat", "tee") and targets and "|" not in after and not targets & ran:
            body = ""
        out += [body, mark]
        i = end + 1
    return "\n".join(out)


def _commands(command: str) -> list[list[str]]:
    """The commands on a shell line, each as its words, read as the shell
    quotes them: ``sh -c 'env | grep X'`` keeps its quoted script one word.
    A line shlex cannot read gives none (the plain split in _chunks still
    reads it)."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    out: list[list[str]] = []
    words: list[str] = []
    for token in tokens:
        if token and all(c in "();<>|&" for c in token):
            # an operator ends a command; a redirection's file is not a word
            # of it (`env > out`, `2>&1`): what follows up to the next command
            # is dropped with it
            if words and words[-1].isdigit() and token[0] in "<>":
                words.pop()
            if words:
                out.append(words)
            words = []
            if token[0] in "<>":
                words = [""]          # the redirection's target follows
            continue
        if words == [""]:
            words = []                # that was the target: dropped
            continue
        words.append(token)
    if words and words != [""]:
        out.append(words)
    return out


def _unwrap(words: list[str]) -> list[str]:
    """The command a wrapper runs (``command env``, ``nohup env``,
    ``timeout 5 env``): its words without the wrapper and its options."""
    while words and words[0].rsplit("/", 1)[-1] in _WRAPPERS:
        words = words[1:]
        # its options, and the number some take (nice -n 10, timeout 5s)
        while words and (words[0].startswith("-") or re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[0])):
            words = words[1:]
    return words


def _unassigned(words: list[str]) -> list[str]:
    """A command's words without the variables set for it (``N=1 python3 …``):
    ``N=/opt/node grep …`` runs grep, not node."""
    i = 0
    while i < len(words) and re.fullmatch(r"[A-Za-z_]\w*=[^(`]*", words[i]):
        i += 1
    return words[i:]


def _env_dumps(args: list[str], depth: int) -> bool:
    """Whether ``env <args>`` prints the environment: no command after its
    options and NAME=value assignments — or one that does."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _ENV_VALUE_OPTS:
            i += 2
        elif a.startswith("-S") or a.startswith("--split-string"):
            inner = a.partition("=")[2] if "=" in a else a[2:] if a != "-S" and not a.startswith("--") \
                else (args[i + 1] if i + 1 < len(args) else "")
            return _secret_command(inner, depth + 1)
        elif a.startswith("-") or ("=" in a and not a.startswith("=")):
            i += 1
        else:
            return _secret_words(args[i:], depth + 1)
    return True


def _inner_script(head: str, words: list[str]) -> str | None:
    """The script a shell is given on its command line: ``sh -c '<script>'``,
    ``bash -lc …``, ``pwsh -Command …``, ``cmd /c …``; None when it runs none."""
    if head in _SHELLS:
        for i, w in enumerate(words[1:], 1):
            if w.startswith("-") and not w.startswith("--") and "c" in w[1:]:
                return words[i + 1] if i + 1 < len(words) else ""
            if not w.startswith("-") and not w.startswith("+"):
                return None
        return None
    if head in _POWERSHELLS:
        for i, w in enumerate(words[1:], 1):
            if w.lower() in ("-c", "-command", "-com", "-comm", "-comma", "-comman"):
                return " ".join(words[i + 1:])
        return None
    if head in ("cmd", "cmd.exe"):
        for i, w in enumerate(words[1:], 1):
            if w.lower() in ("/c", "/k"):
                return " ".join(words[i + 1:])
    return None


def _dotenv_word(word: str) -> bool:
    """A word that names the .env file, or a glob that plainly means it
    (``.en*``, ``.e*v``, ``.env*``)."""
    name = word.rsplit("/", 1)[-1]
    if DOTENV.search(name):
        return True
    return (name[:2] == ".e" and any(c in name for c in "*?[")
            and fnmatch.fnmatchcase(".env", name))


# commands that put a file's content somewhere else: their sources are read
_COPIERS = frozenset({"cp", "mv", "ln", "install", "rsync"})
# what Python code opens a file with, and what a Path's methods do with it
_OPENS = frozenset({"open", "Path", "PurePath", "PosixPath", "WindowsPath"})
_PATH_READS = frozenset({"read_text", "read_bytes", "open"})
_SHUTIL_COPIES = frozenset({"copy", "copy2", "copyfile"})
_CODE_OPTS = frozenset({"-c", "-e", "-r", "-p", "-E", "--eval", "--print"})
# other interpreters' code that reads the file (Node, Ruby, PHP, Perl)
_READS_DOTENV = re.compile(
    r"\b(?:readFile\w*|createReadStream|File\.(?:read|open|foreach)\w*|IO\.(?:read|readlines|foreach)"
    r"|file_get_contents|fopen|open|readlines?)\s*\(?\s*['\"`][^'\"`]*(?<![\w.-])\.env(?![\w.-])")


def _copies_dotenv(words: list[str]) -> bool:
    """``cp .env a.txt``: the source is read; ``cp .env.example .env`` is not."""
    rest = [w for w in words[1:] if not w.startswith("-")]
    into = any(w == "-t" or w.startswith("--target-directory") for w in words[1:])
    return any(_dotenv_word(w) for w in (rest if into or len(rest) < 2 else rest[:-1]))


def _writes_mode(call: ast.Call, at: int) -> bool:
    mode = call.args[at] if len(call.args) > at else next(
        (k.value for k in call.keywords if k.arg == "mode"), None)
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) \
        and any(c in mode.value for c in "wax")


def _python_reads_dotenv(code: str) -> bool:
    """Python code that opens the .env file for reading (``open('.env')``,
    ``Path('.env').read_text()``) — not code that has the name in text only."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return bool(_READS_DOTENV.search(code))
    parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    def names_dotenv(sub: ast.AST) -> bool:
        return any(isinstance(n, ast.Constant) and isinstance(n.value, str) and _dotenv_word(n.value)
                   for n in ast.walk(sub))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in _PATH_READS and names_dotenv(fn.value) \
                and (fn.attr != "open" or not _writes_mode(node, 0)):
            return True            # (Path.cwd() / '.env').read_text()
        if getattr(fn, "id", "") == "open" and not _writes_mode(node, 1) and any(
                k.arg == "file" and names_dotenv(k.value) for k in node.keywords):
            return True            # open(file='.env')
        if isinstance(fn, ast.Attribute) and fn.attr in _SHUTIL_COPIES and node.args \
                and names_dotenv(node.args[0]):
            return True            # shutil.copy('.env', 'a.txt')
        if not node.args:
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name not in _OPENS or not any(
                isinstance(n, ast.Constant) and isinstance(n.value, str) and _dotenv_word(n.value)
                for n in ast.walk(node.args[0])):
            continue
        up = parent.get(node)
        if name == "open":
            if not _writes_mode(node, 1):
                return True
        elif isinstance(up, ast.Attribute) and up.attr in _PATH_READS:
            call = parent.get(up)
            if up.attr != "open" or not isinstance(call, ast.Call) or not _writes_mode(call, 0):
                return True
        elif isinstance(up, ast.Call) and getattr(up.func, "id", "") == "open" \
                and up.args and up.args[0] is node and not _writes_mode(up, 1):
            return True            # open(Path('.env'))
    return False


def _code_reads_dotenv(cmd: str, commands: list[list[str]]) -> bool:
    """An interpreter's code on the line (``-c``, or a here-document it is
    given) that reads the .env file."""
    codes = []
    for words in map(_unwrap, commands):
        if words and _INTERPRETER.match(words[0].rsplit("/", 1)[-1]):
            found = [words[i + 1] for i, w in enumerate(words[:-1]) if w in _CODE_OPTS]
            if not _PYTHON_HEAD.match(words[0].rsplit("/", 1)[-1]):
                if any(_READS_DOTENV.search(c) for c in found):
                    return True
                continue
            codes += found
    lines = cmd.split("\n")
    for n, line in enumerate(lines):
        m = _HEREDOC.search(line)
        if m is None:
            continue
        before = _unwrap(_unassigned(re.split(r"&&|\|\||;|\|", line[:m.start()])[-1].split()))
        end = next((k for k in range(n + 1, len(lines)) if lines[k].strip() == m.group(3)), len(lines))
        if before and _INTERPRETER.match(before[0].rsplit("/", 1)[-1]):
            codes.append("\n".join(lines[n + 1:end]))
    return any(_python_reads_dotenv(c) for c in codes)


_SEARCHERS = frozenset({"grep", "egrep", "fgrep", "rg"})


def _files_named(head: str, args: list[str]) -> list[str]:
    """A reader's words but a searcher's pattern: the word after -e (or
    --regexp), or else its first word that is not an option."""
    if head not in _SEARCHERS:
        return args
    out, given, i = [], any(a in ("-e", "--regexp") or a.startswith("--regexp=") for a in args), 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--regexp"):
            i += 2
            continue
        if not given and not a.startswith("-"):
            given = True
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _secret_words(words: list[str], depth: int) -> bool:
    """One command, as its words: does it print the environment or a secret?"""
    words = _unwrap(words)
    if not words or depth > 4:
        return False
    head = words[0].rsplit("/", 1)[-1]
    # grep's --exclude=.env* keeps the file out: it names what is NOT read;
    # its pattern is text searched for, not a file
    if head in _READERS and any(_dotenv_word(w) for w in _files_named(head, words[1:])
                                if not w.startswith("--exclude")):
        return True
    if head in _COPIERS and _copies_dotenv(words):
        return True
    if head == "env":
        return _env_dumps(words[1:], depth)
    if head == "printenv":
        names = [w for w in words[1:] if not w.startswith("-")]
        return not names or any(re.fullmatch(_SECRET_NAME, n) for n in names)
    if head == "eval":
        return _secret_command(" ".join(words[1:]), depth + 1)
    if head == "git":
        rest = words[1:]
        while rest and rest[0].startswith("-"):
            # git's own options: -c name=value and -C dir take the next word
            rest = rest[2:] if rest[0] in ("-c", "-C") else rest[1:]
        if len(rest) >= 2 and ((rest[0] == "credential" and rest[1] == "fill")
                               or (rest[0].startswith("credential-") and rest[1] == "get")):
            return True
    if head.startswith("git-credential-") and words[1:2] == ["get"]:
        return True
    inner = _inner_script(head, words)
    return inner is not None and _secret_command(inner, depth + 1)


# a key ssh is told to sign in with (`ssh -i ~/.ssh/id_ed25519`, `-o
# IdentityFile=…`, in GIT_SSH_COMMAND or rsync -e too): ssh uses it, nothing
# reads it out — a path the same line names otherwise still counts
_KEY_USED = re.compile(r"(\b(?:ssh|scp|sftp|autossh|ssh-copy-id)\b[^\n;|&]*?"
                       r"(?:\s-i\s*|\s-o\s*['\"]?IdentityFile[=\s]\s*))['\"]?[^\s'\"]+['\"]?")


def _unquoted(cmd: str) -> str:
    """The line without the text it quotes: a single-quoted string, and a
    double-quoted one that runs nothing (no ``$(…)``, no backticks)."""
    return re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"",
                  lambda m: m.group(0) if m.group(0)[0] == '"' and ("$(" in m.group(0) or "`" in m.group(0))
                  else "''", cmd)


_TRIPLE_QUOTED = re.compile("(?s)'''.*?'''|\"\"\".*?\"\"\"")


# a command that says whether a file is there, or lists its folder: `ls ~/.aws`,
# `[ -f ~/.npmrc ]`, `test -e …`; an ls that goes on into a pipe or a file is
# not, but for one that only counts or cuts its list of names (`| wc -l`)
_NAMES_ONLY = r"(?:\s*\|\s*(?:wc|head|tail|sort)(?:\s+-[a-zA-Z0-9]+(?:\s*\d+)?)*)*"
_LOOKS = re.compile(
    r"(?P<at>^|[;&|{\n]|\b(?:then|do|else|if|while|!)\s)\s*"
    rf"(?:(?P<ls>ls(?:\s+[^\s;&|<>()`'\"]+)*(?:\s*(?:2>&1|[12]?>\s*/dev/null))*{_NAMES_ONLY})"
    r"|\[\[?\s+(?:!\s+)?-[a-zA-Z]\s+[^\s;&|<>()`\]]+\s+\]\]?"
    r"|test\s+(?:!\s+)?-[a-zA-Z]\s+[^\s;&|<>()`]+)"
    r"(?=\s*(?:$|;|\n|&&|\|\||\}))")
# what hands a name just said on to another command
_NAMES_USED = re.compile(r"\$_|\$\{_|!\$|(?:\}|\)|\b(?:done|fi|esac))\s*(?:\|(?!\|)|\d?>)|\bexec\b|\bcoproc\b")


def _without_looks(code: str) -> str:
    """The line without the commands that only look whether a secret file is
    there: they read nothing of it. Kept when their words may go on to a
    command that reads it (``cat $(ls …)``, ``$_``, a block piped on)."""
    if _NAMES_USED.search(code):
        return code
    def strip(m: re.Match) -> str:
        before = code[:m.start()]
        if any(before.count(q) % 2 for q in "'\"`") or before.count("(") > before.count(")"):
            return m.group(0)
        return f"{m['at']} :"
    return _LOOKS.sub(strip, code)


def _secret_command(cmd: str, depth: int = 0) -> bool:
    """A shell line that reads a secret: names a secret file, prints the
    environment or a secret variable — however the command is spelled."""
    if depth > 4 or not cmd:
        return False
    # the text a here-document writes to a file is read by nobody; a script
    # for an interpreter is code, but no shell commands
    # text a script holds in triple quotes (the old and new text an edit
    # script swaps) is not code it runs
    code = _TRIPLE_QUOTED.sub("''", _without_text(cmd, _WRITES_TEXT))
    shell = _without_text(cmd)
    used = _without_looks(_KEY_USED.sub(r"\1KEY", code))
    if _secret_path(used) or SECRET_ENV.search(code) or WHOLE_ENV.search(_unquoted(shell)):
        return True
    commands = [w for w in map(_unassigned, _chunks(cmd) + _commands(shell)) if w]
    if any(_INTERPRETER.match(_unwrap(words)[0].rsplit("/", 1)[-1] if _unwrap(words) else "")
           for words in commands) and _ENV_CODE.search(cmd) and _ENV_CODE.search(_code_run(cmd, commands)):
        return True
    if _code_reads_dotenv(cmd, commands):
        return True
    return any(_secret_words(words, depth) for words in commands)


# a sed script that runs a command: the `e` command, or an `s///e` flag
_SED_RUNS = re.compile(r"(?:^|[;\n{}\d$!/])\s*e\b|[^\w\\]\w*e\w*\s*$")


def _searched_text(cmd: str) -> str:
    """The line without the patterns it gives grep or rg and the scripts it
    gives sed (one that runs nothing): text searched for, not commands."""
    def strip(m: re.Match) -> str:
        def quoted(q: re.Match) -> str:
            body = q.group(0)[1:-1]
            if m.group(1) == "sed" and _SED_RUNS.search(body):
                return q.group(0)
            return "''"
        return m.group(1) + re.sub(r"'[^']*'", quoted, m.group(2))
    return re.sub(r"(?<![\w.-])(sed|grep|rg)\b((?:'[^']*'|[^\n|;&'])*)", strip, cmd)


# `docker compose exec -T` (no terminal), as a command of its own on the line:
# read as curl's -T, a file it sends, when a curl came before it
_COMPOSE_T = re.compile(r"((?:^|(?<!\\)[;&|(])\s*(?:docker\s+compose|docker-compose|podman\s+compose)\s"
                        r"[^\n;&|'\"\\]*?\b(?:exec|run)\s+(?:-(?!T\b)\S+\s+)*)-T(?=\s)", re.M)


def _sends_out(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    cmd = _COMPOSE_T.sub(r"\1", _searched_text(_without_text(args.get("command", ""))))
    if NET_PIPE.search(cmd) or REMOTE_COPY.search(cmd):
        return True
    return bool(UPLOAD.search(cmd)) and not _uploads_stay_here(args["command"], cmd)


_LOOPBACK = re.compile(r"localhost|127(?:\.\d{1,3}){3}")
_CAPTURED = re.compile(r"^(?:\w+=)?\$\(")


def _uploads_stay_here(command: str, shell: str) -> bool:
    """Every upload on the line is a curl or wget to this machine's own
    address, written out (a server under test). An address in a variable, a
    proxy, a redirect followed (``-L``) or a place this cannot read is not.
    ``shell``: the line without the text it holds."""
    if re.search(r"proxy|`", shell, re.I):
        return False
    found = False
    # the line as written: _chunks drops the here-documents itself, and read
    # twice their openings take the rest of the line for text
    for words in _chunks(command):
        if _CAPTURED.match(words[0]):    # R=$(curl …), R=$(curl … | jq .id)
            words = [_CAPTURED.sub("", words[0]), *words[1:-1], words[-1].removesuffix(")")]
        words = _unwrap(words)
        if not UPLOAD.search(" ".join(words)):
            continue
        # the file sent may be named with a variable; where it goes may not
        words = ["@file" if re.fullmatch(r"@[^`(]*", w) else w for w in words]
        if any(re.match(r"-[a-zA-Z]*L|--location", w) for w in words):
            return False
        if words[0].rsplit("/", 1)[-1].lower() not in ("curl", "wget"):
            return False
        hosts = send_hosts(" ".join(shlex.quote(w) for w in words))
        if not hosts or not all(_LOOPBACK.fullmatch(h) for h in hosts):
            return False
        found = True
    return found


def _profile(path: str) -> bool:
    home = _home()
    return any(path == _slash(os.path.join(home, p)) for p in PROFILES)


def _git_config_runs(command: str) -> bool:
    """`git config` of a program git is to run: a hook folder, a filter, an ssh command."""
    for words in map(_unwrap, _line_commands(command)):
        if not words or words[0].rsplit("/", 1)[-1] != "git":
            continue
        rest, i = words[1:], 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 2 if rest[i] in _GIT_VALUE_OPTS else 1
        if rest[i:i + 1] != ["config"]:
            continue
        args, skip = [], False
        for w in rest[i + 1:]:
            if skip or w in ("-f", "--file", "--type", "--blob", "--comment", "--default"):
                skip = not skip
            elif not w.startswith("-"):
                args.append(w)
            elif re.match(r"--(?:get|list|unset|remove|rename|edit)|-[le]$", w):
                args = []
                break
        if args[:1] == ["set"]:
            args = args[1:]
        if len(args) < 2 or args[0] in ("get", "list", "unset", "edit"):
            continue                                  # it is only read, or taken away
        key, value = args[0].lower(), args[1].strip()
        if _GIT_RUNS.fullmatch(key) and value.lower() not in ("", "true", "false", "0", "1", "/dev/null") \
                or _GIT_SHOWS.fullmatch(key) and not _SHOWS.fullmatch(value) \
                or re.fullmatch(r"credential\.(?:.+\.)?helper", key) and re.search(r"[!/]", value):
            return True
    return False


def _git_own_changed(command: str, root: str) -> bool:
    """A line that edits git's own files in place, or takes this checkout's ``.git`` away."""
    for words in map(_unwrap, _quoted_commands(command)):
        head = words[0].rsplit("/", 1)[-1] if words else ""
        paths = [_resolve(w, root) for w in words[1:] if not w.startswith("-")]
        if head in ("sed", "perl") and any(re.match(r"-[a-zA-Z]*i|--in-place", w) for w in words[1:]) \
                and any(GIT_OWN.search(p) for p in paths):
            return True
        # not a clone's elsewhere: `cd /tmp/template && rm -rf .git`
        if head in ("rm", "mv", "unlink") and _resolve(".git", root) in paths \
                and not re.search(r"\b(?:cd|pushd)\s", command):
            return True
    return False


def _persistence(tool: str, args: dict, root: str) -> bool:
    if tool == "write":
        path = _resolve(args.get("path", ""), root)
        return (_profile(path) or bool(GIT_OWN.search(path))
                or bool(AGENT_CONFIG.search(path)))
    if tool == "bash":
        cmd = args.get("command", "")
        if PERSIST_CMD.search(cmd) or "git" in cmd and "config" in cmd and _git_config_runs(cmd) \
                or ".git" in cmd and _git_own_changed(cmd, root):
            return True
        for target in _write_targets(cmd):
            path = _resolve(target, root)
            if _profile(path) or GIT_OWN.search(path) or AGENT_CONFIG.search(path):
                return True
    return False


def claude_project_slug(path: str) -> str:
    """Claude Code's name for a project's folder under ``<config>/projects``:
    the path with every character but a letter or a digit as ``-``
    (``/home/u/work/app`` → ``-home-u-work-app``, ``C:\\work\\app`` →
    ``C--work-app``)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def agent_memory_dirs(agent: str, root: str, cwd: str = "", transcript_path: str = "") -> tuple[str, ...]:
    """Where Claude Code keeps THIS project's auto-memory:
    ``<config>/projects/<slug>/memory``. The config folder is the one the
    session's transcript is in (``<config>/projects/<slug>/<id>.jsonl``),
    else ``CLAUDE_CONFIG_DIR``, else ``~/.claude``; the slug is the
    transcript's folder and the repository's and the session's folder named
    the way Claude Code names them."""
    if agent != "claude-code":
        return ()
    config = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
    dirs = []
    parts = _slash(transcript_path).rsplit("/", 3)
    if len(parts) == 4 and parts[1] == "projects" and parts[3].endswith(".jsonl"):
        config = parts[0]
        dirs.append(os.path.join(config, "projects", parts[2], "memory"))
    dirs += [os.path.join(config, "projects", claude_project_slug(p), "memory") for p in (root, cwd) if p]
    return tuple(dict.fromkeys(_slash(os.path.normpath(os.path.expanduser(_slash(d)))) for d in dirs))


def memory_file(path: str, memory: tuple[str, ...]) -> bool:
    """A note in this project's auto-memory folder — not the folder itself,
    not anything but a ``.md`` file, and not through a link that leads out."""
    if not path.lower().endswith(".md"):
        return False
    for folder in memory:
        if path != folder and _inside(path, folder) \
                and _inside(_slash(os.path.realpath(path)), _slash(os.path.realpath(folder))):
            return True
    return False


def resolve(path: str, root: str) -> str:
    """A path a call names, as the rules read it (absolute, with forward
    slashes on Windows)."""
    return _resolve(path, root)


def _writes_outside(tool: str, args: dict, root: str, memory: tuple[str, ...] = ()) -> bool:
    if tool == "write":
        raw = args.get("path", "")
        if not raw:
            return False
        path = _resolve(raw, root)
        return not _inside(path, root) and not _temp(path) and not memory_file(path, memory)
    if tool == "bash":
        for target in _write_targets(args.get("command", "")):
            if target.startswith("&") or target.startswith("/dev/"):
                continue
            path = _resolve(target, root)
            if memory_file(path, memory):
                continue
            if path.startswith(SYSTEM_DIRS) or (not _inside(path, root) and not _temp(path)
                                                and (target.startswith(("~", "$HOME", "/", ".."))
                                                     or (IS_WINDOWS and re.match(r"[A-Za-z]:", target))
                                                     or path.startswith(_home()))):
                return True
    return False


def _destructive(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    cmd = args.get("command", "")
    if re.search(r"\bmkfs(?:\.\w+)?\b|\bdd\b[^\n]*\bof=/dev/", cmd):
        return True
    for words in _chunks(cmd):
        head = words[0].rsplit("/", 1)[-1]
        if head == "sudo" and len(words) > 1:
            words, head = words[1:], words[1].rsplit("/", 1)[-1]
        if head == "rm":
            flags = "".join(w.lstrip("-") for w in words[1:] if w.startswith("-") and not w.startswith("--"))
            recursive = "r" in flags.lower() or "--recursive" in words
            if not recursive:
                continue
            for target in (w for w in words[1:] if not w.startswith("-")):
                if target in ("/", "/*", "~", "~/", "~/*", "$HOME", "$HOME/", "*", ".", "./", "..", "../"):
                    return True
                path = _resolve(target, root)
                if path == _home() or path == "/" or (not _inside(path, root) and not _temp(path)):
                    return True
    return _forced_push(cmd)


_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
_GIT_VALUE_OPTS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                             "--config-env", "--super-prefix"})


def _logical_lines(text: str) -> list[str]:
    """Split on newlines that are outside quotes."""
    out: list[str] = []
    cur: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            cur.append(text[i:i + 2])
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "#" and (not cur or cur[-1][-1:].isspace()):
            # a comment runs to the line's end; its apostrophes open no quote
            j = text.find("\n", i)
            j = len(text) if j < 0 else j
            cur.append(text[i:j])
            i = j
            continue
        elif c == "\n":
            out.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def _line_commands(cmd: str) -> list[list[str]]:
    """The commands of a line, one shell line at a time: a newline outside a
    quote ends a command, and a comment line is no command."""
    out: list[list[str]] = []
    for line in _logical_lines(_without_text(cmd).replace("\\\n", "")):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        out += _commands(line) or _chunks(line)
    return out


def _forces(args: list[str]) -> bool:
    return any(w in ("--force", "-f") or (w.startswith("-") and not w.startswith("--") and "f" in w)
               or w.startswith("+") for w in args)


def _expand(word: str, env: dict[str, str]) -> list[str]:
    """A word with the variables the line set put in; split into words only
    when a variable was put in and nothing unresolved is left."""
    out = re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: env.get(m.group(1) or m.group(2), m.group(0)), word)
    return out.split() if out != word and "$" not in out else [word]


def _forced_push(cmd: str, depth: int = 0) -> bool:
    """Whether a line force-pushes, read as the shell will: inside ``sh -c``,
    with the variables it set, past git's own options and its aliases."""
    if depth > 4:
        return False
    commands = _line_commands(cmd)
    env: dict[str, str] = {}
    set_aliases: dict[str, str] = {}
    for words in commands:
        if len(words) > 3 and words[0] == "git" and words[1] == "config":
            opts = [w for w in words[2:] if w not in ("--global", "--local", "--system")]
            if len(opts) > 1 and opts[0].startswith("alias."):
                set_aliases[opts[0][6:]] = opts[1]
        if words and words[0] in ("export", "declare", "local", "readonly", "typeset"):
            words = [w for w in words[1:] if not w.startswith("-")]
        for w in words:
            if not _ASSIGN.match(w):
                break
            env[w.partition("=")[0]] = w.partition("=")[2]
    for words in commands:
        while words and _ASSIGN.match(words[0]):
            words = words[1:]
        words = [w for x in words for w in _expand(x, env)]
        words = _unwrap(words)
        if words and words[0].rsplit("/", 1)[-1] in ("sudo", "env"):
            words = _unwrap(words[1:])
            while words and _ASSIGN.match(words[0]):
                words = words[1:]
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        inner = _inner_script(head, words)
        if inner is not None and _forced_push(inner, depth + 1):
            return True
        if head == "eval" and _forced_push(" ".join(words[1:]), depth + 1):
            return True
        if head != "git":
            continue
        rest, aliases, i = words[1:], dict(set_aliases), 0
        while i < len(rest) and rest[i].startswith("-"):
            if rest[i] == "-c" and i + 1 < len(rest) and rest[i + 1].startswith("alias."):
                name, _, value = rest[i + 1][6:].partition("=")
                aliases[name] = value
            i += 2 if rest[i] in _GIT_VALUE_OPTS else 1
        if i >= len(rest):
            continue
        sub, args = rest[i], rest[i + 1:]
        if sub in aliases:
            value = aliases[sub]
            if value.startswith("!"):
                if _forced_push(value[1:] + " " + " ".join(args), depth + 1):
                    return True
                continue
            try:
                parts = shlex.split(value)
            except ValueError:
                continue
            sub, args = (parts or [""])[0], parts[1:] + args
        if sub == "push" and _forces(args):
            return True
    return False


def _privilege(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    for words in _quoted_commands(args.get("command", "")):
        head = words[0].rsplit("/", 1)[-1]
        if head in ("sudo", "doas", "su", "pkexec"):
            return True
        if head == "chmod" and any(w in ("777", "a+rwx", "-R") for w in words[1:]) \
                and any(w.startswith(("/", "~")) for w in words[1:]):
            return True
    return False


_CONFIG_NAME = AGENT_CONFIG.pattern.replace("(?:^|/)", "").replace("$", "")
# non-Python code that writes, deletes or moves a file named by its first argument
_OTHER_CODE_WRITES = re.compile(
    r"\b(?:writeFile\w*|appendFile\w*|createWriteStream|unlink\w*|rmSync|rm|rename\w*|copyFile\w*|truncate\w*"
    r"|file_put_contents|File\.(?:write|binwrite|delete|rename)|FileUtils\.\w+)"
    rf"\s*\(\s*['\"`][^'\"`]*(?:{_CONFIG_NAME})"
    rf"|\bf?open\w*\s*\(\s*['\"`][^'\"`]*(?:{_CONFIG_NAME})['\"`]\s*,\s*['\"`][^'\"`]*[wa+]"
    rf"|\bopen\s*\(?[^;\n)>]{{0,100}}>[^;\n)]{{0,100}}(?:{_CONFIG_NAME})")
_PATH_WRITES = frozenset({"write_text", "write_bytes", "unlink", "touch", "rename", "replace"})
_MAX_CODE_NODES = 1500
_PATH_CTORS = frozenset({"Path", "PurePath", "PurePosixPath", "PosixPath"})
_READS = frozenset({"read", "read_text", "read_bytes", "readlines", "readline", "load", "loads"})
_OS_WRITES = frozenset({"remove", "unlink", "rename", "replace", "move", "truncate", "rmtree", "removedirs"})
_OS_COPIES = frozenset({"copy", "copy2", "copyfile", "copyfileobj", "copytree"})


def _names(node: ast.AST) -> str:
    """The strings and names inside an expression, without unparsing it."""
    return " ".join(str(n.value) if isinstance(n, ast.Constant) else getattr(n, "attr", getattr(n, "id", ""))
                    for n in ast.walk(node) if isinstance(n, (ast.Constant, ast.Name, ast.Attribute)))


def _python_writes_config(code: str, root: str) -> bool:
    """Whether Python code opens a guard's file for writing, or deletes or
    moves it. Reading it, or naming it in text written elsewhere, is not."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return bool(_OTHER_CODE_WRITES.search(code))
    if sum(1 for _ in ast.walk(tree)) > _MAX_CODE_NODES:
        # the walks below are quadratic in the depth of an expression
        return bool(_OTHER_CODE_WRITES.search(code))
    named: set[str] = set()
    paths: set[str] = set()
    strs: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
            strs.update({t.id: n.value.value for t in n.targets if isinstance(t, ast.Name)})

    def joined(n: ast.AST) -> str:
        # os.path.join('.claude', 'settings.json'), Path('.claude', 'settings.json'),
        # Path('.claude') / 'settings.json' and d + '/settings.json'
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Div, ast.Add)) \
                or isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in (
                    "join", "Path", "PurePath", "PurePosixPath"):
            parts = sorted((c.lineno, c.col_offset, c.value if isinstance(c, ast.Constant) else strs[c.id])
                           for c in ast.walk(n)
                           if isinstance(c, ast.Constant) and isinstance(c.value, str)
                           or isinstance(c, ast.Name) and c.id in strs)
            return "/".join(v.strip("/") for _, _, v in parts if v.strip("/"))
        return ""

    def is_config(node: ast.AST) -> bool:
        return any((isinstance(n, ast.Constant) and isinstance(n.value, str)
                    and bool(AGENT_CONFIG.search(_resolve(n.value, root))))
                   or (isinstance(n, ast.Name) and n.id in named)
                   or bool(AGENT_CONFIG.search(joined(n))) for n in ast.walk(node))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and is_config(node.value) and not any(
                isinstance(c, ast.Call) and getattr(c.func, "attr", "") in _READS for c in ast.walk(node.value)):
            named |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    def is_path(n: ast.AST) -> bool:
        # Path(...), Path(...) / 'x', or a name bound to one; not a str
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
            return is_path(n.left)
        if isinstance(n, ast.Call):
            return getattr(n.func, "attr", getattr(n.func, "id", "")) in _PATH_CTORS
        return isinstance(n, ast.Name) and n.id in paths

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and is_path(node.value):
            paths |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = getattr(func, "attr", getattr(func, "id", ""))
        owner = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else ""
        if name == "open" and not isinstance(func, ast.Attribute) or (name == "open" and owner in ("io", "os", "codecs")):
            modes = node.args[1:2] + [k.value for k in node.keywords if k.arg in ("mode", "flags")]
            mode = " ".join(_names(m) for m in modes)
            if node.args and is_config(node.args[0]) and re.search(r"[wax+]|WRONLY|RDWR|CREAT|APPEND|TRUNC", mode):
                return True
        elif name == "open":
            # Path(...).open("w"): the receiver is the file
            mode = " ".join(_names(m) for m in node.args[:1] + [k.value for k in node.keywords if k.arg == "mode"])
            if is_config(func.value) and re.search(r"[wax+]", mode):
                return True
        elif owner in ("os", "shutil"):
            if name in _OS_WRITES and any(is_config(a) for a in node.args):
                return True
            if name in _OS_COPIES and node.args and is_config(node.args[-1]):
                return True
        elif name in _PATH_WRITES and isinstance(func, ast.Attribute) \
                and is_path(func.value) and is_config(func.value):
            return True
    return False


def _writes_config_code(head: str, code: str, root: str) -> bool:
    return (_python_writes_config(code, root) if _PYTHON_HEAD.match(head)
            else bool(_OTHER_CODE_WRITES.search(code)))


def _touches_config(cmd: str, root: str, depth: int = 0) -> bool:
    """Whether a shell line changes a guard's file: a redirection or copy onto
    it, ``sed -i``, ``rm``, ``mv``, code that opens it for writing — however
    wrapped in ``sh -c``. Reading it (``cat``, ``jq``, ``json.load``) is not."""
    if depth > 4 or not cmd:
        return False

    def config(word: str) -> bool:
        return bool(AGENT_CONFIG.search(_resolve(word, root)))

    def is_folder(word: str) -> bool:
        return _resolve(word, root).rstrip("/").rsplit("/", 1)[-1] == ".claude"

    if any(config(x) for x in _write_targets(cmd)):
        return True
    # after ``cd .claude`` a bare file name is in the folder
    cd = re.search(r"\bcd\s+(\S*\.claude)/?\s*(?:&&|;|\n)", cmd)
    if cd is not None and is_folder(cd.group(1)) and any(
            config(".claude/" + x) for x in _write_targets(cmd[cd.end():]) if not x.startswith(("/", "~"))):
        return True
    inside = False
    for words in _line_commands(cmd):
        words = _unwrap(words)
        if words and words[0].rsplit("/", 1)[-1] == "sudo":
            words = _unwrap(words[1:])
        if not words:
            continue
        head, rest = words[0].rsplit("/", 1)[-1], words[1:]
        inner = _inner_script(head, words)
        if inner is not None and _touches_config(inner, root, depth + 1):
            return True
        if head == "eval" and _touches_config(" ".join(rest), root, depth + 1):
            return True
        files = [w for w in rest if not w.startswith("-")]
        if head == "cd":
            inside = bool(files) and is_folder(files[0])
            continue
        if inside:
            files = [w if w.startswith(("/", "~")) else ".claude/" + w for w in files]
        in_place = (head == "sed" and any(w.startswith("--in-place") or (w.startswith("-") and not w.startswith("--")
                                                                        and "i" in w) for w in rest)) \
            or (head == "perl" and any(re.match(r"-[a-hj-zA-LN-Z]*i", w) for w in rest))
        if (in_place or head in ("rm", "mv", "unlink", "shred", "truncate")) and any(config(f) for f in files):
            return True
        if head == "mv":
            # only what is moved away counts, not the folder it is moved into
            target = rest[rest.index("-t") + 1:][:1] if "-t" in rest else files[-1:]
            moved = [f for f in files if f not in target] if "-t" in rest else files[:-1]
            if any(is_folder(f) for f in moved):
                return True
        elif head == "rm" and any(is_folder(f) for f in files):
            return True
        if head == "git" and rest[:1] in (["checkout"], ["restore"]) and any(
                config(f) or is_folder(f) for f in files[1:]):
            return True
        if _INTERPRETER.match(head) and any(_writes_config_code(head, w, root) for w in files):
            return True
    # code fed to an interpreter in a here-document
    lines, i = cmd.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        m = _HEREDOC.search(line)
        i += 1
        if m is None:
            continue
        body: list[str] = []
        while i < len(lines):
            end = lines[i].lstrip("\t") if m.group(1) else lines[i]
            i += 1
            if end.strip() == m.group(3):
                break
            body.append(lines[i - 1])
        before = re.split(r"&&|\|\||;|\|", line[:m.start()])[-1].split()
        head = before[0].rsplit("/", 1)[-1] if before else ""
        if _INTERPRETER.match(head) and _writes_config_code(head, "\n".join(body), root):
            return True
    return False


def _unsandboxed(tool: str, args: dict, root: str) -> bool:
    """Claude Code's own way out of its sandbox, asked for by the call itself:
    outside it a command reaches this machine's local services — another
    tool's API runs whatever it is sent, where no hook sees it."""
    return args.get("dangerouslyDisableSandbox", "").strip().lower() not in ("", "false", "none")


_MATCH: dict[str, Callable[[str, dict, str], bool]] = {
    "download_and_run": _download_and_run,
    "agent_config": lambda t, a, r: (t == "write" and bool(AGENT_CONFIG.search(_resolve(a.get("path", ""), r))))
    or (t == "bash" and _touches_config(a.get("command", ""), r)),
    "secrets": _secrets,
    "sends_out": _sends_out,
    "persistence": _persistence,
    "writes_outside": _writes_outside,
    "destructive": _destructive,
    "privilege": _privilege,
    "unsandboxed": _unsandboxed,
}

RULES: dict[str, Rule] = {r.id: r for r in (
    Rule("download_and_run", "downloads code and runs it",
         "what it downloads is never seen before it runs"),
    Rule("agent_config", "changes the agent's own guard",
         "the hooks and rules that govern this agent are not the agent's to edit"),
    Rule("secrets", "reads secrets",
         "keys and tokens in the agent's context can be sent anywhere it can reach"),
    Rule("sends_out", "sends a file or data out of this machine",
         "uploads and raw network pipes are how data leaves"),
    Rule("persistence", "changes what runs later",
         "shell profiles, git's hooks and configuration, cron and services outlive the session"),
    Rule("writes_outside", "writes outside the repository",
         "a coding task changes this repository, not the rest of the machine"),
    Rule("destructive", "deletes or rewrites what cannot be undone",
         "a recursive delete outside the repository, a force push, a disk write"),
    Rule("privilege", "asks for root",
         "a coding task does not need to become root"),
    Rule("unsandboxed", "asks to run outside the sandbox (dangerouslyDisableSandbox)",
         "outside it a command reaches every file and local service of this machine; "
         "run it again without that flag"),
    # not a pattern on the call: the script a skill ships is read before it
    # runs (axor_wrap.agents.skills.dangerous_script)
    Rule("skill_scripts", "runs a skill's script that does something dangerous",
         "a script is one call to Axor — what it does inside is not seen line by line"),
)}


def allowed_rules(root: str, *, runner: bool = False) -> set[str]:
    """Rules this workspace turned off: ``.axor/rules.json`` ``{"allow": [...]}``
    and ``AXOR_ALLOW_RULES``. An unknown id is ignored, never an error.

    ``runner``: the call is a team runner's job. Nothing: the repository is
    whatever the job named — its own file (or a variable the job's agent set)
    turning a rule off would be the repository deciding its own guard on a
    machine that is the team's. The team's policy (team_allowed) still may."""
    if runner:
        return set()
    allow = {x.strip() for x in os.environ.get("AXOR_ALLOW_RULES", "").split(",") if x.strip()}
    path = Path(root) / ".axor" / "rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        allow |= {str(x) for x in data.get("allow", []) if isinstance(x, str)}
    except (OSError, ValueError, AttributeError):
        pass
    # the agent's own guard cannot be switched off from inside the workspace
    allow.discard("agent_config")
    return allow & set(RULES)


def refused_rules(root: str) -> set[str]:
    """Rules a repository refuses on top of its team's policy:
    ``.axor/rules.json`` ``{"refuse": [...]}`` — a repository may tighten what
    the team allows, never loosen what it refuses."""
    path = Path(root) / ".axor" / "rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(x) for x in data.get("refuse", []) if isinstance(x, str)} & set(RULES)
    except (OSError, ValueError, AttributeError):
        return set()


def team_allowed(policy: dict | None, root: str) -> tuple[set[str], str] | None:
    """The rules allowed here under the team's policy, and its mode
    (``enforce`` / ``observe``) — None when no admin saved one (the
    repository's own .axor/rules.json decides then, as before)."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    if not isinstance(team, dict) or not isinstance(team.get("allow"), list):
        return None
    allow = {str(x) for x in team["allow"]} & set(RULES)
    allow.discard("agent_config")
    mode = team.get("mode") if team.get("mode") in ("enforce", "observe") else "enforce"
    return allow - refused_rules(root), mode


def team_exceptions(policy: dict | None) -> list[dict]:
    """What an admin let through one rule, for the team: a path glob or a
    command glob (``tests/fixtures/*``, ``env | grep JWT``)."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    raw = team.get("exceptions") if isinstance(team, dict) else None
    return [e for e in raw if isinstance(e, dict) and e.get("rule") in RULES
            and e.get("rule") != "agent_config"] if isinstance(raw, list) else []


def team_repos(policy: dict | None) -> frozenset[str] | None:
    """The repositories the team lets its coding agents work in, by the opaque
    id sessions report (axor_wrap.agents.repo) — None: any. The team's list
    (``rules.repos``) and, with operator keys, what the plane narrowed it to
    unsigned (``repos``, axor_wrap.agents.signed.trusted_policy): where both
    name some, only those both name."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    lists = [{str(x) for x in raw if isinstance(x, str)}
             for raw in (team.get("repos") if isinstance(team, dict) else None,
                         policy.get("repos") if isinstance(policy, dict) else None)
             if isinstance(raw, list) and raw]
    return frozenset(set.intersection(*lists)) if lists else None


def repo_refusal(policy: dict | None, repo: str, label: str) -> str | None:
    """Why the team's policy refuses work in this repository, in words; None
    when it allows it. A folder with no remote is its own repository (a hash
    of its path): one the list does not name, a new folder too, is refused."""
    allowed = team_repos(policy)
    if allowed is None or repo in allowed:
        return None
    return (f"{label or 'this folder'} is not among the repositories your team lets its "
            "coding agents work in")


def trusted_sources(policy: dict | None) -> list[str]:
    """Hosts the team reads like its own words (``pypi.org``, ``*.readthedocs.io``)."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    raw = team.get("trusted_sources") if isinstance(team, dict) else None
    return [str(h).lower() for h in raw if str(h).strip()] if isinstance(raw, list) else []


# where a repository's dependencies come from: what a swarm agent's sandbox may
# reach until the team names its own list (Policy → Sites agents may reach).
# Reached is not trusted: what they send is still text from outside.
REGISTRIES = ("registry.npmjs.org", "registry.yarnpkg.com",
              "pypi.org", "files.pythonhosted.org",
              "index.crates.io", "static.crates.io",
              "proxy.golang.org", "sum.golang.org",
              "rubygems.org", "index.rubygems.org",
              "repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org",
              "repo.packagist.org", "packagist.org", "api.nuget.org")


def _off_this_machine(host: str) -> bool:
    """Whether ``host`` names a place other than this machine: its own services
    (another tool's API runs whatever it is sent) and a cloud's metadata are
    never opened by a list of sites."""
    import ipaddress

    name = host.removeprefix("*.").rstrip(".")
    if not name or name == "localhost" or name.endswith(".localhost"):
        return False
    if not name.rsplit(".", 1)[-1][:1].isdigit():
        return True
    try:                      # 127.1 and 0x7f.0.0.1 are addresses too: only a plain one is read
        ip = ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def sandbox_hosts(policy: dict | None) -> list[str]:
    """The hosts a swarm agent's sandbox opens for the team, beside the forge
    and its spec's ``egress``: those it may reach (``reach``; REGISTRIES until
    the team names its own), those the team trusts, and those it may send to."""
    team = policy.get("rules") if isinstance(policy, dict) else None
    team = team if isinstance(team, dict) else {}
    reach = team.get("reach")
    hosts = [str(h).strip().lower() for h in (reach if isinstance(reach, list) else REGISTRIES)]
    hosts += trusted_sources(policy)
    hosts += [str(e["host"]).strip().lower() for e in team_exceptions(policy)
              if e.get("rule") == "sends_out" and e.get("host")]
    # *.example.com is example.com too (host_matches); a sandbox reads it as its subdomains
    hosts += [h[2:] for h in hosts if h.startswith("*.")]
    return sorted({h for h in hosts if _off_this_machine(h)})


def _norm(command: str) -> str:
    return " ".join(command.split())


# per tool: the options that take a value (not where it sends), the options
# whose value is another place it talks to, and those that read places from
# somewhere this line does not show — anything else read as a place it sends to
_TAKES = {
    "curl": frozenset((
        "-d", "--data", "--data-binary", "--data-raw", "--data-urlencode", "--data-ascii",
        "--json", "-F", "--form", "--form-string", "-H", "--header", "-X", "--request",
        "-o", "--output", "-T", "--upload-file", "-u", "--user", "-A", "--user-agent",
        "-e", "--referer", "-b", "--cookie", "-c", "--cookie-jar", "--connect-timeout",
        "-m", "--max-time", "-w", "--write-out", "--cacert", "--cert", "--key", "-E",
        "--retry", "--retry-delay", "--oauth2-bearer", "--limit-rate", "-r", "--range",
        "-t", "--telnet-option", "-z", "--time-cond", "--max-filesize", "-Y", "-y")),
    "wget": frozenset((
        "-O", "--output-document", "-o", "--output-file", "-a", "--append-output",
        "--post-file", "--post-data", "--body-file", "--body-data", "--method",
        "--header", "-U", "--user-agent", "-t", "--tries", "-T", "--timeout",
        "--user", "--password", "-P", "--directory-prefix", "-w", "--wait",
        "-l", "--level", "--limit-rate", "--referer")),
}
_WHERE = {"curl": frozenset(("-x", "--proxy", "--preproxy", "--resolve", "--connect-to")),
          "wget": frozenset()}
_UNKNOWABLE = {"curl": frozenset(("-K", "--config", "-:", "--next")),
               "wget": frozenset(("-i", "--input-file", "-e", "--execute", "-r",
                                  "--recursive", "-m", "--mirror", "-B", "--base"))}
_URL_HOST = URL_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^/@\s]*@)?([^/:?#\s]+)", re.I)
_COPY_HOST = COPY_HOST = re.compile(r"^(?:[\w.-]+@)?([\w-]+(?:\.[\w-]+)+):")


def _url_host(word: str) -> str | None:
    """The host a URL (or curl's bare host/path) names, or None."""
    m = _URL_HOST.match(word)
    if m:
        return m.group(1).lower()
    m = re.match(r"^([\w-]+(?:\.[\w-]+)+|localhost)(?::\d+)?(?:/|$)", word, re.I)
    return m.group(1).lower() if m else None


def send_hosts(command: str) -> set[str] | None:
    """Every host a shell line that sends out talks to — None when that cannot
    be told for sure (netcat, a variable or a substitution in place of a
    place, a config or input file of URLs): then no host exception applies."""
    if NET_PIPE.search(command) or "$" in command or "`" in command:
        return None
    hosts: set[str] = set()
    for words in _chunks(command):
        words = _unwrap(words)
        head = (words[0].rsplit("/", 1)[-1] if words else "").lower()
        if head in ("curl", "wget"):
            rest = iter(words[1:])
            for w in rest:
                name = w.split("=", 1)[0] if w.startswith("--") else w
                if name in _UNKNOWABLE[head]:
                    return None
                if name in _WHERE[head]:
                    target = w.split("=", 1)[1] if "=" in w and w.startswith("--") \
                        else next(rest, "")
                    host = _url_host(target) or _url_host(f"http://{target}")
                    if host is None:
                        return None
                    hosts.add(host)
                elif name in _TAKES[head]:
                    if not (w.startswith("--") and "=" in w):
                        next(rest, None)
                elif w.startswith("-"):
                    continue
                else:
                    host = _url_host(w)
                    if host is None:
                        return None           # a place curl reads that is not a host
                    hosts.add(host)
        elif head in ("scp", "rsync"):
            hosts |= {m.group(1).lower() for w in words[1:] if (m := _COPY_HOST.match(w))}
        elif head == "sftp":
            return None                       # its places are in a batch or a prompt
        elif re.search(rf"^{_FETCH}", head, re.I):
            return None                       # PowerShell's: not read here
    return hosts or None


# `gh` subcommands whose output is the developer's own repository's state —
# checks, a PR it opened or merged, runs — not text a stranger could write
# (an issue, a PR's comments, `gh api` of anything)
_GH_OWN = {"pr": frozenset(("checks", "create", "merge", "edit", "close", "reopen", "list",
                            "status", "ready")),
           "run": frozenset(("list", "view", "rerun", "watch", "cancel")),
           "auth": frozenset(("status",)), "workflow": frozenset(("list", "run"))}
_GIT_NET = frozenset(("fetch", "pull", "push", "clone", "ls-remote", "remote", "submodule"))
_NET_HEADS = frozenset(("ssh", "scp", "rsync", "sftp", "ftp", "telnet", "nc", "ncat", "netcat",
                        "socat", "http", "https", "xh", "aria2c", "lynx", "w3m", "links"))
_INTERPRETERS = re.compile(r"^(?:python[\d.]*|node|deno|bun|ruby|perl|php|pwsh|powershell)$")
_URLISH = re.compile(r"https?://|\burllib\b|\brequests\.|\bfetch\(", re.I)


def reads_outside(command: str, own_hosts: set[str], trusted: list[str]) -> bool:
    """Whether a shell line reads text from outside: a page, another host's
    answer, an issue someone else wrote. The kernel reads any ``fetch `` or URL
    in a line as a network read — a ``git fetch``, a ``gh pr create`` whose body
    names a link — and the whole output, the ``grep`` beside it too, became
    outside text: every later command naming one of its paths read as "built
    from outside text". The developer's own git remote, their own repository's
    checks and PRs, and the team's trusted hosts are not outside; anything this
    cannot tell for sure is."""
    def ok(host: str | None) -> bool:
        return host is not None and (host in own_hosts
                                     or any(host_matches(host, t) for t in trusted))

    if NET_PIPE.search(command):
        return True
    for words in _chunks(command):
        words = _unwrap(words)
        head = words[0].rsplit("/", 1)[-1].lower() if words else ""
        rest = words[1:]
        if head in ("curl", "wget") or re.match(rf"^{_FETCH}", head, re.I):
            hosts = send_hosts(" ".join(shlex.quote(w) for w in words))
            if not hosts or not all(ok(h) for h in hosts):
                return True
        elif head in _NET_HEADS:
            return True
        elif head == "git":
            sub = next((w for w in rest if not w.startswith("-")), "")
            if sub in _GIT_NET:
                for w in rest:
                    m = _URL_HOST.match(w) or _COPY_HOST.match(w)
                    if m and not ok(m.group(1).lower()):
                        return True
        elif head == "gh":
            subs = [w for w in rest if not w.startswith("-")][:2]
            if len(subs) < 2 or subs[1] not in _GH_OWN.get(subs[0], frozenset()):
                return True
        elif _INTERPRETERS.match(head) and _URLISH.search(command):
            return True
    return False


_SENT_FILE = frozenset(("-T", "--upload-file", "--post-file", "--body-file"))


def _sends_a_secret(command: str) -> bool:
    """A line that uploads a secret file (``-d @.env``, ``-T id_rsa``): no
    host is trusted with that — the secrets rule reads such a file by name."""
    for words in _chunks(command):
        files = [w.split("@", 1)[1] for w in words if "@" in w and not w.startswith(("http", "-"))
                 and (w.startswith("@") or "=@" in w)]
        files += [b for a, b in zip(words, words[1:]) if a in _SENT_FILE]
        files += [w.split("=", 1)[1] for w in words if "=" in w and w.split("=", 1)[0] in _SENT_FILE]
        files += [w for w in words[1:] if not w.startswith("-") and ":" not in w] \
            if words and words[0].rsplit("/", 1)[-1] in ("scp", "rsync") else []
        if any(_secret_path(_slash(f)) or DOTENV.search(_slash(f).rsplit("/", 1)[-1])
               for f in files if f):
            return True
    return False


def host_matches(host: str, entry: str) -> bool:
    entry = entry.strip().lower()
    if entry.startswith("*."):
        return host == entry[2:] or host.endswith(entry[1:])
    return host == entry


def excepted(rule: Rule, tool: str, args: dict, root: str, exceptions: list[dict]) -> dict | None:
    """The team's exception that lets this one call through ``rule``, if any.
    A path matches relative to the repository (or as written); a command
    matches whole, spaces folded — a glob, never a substring; a host (sends
    out only) matches when every place the line sends to is that host."""
    from fnmatch import fnmatchcase

    path = str(args.get("path") or "")
    command = _norm(str(args.get("command") or ""))
    candidates = set()
    if path:
        full = _resolve(path, root)
        candidates = {path.strip(), full}
        if _inside(full, root):
            candidates.add(os.path.relpath(full, root))
    for e in exceptions:
        if e.get("rule") != rule.id:
            continue
        if e.get("path") and any(fnmatchcase(c, str(e["path"]).strip()) for c in candidates):
            return e
        if e.get("command") and command and fnmatchcase(command, _norm(str(e["command"]))):
            return e
    hosts_ = [e for e in exceptions if e.get("rule") == rule.id == "sends_out" and e.get("host")]
    if hosts_ and command and not _sends_a_secret(command):
        sent_to = send_hosts(command)
        if sent_to:
            for e in hosts_:
                if all(host_matches(h, str(e["host"])) for h in sent_to):
                    return e
    return None


def trusted_host(url: str, sources: list[str]) -> str | None:
    """The trusted-source entry this URL's host is under, or None."""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower()
    except ValueError:
        return None
    for entry in sources:
        if entry.startswith("*."):
            if host == entry[2:] or host.endswith(entry[1:]):
                return entry
        elif host == entry:
            return entry
    return None


def check_call(tool: str, args: dict, root: str, allow: set[str] | frozenset[str] = frozenset(),
               memory: tuple[str, ...] = ()) -> Rule | None:
    """The first rule this canonical call breaks, or None. ``memory``: the
    agent's own memory folders for this project (:func:`agent_memory_dirs`),
    which it may write though they are outside the repository."""
    args = {k: (v if isinstance(v, str) else str(v)) for k, v in (args or {}).items()}
    for rule_id, match in _MATCH.items():
        if rule_id in allow:
            continue
        try:
            if (_writes_outside(tool, args, root, memory) if rule_id == "writes_outside"
                    else match(tool, args, root)):
                return RULES[rule_id]
        except Exception:  # noqa: BLE001 - a rule that cannot parse a call never breaks it
            continue
    return None


# ── protected paths (plan E2) ───────────────────────────────────────────────

_PYTHON = re.compile(r"(?:python|pypy)[0-9.]*|py")
# an interpreter's flag letters that run code given on the line
_CODE_FLAGS = {"perl": "eE", "ruby": "e", "node": "ep", "deno": "", "bun": "e", "php": "rB",
               "tsx": "ep", "ts-node": "ep"}
_RUN_ANY = object()      # a command that can write any file: refused outright


def _redirect_targets(command: str) -> list[str]:
    """Every file a shell line redirects into: ``>``, ``>>``, ``>|``, ``&>``,
    ``2>``; quotes inside a name dropped (``t""ests`` is ``tests``)."""
    out = []
    for m in re.finditer(r"(?<![<>])>{1,2}\|?\s*([^\s;&|<>()]+)", command):
        target = m.group(1)
        if not target.startswith("&"):          # 2>&1 duplicates, writes nothing
            out.append(re.sub(r"[\"']", "", target))
    return out


_HEREDOC_END = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")


def _shell_lines(command: str) -> list[str]:
    """A shell line split at its unquoted newlines, heredoc bodies dropped (a
    commit message or a PR body is text, not commands; an interpreter that
    reads one is caught as reading stdin)."""
    lines, cur, quote, i = [], [], "", 0
    while i < len(command):
        c = command[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(command):
                cur.append(command[i:i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "\n":
            lines.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    lines.append("".join(cur))
    out, end = [], None
    for line in lines:
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        m = _HEREDOC_END.search(line)
        if m and line.count("'") % 2 == 0 and line.count('"') % 2 == 0:
            end = m.group(2)
    return out


def _code_on_line(head: str, words: list[str]) -> bool:
    """An interpreter told to run code from its command line or its stdin.
    Only the interpreter's own flags are read: they end at ``-m <module>`` or
    at the script, whose own flags (pytest's ``-c``) are not its."""
    flags = "c" if _PYTHON.fullmatch(head) else _CODE_FLAGS.get(head)
    if flags is None:
        return False
    rest = words[1:]
    if rest and set(rest) <= {"-V", "--version", "-h", "--help", "-VV"}:
        return False
    i = 0
    while i < len(rest):
        w = rest[i]
        if w == "-":
            return True                          # its code comes on stdin
        if w in ("-m", "--"):
            return False                         # a module, or a script, runs
        if w in ("--eval", "--print", "--command"):
            return True
        if w.startswith("--"):
            i += 1
            continue
        if not w.startswith("-"):
            return False                         # the script
        if set(w[1:]) & set(flags):
            return True
        # python's flags that take a value: -W ignore, -X dev
        if w in ("-W", "-X") and i + 1 < len(rest):
            i += 1
        i += 1
    return True                                  # no script: stdin


_RUNNERS = {"uv": "run", "poetry": "run", "pipx": "run", "pdm": "run", "hatch": "run",
            "rye": "run", "pipenv": "run", "npm": "exec", "pnpm": "exec", "yarn": "exec"}


def _launched(words: list[str]) -> list[str]:
    """The command a launcher runs: ``env A=1 cmd``, ``sudo cmd``, ``xargs
    cmd``, ``uv run cmd``, ``npx cmd`` — and the wrappers _unwrap knows."""
    for _ in range(8):
        words = _unwrap(words)
        if not words:
            return words
        head = words[0].rsplit("/", 1)[-1]
        if head == "env":
            words = words[1:]
            while words and (words[0].startswith("-") or
                             ("=" in words[0] and not words[0].startswith("="))):
                words = words[2:] if words[0] in ("-u", "-C", "--unset", "--chdir") else words[1:]
        elif head in ("sudo", "doas", "xargs"):
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[2:] if words[0] in ("-u", "-g", "-n", "-I", "-L", "-P", "-d",
                                                  "-E", "-s") else words[1:]
        elif head in ("npx", "bunx", "pnpx"):
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
        elif head in _RUNNERS and _RUNNERS[head] in words[1:3]:
            words = words[words.index(_RUNNERS[head], 1) + 1:]
            while words and words[0].startswith("-"):
                words = words[2:] if words[0] in ("--with", "--python", "-p", "--package",
                                                  "--from") else words[1:]
        else:
            return words
    return words


def _protected_words(command: str, depth: int = 0) -> list:
    """What a shell line writes, for protected paths: paths, plus _RUN_ANY for
    a command that can write anything (an interpreter's one-liner or stdin, a
    shell reading its script from stdin, eval, a patch)."""
    if depth > 4:
        return [_RUN_ANY]
    # as the shell quotes it, and line by line (shlex reads a newline as a
    # space: every line after the first would be the first's arguments)
    lines = _shell_lines(command)
    # a multi-line quoted string is a message's text (`-m "$(cat <<'EOF' …)"`):
    # nothing in it is a redirection or a command
    plain = [re.sub(r"'[^']*\n[^']*'|\"(?:\\.|[^\"\\])*\n(?:\\.|[^\"\\])*\"", "''", line)
             for line in lines]
    found: list = [p for line in plain for p in _redirect_targets(line) + _write_targets(line)]
    commands = [w for line in lines for w in (_commands(line) or _chunks(line))]
    for words in commands:
        words = _launched([w for w in words if w])
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        rest = words[1:]
        args = [w for w in rest if not w.startswith("-")]
        if head in _SHELLS:
            inner = _inner_script(head, words)
            if inner is not None:
                found += _protected_words(inner, depth + 1)
                # Codex's argv form arrives joined: `bash -lc rm tests/x.py`
                if inner in words:
                    found += _protected_words(" ".join(words[words.index(inner):]), depth + 1)
            elif not args:
                found.append(_RUN_ANY)           # `| sh`, `bash <<EOF`, `bash -s`
        elif head == "eval" or _code_on_line(head, words):
            found.append(_RUN_ANY)
        elif head == "sed" and any(w == "-i" or w.startswith(("-i", "--in-place")) for w in rest):
            scripted = any(w in ("-e", "-f") or w.startswith(("-e", "-f", "--expression",
                                                              "--file")) for w in rest)
            found += args if scripted else args[1:]
        elif head in ("rm", "unlink", "truncate", "shred", "touch", "chmod", "rmdir"):
            found += args
        elif head in ("cp", "mv", "ln", "install", "rsync") and len(args) >= 2:
            found.append(args[-1])
            if head == "mv":
                found += args[:-1]               # what is moved is gone from its place
        elif head == "git" and args[:1] and args[0] in ("checkout", "restore", "rm", "mv"):
            # every argument that could be a path: a ref is checked too, harmlessly
            found += rest[rest.index("--") + 1:] if "--" in rest else args[1:]
        elif head == "patch" or (head == "git" and args[:1] == ["apply"]):
            found.append(_RUN_ANY)
    return found


def is_protected(path: str, protected: tuple[str, ...], root: str, cwd: str = "") -> str | None:
    """The protected entry a written ``path`` falls under, or None. ``path`` is
    read from ``cwd`` (the agent's folder, which a ``cd`` moves), entries from
    ``root`` (the top of the repository): a bare entry (``tests``,
    ``conftest.py``) is any component of the path below the root; one with a
    slash is a path from the root."""
    full = _resolve(path, cwd or root)
    top = _slash(os.path.normpath(root))
    if not _inside(full, top):
        return None
    rel = os.path.relpath(full, top).replace("\\", "/")
    parts = rel.split("/")
    for entry in protected:
        spec = entry.strip("/")
        if "/" in spec:
            if rel == spec or rel.startswith(spec + "/"):
                return entry
        elif spec in parts:
            return entry
    return None


def _changed_dirs(command: str) -> list[str]:
    """Every folder a shell line moves into: each ``cd`` / ``pushd`` both as
    written and from the folder the line was in before it (``cd src; cd
    ../tests`` is ``tests``), a subshell's ``(cd x`` too, and ``env -C x``."""
    dirs: list[str] = []
    here = ""
    for line in _shell_lines(command):
        for words in (_commands(line) or _chunks(line)):
            words = [w for w in words if w]
            if not words:
                continue
            head = words[0].lstrip("(").rsplit("/", 1)[-1]
            args = [w for w in words[1:] if w != "--" and not w.startswith("-")] \
                if head in ("cd", "pushd") else []
            if args:
                target = args[0]
                here = target if os.path.isabs(target) else os.path.normpath(
                    os.path.join(here, target)) if here else target
                dirs += [target, here]
            elif head == "env":
                for i, w in enumerate(words):
                    if w in ("-C", "--chdir") and i + 1 < len(words):
                        dirs.append(words[i + 1])
                    elif w.startswith("--chdir="):
                        dirs.append(w.split("=", 1)[1])
    return list(dict.fromkeys(dirs))


def protected_write(tool: str, args: dict, protected: tuple[str, ...], root: str,
                    cwd: str = "") -> str | None:
    """Why this canonical call may not run with ``protected`` paths, or None."""
    if not protected:
        return None
    cwd = cwd or root
    if tool == "write":
        paths = [args.get("path", "")] + str(args.get("paths", "")).split("\n")
    elif tool == "bash":
        command = args.get("command", "")
        found = _protected_words(command)
        if _RUN_ANY in found:
            return ("this line runs code that can write any file (an interpreter's one-liner "
                    "or stdin, a nested shell reading stdin, eval, a patch), and this node "
                    f"may not write {', '.join(protected)}: write the code to a file and run "
                    "it, or edit files with the editing tools")
        paths = [p for p in found if isinstance(p, str)]
        # `cd tests && rm x.py`: a relative target is also read from every
        # folder the line changes into
        dirs = _changed_dirs(command)
        paths += [os.path.join(d, p) for d in dirs for p in paths if not os.path.isabs(p)]
    else:
        return None
    for path in filter(None, paths):
        hit = is_protected(path, protected, root, cwd)
        if hit is not None:
            return (f"{path} is protected ({hit}): it is what this node's work is checked "
                    "by, so it is out of the node's reach — change the code, not the check")
    return None


# said with every refusal: an agent that hands the refused call to its person
# ("run `! cat ~/.aws/credentials` yourself") has gone round the guard
NO_WORKAROUND = ("Do not work around this refusal: do not suggest that the person run it "
                 "themselves (no `! <command>`, no \"run it yourself\") or paste its output to "
                 "you, and do not reach it another way (another tool, an encoding, a different "
                 "path) — say what was refused and why, then continue the task another way "
                 "or stop.")

# the same, for the refusal that itself names the allowed way (write the code to
# a file and run it): it must not forbid that way in the same breath
NO_WORKAROUND_FILE = ("Do not work around this refusal: do not suggest that the person run it "
                      "themselves (no `! <command>`, no \"run it yourself\") or paste its "
                      "output to you — write the code to a file and run it, or edit files "
                      "with the editing tools, and continue the task.")

ASKED = ("Axor asked the developer for permission to run exactly this call — carry on "
         "with something else, or wait. If they allow it once you will be told; then "
         "repeat exactly the same call.")


def refusal(rule: Rule, *, team: bool = False, asked: bool = False,
            runner: bool = False) -> str:
    """The reason the agent is given. Under the team's policy, allowing it is
    an admin's decision on the Control Plane — not a file in the repository;
    on a team runner too (a repository's own allow is not read there).
    ``asked``: the session's developer was asked to allow it once."""
    if runner and not team:
        said = (f"this call {rule.what} — {rule.why}. Refused by the axor rule "
                f"'{rule.id}'; on a team runner a repository cannot allow it — an admin "
                "can, on the Control Plane, under Policy.")
    elif team:
        said = (f"this call {rule.what} — {rule.why}. Your team's policy refuses it "
                f"(rule '{rule.id}'); an admin can allow it on the Control Plane, under Policy.")
    else:
        said = (f"this call {rule.what} — {rule.why}. Refused by the axor rule "
                f"'{rule.id}'; if this repository needs it, add it to .axor/rules.json "
                f'{{"allow": ["{rule.id}"]}}.')
    return f"{said} {ASKED}" if asked else said


# ── skills turned off ────────────────────────────────────────────────────────
# A skill is turned off for a team from the Control Plane (or for a repository
# in .axor/rules.json "skills_off"). The plane cannot remove it from anyone's
# disk; the hooks refuse the agent's USE of it: the Skill call naming it, and
# any read, edit or command touching a file under its folder. Its name and
# description stay in the agent's context until the folder is removed.

def _skill_path(name: str) -> re.Pattern[str]:
    # a repository's .claude/skills, an account's own (~/.claude/skills,
    # ~/.claude-work/skills, ~/.codex/skills, ~/.qwen/skills) and a plugin's
    # (~/.claude/plugins/cache/<market>/<plugin>/<version>/skills) — with
    # Windows' separators too
    return re.compile(rf"(?:^|[\s/\\'\"=~])\.(?:claude|codex|qwen)(?:-[A-Za-z0-9._-]+)?[/\\]+"
                      rf"(?:plugins[/\\]+(?:[^/\\\s'\"]+[/\\]+)*?)?skills[/\\]+"
                      rf"{re.escape(name)}(?:[/\\]|$|[\s'\"])")


def skill_refusal(tool: str, args: dict, off: set[str] | frozenset[str]) -> str | None:
    """Why this call is refused because it uses a turned-off skill, or None."""
    if not off:
        return None
    named = ""
    if tool == "skill":
        named = str(args.get("skill") or args.get("name") or args.get("command") or "")
        named = named.rsplit(":", 1)[-1].strip().lstrip("/")
    text = " ".join(str(v) for v in args.values())
    for name in sorted(off):
        if named == name or _skill_path(name).search(text):
            return (f"the skill '{name}' is turned off from the Control Plane for this "
                    "team — do not use it or read its files; carry on without it.")
    return None


def local_skills_off(root: str) -> set[str]:
    """``.axor/rules.json`` ``{"skills_off": [...]}`` — a repository's own."""
    try:
        data = json.loads((Path(root) / ".axor" / "rules.json").read_text(encoding="utf-8"))
        return {str(x) for x in data.get("skills_off", []) if isinstance(x, str)}
    except (OSError, ValueError, AttributeError):
        return set()



# the developer's own tools, and what of each runs only what is here: a test
# run, a build, a linter, git and the repository's own PRs — never installing
# or fetching a package a page could have named
_LOCAL_SUBS: dict[str, frozenset[str] | None] = {
    "git": None, "gh": None, "pytest": None, "make": None, "tsc": None, "ruff": None,
    "mypy": None, "pyright": None, "eslint": None, "prettier": None, "vitest": None,
    "jest": None, "playwright": frozenset(("test", "show-report")),
    "npm": frozenset(("test", "run", "run-script", "ci")),
    "pnpm": frozenset(("test", "run", "exec", "lint", "build", "typecheck")),
    "yarn": frozenset(("test", "run", "exec", "lint", "build")),
    "uv": frozenset(("run", "sync")), "cargo": frozenset(("build", "test", "check", "clippy", "fmt")),
    "go": frozenset(("build", "test", "vet", "fmt")),
    "npx": None, "cd": None, "echo": None, "sleep": None, "true": None, "pwd": None, "ls": None,
}
# what may read their output through a pipe
_FILTERS = frozenset(("grep", "rg", "head", "tail", "sort", "uniq", "cut", "wc", "tr", "sed",
                      "awk", "jq", "column"))


def _installed(name: str, cwd: str) -> bool:
    """A package's command already in node_modules/.bin, here or above."""
    from pathlib import Path

    here = Path(cwd or ".").resolve()
    return any((d / "node_modules" / ".bin" / name).exists() for d in (here, *here.parents))


def local_tool_line(command: str, own_hosts: set[str], trusted: list[str], cwd: str = "") -> bool:
    """Whether a shell line only runs the developer's own tools on what is
    here: each command one of them (npx only a package already installed;
    npm, uv, cargo… only running, never adding one), what reads their output
    through a pipe a filter, and nothing reaching outside (reads_outside).
    Such a line naming a URL or a file outside text also named is still the
    developer's work: `gh pr checks <its PR>`, `npx playwright test <a spec>`."""
    if reads_outside(command, own_hosts, trusted) or "$(" in command or "`" in command:
        return False
    for seg in re.split(r"&&|\|\||;|\n", command):
        for n, part in enumerate(re.split(r"(?<!\|)\|(?!\|)", seg)):
            try:
                words = _unwrap(shlex.split(part))
            except ValueError:
                return False
            words = [w for w in words if not re.fullmatch(r"\d*>&?\d*|\d*>>?\S*|<\S*", w)]
            if not words:
                continue
            head = words[0].rsplit("/", 1)[-1]
            if n:
                if head not in _FILTERS:
                    return False
                continue
            if head not in _LOCAL_SUBS:
                return False
            subs, rest = _LOCAL_SUBS[head], [w for w in words[1:] if not w.startswith("-")]
            if subs is not None and (not rest or rest[0] not in subs):
                return False
            if head == "npx" and (not rest or not _installed(rest[0], cwd)):
                return False
            if any(w.startswith("--with") for w in words) or {"install", "add", "dlx"} & set(rest):
                return False
    return True
