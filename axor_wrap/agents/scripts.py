"""What a shell line runs from a file: the shell scripts it starts, and the
commands of the Makefile or package.json targets it asks for.

The sidecar judges such a line by those commands as well, so a command an
outside page gave is refused when it went through a script or a target and not
only when it was typed. Nothing here raises: a line it cannot read gives what
it had found so far."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash"}
_NOT_SHELL_EXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".lua",
                  ".r", ".go", ".java", ".pyc"}
_KEYWORDS = {"!", "if", "then", "else", "elif", "do", "while", "until", "{", "}",
             "time", "exec", "command", "builtin", "nohup", "setsid"}
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_TOKEN = re.compile(
    r"""(?P<comment>\#[^\n]*)
      | (?P<fd>\d*[<>]&[\d-]*)
      | (?P<redir>&>>?|\d*(?:>>|>\||<<<|<<-?|<>|>|<))
      | (?P<sep>&&|\|\||;;|[;&|\n()])
      | (?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s;&|<>()'"\\])+)""",
    re.X | re.S)
_QUOTED = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)""", re.S)
_DQ_ESC = re.compile(r'\\(["\\$`])')
_DEPTH = 4
_ARG_OPTS = {  # options of a wrapper that take the next word
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
}


_INTEREST = (_SHELLS | _KEYWORDS | set(_ARG_OPTS)
             | {"cd", "cat", "source", ".", "make", "gmake", "npm", "pnpm", "yarn"})


def _worth(first: str) -> bool:
    """False for a command no part of this module looks at (saves the work on huge lines)."""
    return first in _INTEREST or "/" in first or "=" in first


def _unq(w: str) -> str:
    if "'" not in w and '"' not in w and "\\" not in w:
        return w
    return _QUOTED.sub(lambda m: m.group(1) if m.group(1) is not None
                       else _DQ_ESC.sub(r"\1", m.group(2)) if m.group(2) is not None
                       else m.group(3), w)


def _strip(argv: list[str]) -> list[str]:
    """The command itself, without assignments and wrappers like sudo or timeout."""
    i = 0
    n = len(argv)
    while i < n:
        w = argv[i]
        b = os.path.basename(w)
        if _ASSIGN.match(w) or w in _KEYWORDS:
            i += 1
        elif b in _ARG_OPTS:
            takes = _ARG_OPTS[b]
            i += 1
            while i < n and argv[i].startswith("-") and argv[i] != "--":
                i += 2 if argv[i] in takes else 1
            if i < n and argv[i] == "--":
                i += 1
            if b == "env":
                while i < n and _ASSIGN.match(argv[i]):
                    i += 1
            elif b == "timeout":
                i += 1                                   # the duration
        else:
            break
    return argv[i:]


def _abs(cwd: str, p: str) -> str:
    return os.path.abspath(os.path.join(cwd, os.path.expanduser(p))) if p else cwd


_HEREDOC = re.compile(r"""(?<!<)(<<-?[ \t]*\\?(['"]?)([\w.-]+)\2[^\n]*\n)(.*?)(?=\n[ \t]*\3[ \t]*(?:\n|$)|\Z)""", re.S)


def _parsed(command: str) -> str:
    """The lines the shell runs: none from the line where a quote is left open
    (the shell refuses that line; the lines before it ran). A here-document's
    text opens no quote (``it's``): its quotes are taken out."""
    if "'" not in command and '"' not in command:
        return command
    if "<<" in command:
        command = _HEREDOC.sub(lambda m: m[1] + m[4].replace("'", " ").replace('"', " "), command)
    at = 0
    for m in _TOKEN.finditer(command):
        if any(q in command[at:m.start()] for q in "'\""):
            break
        at = m.end()
    else:
        if not any(q in command[at:] for q in "'\""):
            return command
    return command[:command.rfind("\n", 0, at) + 1]


def _walk(command: str, cwd: str, depth: int = 0) -> Iterator[tuple[list[str], str, list[str]]]:
    """Each simple command: (words without wrappers, its folder, files on its stdin)."""
    command = _parsed(command)
    words: list[str] = []
    stdin: list[str] = []
    skip = ""           # kind of redirect whose next word is its target
    prev_sep = ""
    pending: list[str] = []
    stack: list[str] = []
    for m in _TOKEN.finditer(command):
        kind = m.lastgroup
        if kind in ("comment", "fd"):
            continue
        if kind == "redir":
            t = m.group()
            skip = "in" if t in ("<", "0<") else "x"
            continue
        if kind == "word":
            w = _unq(m.group())
            if skip == "in":
                stdin.append(_abs(cwd, w))
            elif not skip:
                words.append(w)
            skip = ""
            continue
        sep = m.group()
        skip = ""
        argv = _strip(words) if words and _worth(words[0]) else []
        if argv:
            own = stdin or (pending if prev_sep == "|" else [])
            if argv[0] == "cd":
                if len(argv) > 1 and argv[1] not in ("-", "~") and "$" not in argv[1]:
                    if len(cwd) + len(argv[1]) < 1024:   # a million `cd a &&` is no folder
                        cwd = _abs(cwd, argv[1])
            else:
                yield argv, cwd, own
                if depth < _DEPTH and os.path.basename(argv[0]) in _SHELLS:
                    kind2, val = _shell(argv[1:])
                    if kind2 == "c":
                        yield from _walk(val, cwd, depth + 1)
            pending = ([_abs(cwd, a) for a in argv[1:] if not a.startswith("-")]
                       if sep == "|" and argv[0] == "cat" else [])
        else:
            pending = []
        if sep == "(":
            stack.append(cwd)
        elif sep == ")" and stack:
            cwd = stack.pop()
        words, stdin = [], []
        prev_sep = sep
    argv = _strip(words) if words and _worth(words[0]) else []
    if argv:
        own = stdin or (pending if prev_sep == "|" else [])
        if argv[0] != "cd":
            yield argv, cwd, own
            if depth < _DEPTH and os.path.basename(argv[0]) in _SHELLS:
                kind2, val = _shell(argv[1:])
                if kind2 == "c":
                    yield from _walk(val, cwd, depth + 1)


def _shell(args: list[str]) -> tuple[str, str]:
    """How a shell started with these arguments gets its code:
    ("c", code) | ("file", name) | ("stdin", "") | ("none", "") for a syntax check."""
    i, n = 0, len(args)
    cflag = sflag = check = False
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if a == "-" or a[:1] not in ("-", "+"):
            break
        if not a.startswith("--") and a[0] == "-":
            cflag = cflag or "c" in a
            sflag = sflag or "s" in a
            check = check or "n" in a
        i += 1
    if cflag:
        return ("c", args[i]) if i < n else ("none", "")
    if check:
        return "none", ""
    if sflag or i >= n or args[i] == "-":
        return "stdin", ""
    return "file", args[i]


def _runs_as_shell(path: str) -> bool:
    try:
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            return False
        if os.path.splitext(path)[1].lower() in _NOT_SHELL_EXT:
            return False
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError:
        return False
    if head.startswith(b"#!"):
        parts = head[2:].split(b"\n", 1)[0].decode("utf-8", "replace").split()
        if parts and os.path.basename(parts[0]) == "env":
            parts = [p for p in parts[1:] if not p.startswith("-")]
        return bool(parts) and os.path.basename(parts[0]) in _SHELLS
    return b"\0" not in head


def files_run(command: str, cwd: str) -> list[str]:
    """The absolute paths of the existing files the line runs as shell scripts."""
    out: list[str] = []
    seen: set[str] = set()      # looked at already, found or not
    try:
        def add(p: str) -> None:
            if p not in seen:
                seen.add(p)
                if os.path.isfile(p):
                    out.append(p)
        for argv, where, stdin in _walk(command, cwd):
            b = os.path.basename(argv[0])
            if b in _SHELLS:
                kind, val = _shell(argv[1:])
                if kind == "file":
                    add(_abs(where, val))
                elif kind == "stdin":
                    for p in stdin:
                        add(p)
            elif argv[0] in ("source", ".") and len(argv) > 1:
                add(_abs(where, argv[1]))
            elif "/" in argv[0] and not argv[0].endswith("/"):
                p = _abs(where, argv[0])
                if p not in seen:
                    if _runs_as_shell(p):
                        add(p)
                    else:
                        seen.add(p)
    except Exception:  # noqa: BLE001 - a guard helper must not break the call
        pass
    return out


# --- targets ---------------------------------------------------------------

_BUILTIN = {"install", "add", "remove", "upgrade", "init", "publish", "link", "unlink",
            "config", "list", "ls", "info", "cache", "audit", "update", "i", "exec",
            "dlx", "create", "outdated", "why", "pack", "login", "logout", "version"}
_RECIPE_MARK = re.compile(r"^[\s@+\-]+")
_ASSIGN_MK = re.compile(r"^\s*[^\s:#]+\s*(?:[:+?!]|::)?=")
_RULE = re.compile(r"^([^\s:=#\t][^:=#]*?)\s*::?(?!=)\s*([^#;]*)(?:;(.*))?$")


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _makefile(path: str) -> tuple[dict[str, tuple[list[str], list[str]]], str]:
    """target -> (prerequisites, recipe lines), and the default target."""
    text = _read(path) or ""
    rules: dict[str, tuple[list[str], list[str]]] = {}
    first = ""
    current: list[str] = []
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("\t"):
            while line.endswith("\\") and i < len(lines):
                line = line[:-1] + " " + lines[i].lstrip("\t ")
                i += 1
            rec = _RECIPE_MARK.sub("", line, count=1).strip()
            if rec and not rec.startswith("#"):
                for t in current:
                    rules[t][1].append(rec)
            continue
        while line.endswith("\\") and i < len(lines):
            line = line[:-1] + " " + lines[i]
            i += 1
        current = []
        if _ASSIGN_MK.match(line):
            continue
        m = _RULE.match(line)
        if not m:
            continue
        targets = m.group(1).split()
        deps = [d for d in m.group(2).replace("|", " ").split() if "$" not in d]
        for t in targets:
            if "$" in t:
                continue
            entry = rules.setdefault(t, ([], []))
            entry[0].extend(deps)
            current.append(t)
            if not first and not t.startswith(".") and "%" not in t:
                first = t
        if m.group(3) and m.group(3).strip():
            rec = _RECIPE_MARK.sub("", m.group(3), count=1).strip()
            for t in current:
                rules[t][1].append(rec)
    return rules, first


def _make(args: list[str], where: str, cache: dict) -> list[str]:
    mf = ""
    targets: list[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        i += 1
        if a in ("-C", "--directory") and i < n:
            where = _abs(where, args[i])
            i += 1
        elif a.startswith("--directory="):
            where = _abs(where, a[12:])
        elif a.startswith("-C") and len(a) > 2:
            where = _abs(where, a[2:])
        elif a in ("-f", "--file", "--makefile") and i < n:
            mf = args[i]
            i += 1
        elif a.startswith(("--file=", "--makefile=")):
            mf = a.split("=", 1)[1]
        elif a.startswith("-f") and len(a) > 2 and not a.startswith("--"):
            mf = a[2:]
        elif a in ("-I", "-l", "-o", "-W", "-E", "-O") and i < n:
            i += 1
        elif a == "-j" and i < n and args[i].isdigit():
            i += 1
        elif a.startswith("-") or "=" in a:
            continue
        else:
            targets.append(a)
    if mf:
        path = _abs(where, mf)
    else:
        path = next((p for p in (os.path.join(where, f)
                                 for f in ("GNUmakefile", "makefile", "Makefile"))
                     if os.path.isfile(p)), "")
    if not path:
        return []
    if path not in cache:
        cache[path] = _makefile(path)
    rules, first = cache[path]
    out: list[str] = []
    seen: set[str] = set()
    for root in targets or ([first] if first else []):
        stack = [(root, False)]
        while stack:
            t, done = stack.pop()
            if done:
                out.extend(rules[t][1])
                continue
            if t in seen or t not in rules:
                continue
            seen.add(t)
            stack.append((t, True))
            for d in reversed(rules[t][0]):
                stack.append((d, False))
    return out


def _package(b: str, args: list[str], where: str, cache: dict) -> list[str]:
    cmd = ""
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        i += 1
        if a in ("--prefix", "--dir", "--cwd", "-C") and i < n:
            where = _abs(where, args[i])
            i += 1
        elif a.startswith(("--prefix=", "--dir=", "--cwd=")):
            where = _abs(where, a.split("=", 1)[1])
        elif a in ("-w", "--workspace", "--filter", "-F") and i < n:
            i += 1
        elif a.startswith("-"):
            continue
        else:
            cmd = a
            break
    if not cmd:
        return []
    rest: list[str] = []
    while i < n and args[i] != "--":
        a = args[i]
        i += 1
        if a in ("--prefix", "--dir", "--cwd", "-C") and i < n:
            where = _abs(where, args[i])
            i += 1
        elif a.startswith(("--prefix=", "--dir=", "--cwd=")):
            where = _abs(where, a.split("=", 1)[1])
        elif a in ("-w", "--workspace", "--filter", "-F") and i < n:
            i += 1
        elif not a.startswith("-"):
            rest.append(a)
    if cmd in ("run", "run-script", "rum", "urn"):
        name = rest[0] if rest else ""
    elif b == "npm":
        name = "test" if cmd in ("test", "t", "tst") else "start" if cmd == "start" else ""
    else:
        name = "" if cmd in _BUILTIN else cmd
    if not name:
        return []
    pj = os.path.join(where, "package.json")
    try:
        if pj not in cache:
            cache[pj] = json.loads(_read(pj) or "")["scripts"]
        scripts = cache[pj]
        if not isinstance(scripts, dict) or not isinstance(scripts.get(name), str):
            return []
    except (ValueError, KeyError, TypeError):
        return []
    return [scripts[k] for k in ("pre" + name, name, "post" + name)
            if isinstance(scripts.get(k), str)]


def target_lines(command: str, cwd: str) -> list[str]:
    """The shell commands the make and npm/pnpm/yarn targets on the line run."""
    out: list[str] = []
    cache: dict = {}
    seen: set[tuple] = set()            # the same target asked again says nothing new
    try:
        for argv, where, _stdin in _walk(command, cwd):
            if (where, *argv) in seen:
                continue
            seen.add((where, *argv))
            b = os.path.basename(argv[0])
            if b in ("make", "gmake"):
                out.extend(_make(argv[1:], where, cache))
            elif b in ("npm", "pnpm", "yarn"):
                out.extend(_package(b, argv[1:], where, cache))
    except Exception:  # noqa: BLE001
        pass
    return out
