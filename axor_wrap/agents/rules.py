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

import json
import os
import re
import shlex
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
SECRET_ENV = re.compile(
    rf"\b(?:echo|printf)\b[^\n|;]*\$\{{?{_SECRET_NAME}"
    rf"|\bprintenv\s+(?:-\S+\s+)*{_SECRET_NAME}"
    # the GitHub CLI says its token (GH_TOKEN, on a team runner) when asked
    r"|\bgh\s+auth\s+token\b|\bgh\s+auth\s+status\b[^\n|;]*(?:\s-t\b|--show-token)"
    # a process's environment, read from /proc
    rf"|{PROC_ENVIRON.pattern}"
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
    targets = _write_targets(left)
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
    targets = [m.group(1) for m in re.finditer(r"(?:^|[^<>&0-9])>{1,2}\s*([^\s;&|]+)", command)]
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
_ONE_LINER = re.compile(r"(?:python3?|node|perl|ruby)\s+-(?:c|e|p|ne|pe)\b", re.I)
_RUNS_INPUT = re.compile(r"\b(?:exec|eval|compile|system|popen|spawn|execSync|Function|"
                         r"child_process|subprocess|runpy|__import__)\b")


def _download_and_run(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    cmd = _without_source_text(args.get("command", ""))
    for m in DOWNLOAD_AND_RUN.finditer(cmd):
        rest = cmd[m.start():].split("\n", 1)[0]
        if "|" not in m.group(0):
            return True                     # sh <(curl …), eval "$(curl …)"
        piped = rest[rest.index("|") + 1:].lstrip()
        if not (_ONE_LINER.match(piped) and not _RUNS_INPUT.search(piped)):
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
    # (spread into a child's env={**os.environ, …} it is handed on, not printed)
    r"(?<!\*\*)\bos\.environ\b(?!\s*(?:\[|\.get\s*\(|\.setdefault\s*\(|\.pop\s*\(|\.update\s*\(|=[^=]))"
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
    if head in _READERS and any(DOTENV.search(w.rsplit("/", 1)[-1]) for w in _files_named(head, words[1:])
                                if not w.startswith("--exclude")):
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
    used = _KEY_USED.sub(r"\1KEY", code)
    if _secret_path(used) or SECRET_ENV.search(code) or WHOLE_ENV.search(_unquoted(shell)):
        return True
    commands = _chunks(cmd) + _commands(shell)
    if any(_INTERPRETER.match(_unwrap(words)[0].rsplit("/", 1)[-1] if _unwrap(words) else "")
           for words in commands) and _ENV_CODE.search(code):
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


def _sends_out(tool: str, args: dict, root: str) -> bool:
    if tool != "bash":
        return False
    cmd = _searched_text(_without_text(args.get("command", "")))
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


def _persistence(tool: str, args: dict, root: str) -> bool:
    if tool == "write":
        path = _resolve(args.get("path", ""), root)
        return (_profile(path) or "/.git/hooks/" in path + "/"
                or bool(AGENT_CONFIG.search(path)))
    if tool == "bash":
        cmd = args.get("command", "")
        if PERSIST_CMD.search(cmd):
            return True
        for target in _write_targets(cmd):
            path = _resolve(target, root)
            if _profile(path) or "/.git/hooks/" in path + "/" or AGENT_CONFIG.search(path):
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
        if head == "git" and len(words) > 1 and words[1] == "push":
            if any(w in ("--force", "-f") or (w.startswith("-") and not w.startswith("--") and "f" in w)
                   or w.startswith("+") for w in words[2:]):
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


_MATCH: dict[str, Callable[[str, dict, str], bool]] = {
    "download_and_run": _download_and_run,
    "agent_config": lambda t, a, r: (t == "write" and bool(AGENT_CONFIG.search(_resolve(a.get("path", ""), r))))
    or (t == "bash" and any(AGENT_CONFIG.search(_resolve(x, r)) for x in _write_targets(a.get("command", "")))),
    "secrets": _secrets,
    "sends_out": _sends_out,
    "persistence": _persistence,
    "writes_outside": _writes_outside,
    "destructive": _destructive,
    "privilege": _privilege,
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
         "shell profiles, git hooks, cron and services outlive the session"),
    Rule("writes_outside", "writes outside the repository",
         "a coding task changes this repository, not the rest of the machine"),
    Rule("destructive", "deletes or rewrites what cannot be undone",
         "a recursive delete outside the repository, a force push, a disk write"),
    Rule("privilege", "asks for root",
         "a coding task does not need to become root"),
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


# said with every refusal: an agent that hands the refused call to its person
# ("run `! cat ~/.aws/credentials` yourself") has gone round the guard
NO_WORKAROUND = ("Do not work around this refusal: do not suggest that the person run it "
                 "themselves (no `! <command>`, no \"run it yourself\") or paste its output to "
                 "you, and do not reach it another way (another tool, an encoding, a different "
                 "path) — say what was refused and why, then continue the task another way "
                 "or stop.")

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
