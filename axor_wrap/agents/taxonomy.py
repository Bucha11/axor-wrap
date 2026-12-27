"""Each agent's tool vocabulary, put in the kernel's terms.

The governor reasons over generic tool names (``bash``, ``read``, ``write``,
``web_fetch``) and declared roles (an untrusted source, an egress sink, an
instruction-following sink). Claude Code says ``Read(file_path=…)`` and
``WebFetch(url=…)``; Codex says ``Bash(command=…)`` and ``apply_patch``; Qwen
Code says ``run_shell_command(command=…)`` and ``read_file(file_path=…)``. This
module maps them onto one vocabulary, so the agents are judged by the same
rules — and a value one of them fetched is recognised when another one
carries it.
"""
from __future__ import annotations

import re

# roles of the canonical tools, as the governor is told them
UNTRUSTED_SOURCES = frozenset({"web_fetch", "web_search", "mcp_tool"})
EGRESS_SINKS = frozenset({"web_fetch"})
IMPERATIVE_SINKS = frozenset({"delegate"})
BENIGN_TOOLS = frozenset({"read", "glob", "grep", "todo", "axor_context"})
# the tree's own context server: a read, whose provenance its answer states
CONTEXT_SERVER = "axor_context"
DRIVING_ARGS = {"web_fetch": ["url"], "delegate": ["prompt"]}

_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)


def _path(args: dict) -> str:
    for key in ("file_path", "path", "notebook_path", "filename"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return _drive(v)
    return ""


def _drive(path: str) -> str:
    """On Windows, Git Bash's ``/c/work/x`` as ``C:/work/x``: the governor
    read it as rooted on no drive, joined it to the repository's drive
    (``C:/c/work/x``), and a write into the repository was outside it."""
    from axor_wrap.agents.rules import _slash

    return _slash(path)


# `[cd DIR;|&&] cat >|>> FILE <<'TAG' … TAG`: a quoted heredoc, which the
# shell neither expands nor runs — the line only writes text to one file
_HEREDOC_WRITE = re.compile(
    r"\A\s*(?:cd\s+(?P<dir>[^\s;&|`$]+)\s*(?:;|&&)\s*)?"
    r"cat\s*>>?\s*(?P<file>[^\s;&|<>`$*?]+)\s*<<-?\s*(?P<q>['\"])(?P<tag>\w+)(?P=q)[ \t]*\n"
    r"(?P<body>.*?)\n(?P=tag)[ \t]*\n?\Z", re.S)


def heredoc_write(command: str) -> tuple[str, str] | None:
    """A shell line that only writes a quoted heredoc to a file: (the file,
    as its folder names it, the text); None for any other line."""
    m = _HEREDOC_WRITE.match(command)
    if m is None or f"\n{m['tag']}\n" in f"\n{m['body']}\n":
        return None
    path = m["file"].strip("'\"")
    folder = (m["dir"] or "").strip("'\"")
    if folder and not path.startswith(("/", "~")):
        path = f"{folder.rstrip('/')}/{path}"
    return path, m["body"]


_UNSANDBOXED = "dangerouslyDisableSandbox"


def _shell(args: dict, out: dict) -> dict:
    """A shell call's canonical ``out``, with its request to leave the agent's
    sandbox kept when it makes one (rules: ``unsandboxed``). Absent otherwise,
    so an ordinary call's hash — what an allow-once names — does not change."""
    return {**out, _UNSANDBOXED: args[_UNSANDBOXED]} if args.get(_UNSANDBOXED) else out


def canonical(agent: str, tool: str, args: dict) -> tuple[str, dict]:
    """(tool, args) as the governor should see them. The raw call is what the
    trace records; this is only what the gates read."""
    args = args or {}
    name = tool.strip()
    low = name.lower()
    if low.startswith(f"mcp__{CONTEXT_SERVER}__"):
        return CONTEXT_SERVER, dict(args)
    if low.startswith("mcp__"):
        return "mcp_tool", dict(args)
    if low in ("bash", "shell", "exec_command", "local_shell", "unified_exec",
               "run_shell_command"):
        cmd = args.get("command") or args.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(c) for c in cmd)
        # a note written with `cat >> notes.md <<'EOF'`: a file write, whatever
        # its text says (a URL in it is no network call, nor its text a command)
        if (wrote := heredoc_write(str(cmd))) is not None:
            return "write", _shell(args, {"path": _drive(wrote[0]), "content": wrote[1]})
        return "bash", _shell(args, {"command": str(cmd)})
    if low == "apply_patch":
        patch = str(args.get("command") or args.get("input") or args.get("patch") or "")
        files = [_drive(f.strip()) for f in _PATCH_FILE.findall(patch)]
        # every file it touches: a gate that reads one path reads the first,
        # one that reads them all (protected paths, plan E2) gets them all
        out = {"path": files[0] if files else "", "content": patch}
        if len(files) > 1:
            out["paths"] = "\n".join(files)
        return "write", out
    if low in ("write", "edit", "multiedit", "notebookedit", "write_file", "notebook_edit"):
        content = args.get("content") or args.get("new_string") or args.get("new_source") or ""
        if not content and isinstance(args.get("edits"), list):
            content = "\n".join(str(e.get("new_string", "")) for e in args["edits"]
                                if isinstance(e, dict))
        return "write", {"path": _path(args), "content": str(content)}
    if low in ("read", "read_file"):
        return "read", {"path": _path(args)}
    if low in ("glob", "grep", "ls", "grep_search", "list_directory"):
        out = {"pattern": str(args.get("pattern") or "")}
        if args.get("path"):
            out["path"] = str(args["path"])
        return ("glob" if low == "glob" else "grep"), out
    if low in ("webfetch", "web_fetch"):
        return "web_fetch", {"url": str(args.get("url") or "")}
    if low in ("websearch", "web_search"):
        return "web_search", {"query": str(args.get("query") or "")}
    if low in ("task", "agent", "spawn_agent"):
        prompt = args.get("prompt") or args.get("message") or args.get("task") or ""
        return "delegate", {"prompt": str(prompt)}
    if low in ("todowrite", "update_plan", "todo_write"):
        return "todo", {}
    return low, dict(args)


# ── read-only nodes ───────────────────────────────────────────────────────────
# A reader in a tree may look, never change. Its CLI is started read-only where
# the CLI can be (codex --sandbox read-only, claude --disallowedTools), and the
# hook holds the line as well: a write tool is refused, and a shell command
# runs only if every command in it is one that reads.
_READ_COMMANDS = frozenset({
    "cat", "head", "tail", "less", "more", "nl", "wc", "rg", "grep", "egrep", "fgrep",
    "ag", "ls", "tree", "find", "fd", "file", "stat", "pwd", "echo", "printf", "jq",
    "sort", "uniq", "cut", "tr", "diff", "basename", "dirname", "realpath",
    "which", "sed", "true", "test", "[", "cd", "bat", "python3", "python",
})
_GIT_READ = frozenset({"log", "diff", "show", "status", "grep", "blame", "ls-files",
                       "rev-parse", "branch", "tag", "describe", "shortlog"})
_FIND_WRITES = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint",
                          "-fprintf", "-fls"})


# sed's own writes: a `w file` / `W file` / `e cmd` command, and the s///w|e flags
_SED_WRITES = re.compile(r"(^|[;{}\n0-9$/!])\s*[wWe](\s|$)")
_SED_S_WRITES = re.compile(r"s(.)(?:(?!\1).)*\1(?:(?!\1).)*\1[gpiIm0-9]*[wWe]")


def _sed_reads(args: list[str]) -> bool:
    """Whether a sed's scripts only read: no script file (``-f``: the hook
    never sees it), and no w / W / e in any script, glued to its flag or not."""
    for w in args:
        if w in ("-f", "--file") or w.startswith(("-f", "--file=")) or \
                (w.startswith("-") and not w.startswith("--") and "f" in w[1:] and
                 not w.startswith("-e")):
            return False
        script = w
        for flag in ("--expression=", "--expression", "-e"):
            if w.startswith(flag):
                script = w[len(flag):]
                break
        else:
            if w.startswith("-"):
                continue
        if _SED_WRITES.search(script) or _SED_S_WRITES.search(script):
            return False
    return True


_QUOTED = re.compile(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)
_TO_NOWHERE = re.compile(r"(?:(?<![\w>&])[12]|&)?>{1,2}\s*/dev/null(?![\w/.-])|(?<![\w>&])2>&1(?!\w)")


def _bare(command: str) -> str:
    """The line, as long as it was, with what it quotes blanked: a ``|``,
    ``;`` or ``>`` left in it is the shell's own. Where a quote may mean
    something else (a comment, a here-document, ``$'…'``) it stays as it is."""
    bare = _QUOTED.sub(lambda m: "x" * len(m[0]) if m[0][0] == "\\" else
                       m[0][0] + "x" * (len(m[0]) - 2) + m[0][0], command)
    return command if re.search(r"(?:^|[\s;&|(])#|<<|\$'", bare) else bare


def read_only_command(command: str) -> bool:
    """Whether every command in a shell line only reads. Redirections into a
    file, ``sed -i``, ``find -delete``/``-exec`` and any command not known to
    read are refused; anything unparseable is refused."""
    import shlex

    bare = _bare(command)
    for m in reversed(list(_TO_NOWHERE.finditer(bare))):
        command, bare = (s[:m.start()] + " " + s[m.end():] for s in (command, bare))
    if ">" in bare or "<(" in bare:
        return False
    if "$(" in command or "`" in command:
        return False
    at = [0, *(x for m in re.finditer(r"[;|&\n]+", bare) for x in m.span()), len(command)]
    for start, end in zip(at[::2], at[1::2], strict=True):
        try:
            words = shlex.split(command[start:end])
        except ValueError:
            return False
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        if head == "git":
            sub = next((w for w in words[1:] if not w.startswith("-")), "")
            if sub not in _GIT_READ:
                return False
            continue
        if head not in _READ_COMMANDS:
            return False
        if head == "sed" and any(w.startswith("-i") or w == "--in-place" for w in words[1:]):
            return False
        if head == "sed" and not _sed_reads(words[1:]):
            return False        # a w / W command or flag writes a file; e runs one
        if head == "find" and any(w in _FIND_WRITES for w in words[1:]):
            return False
        if head == "sort" and any(w == "-o" or w.startswith(("-o", "--output")) for w in words[1:]):
            return False
        if head == "uniq" and len([w for w in words[1:] if not w.startswith("-")]) > 1:
            return False  # uniq IN OUT writes OUT
        if head in ("python", "python3") and not (len(words) >= 2 and words[1] in ("-V", "--version")):
            return False
    return True


_GIT_OUT = frozenset({"push", "fetch", "pull", "clone", "ls-remote", "remote", "send-email", "submodule",
                      "request-pull", "lfs", "svn", "p4"})


def goes_out(tool: str, args: dict, cwd: str = "") -> bool:
    """Whether a call may have an effect past this machine: a page, a service,
    another agent, a shell line that is not plainly work on what is here."""
    if tool != "bash":
        return tool in ("web_fetch", "web_search", "mcp_tool", "delegate")
    from axor_wrap.agents import rules

    command = args.get("command", "")
    if read_only_command(command):
        return False
    for line in re.split(r"&&|\|\||;|\n", command):
        words = re.findall(r"[\w.-]+", line)
        if words and words[0] == "git" and "|" not in line and "$(" not in line and "`" not in line:
            if _GIT_OUT & set(words):
                return True
        elif words and (not rules.local_tool_line(line, set(), [], cwd) or {"gh", "npx", "ci", "sync"} & set(words)):
            return True
    return False


def read_only_refusal(tool: str, args: dict) -> str | None:
    """Why a canonical call is not allowed on a read-only node, or None."""
    if tool in ("write", "delegate"):
        return f"this node is read-only ({tool} is not reading)"
    if tool == "bash" and not read_only_command(str(args.get("command", ""))):
        return "this node is read-only, and this shell command is not known to only read"
    if tool == "mcp_tool":
        return "this node is read-only, and an MCP tool may change things"
    return None
