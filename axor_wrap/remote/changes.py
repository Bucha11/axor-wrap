"""A session's changes, for the phone's Changes panel: the diff, a commit, a PR.

Run in the session's folder (its repository's top), always as argv lists,
never through a shell. What git prints is read as UTF-8 with errors replaced:
a Windows console's code page (cp1251) never decides how a diff reads.

* :func:`collect` — the branch against where it left the default branch
  (``origin/HEAD``, else ``main`` / ``master``); on the default branch, or with
  none found, against ``HEAD``: the work not committed yet. Untracked files
  count as added. The diffs together are cut at :data:`CAP_BYTES`.
* :func:`commit` — ``git add`` the paths given (or everything), then commit.
* :func:`pr` — push the current branch (``-u``, never forced) and open a pull
  request with ``gh``; never from the default branch.

A refusal is a :class:`GitError` whose message is the sentence for the phone.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from axor_wrap.windows import CREATE_NO_WINDOW, IS_WINDOWS

CAP_BYTES = 300_000          # the diffs of one answer, together
MAX_FILES = 1000             # files listed in one answer
MAX_MESSAGE = 5000
MAX_UNTRACKED = 20_000_000    # an untracked file bigger than this is not read
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_DIFF = ["-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
         "-M", "--src-prefix=a/", "--dst-prefix=b/"]
_URL = re.compile(r"https://\S+/pull/\d+")


class GitError(ValueError):
    """Refused or failed; the message is the sentence for the phone."""


def _run(argv: list[str], cwd: str, timeout: float = 60) -> tuple[int, str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=timeout, check=False, env=env,
                           creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0)
    except FileNotFoundError:
        raise GitError(f"{os.path.basename(argv[0])} is not installed on the laptop") from None
    except subprocess.TimeoutExpired:
        raise GitError(f"{os.path.basename(argv[0])} {argv[1] if len(argv) > 1 else ''} "
                       f"took longer than {int(timeout)} s and was stopped") from None
    except OSError as exc:
        raise GitError(f"could not run {os.path.basename(argv[0])}: {exc}") from None
    return (p.returncode, p.stdout.decode("utf-8", "replace"),
            p.stderr.decode("utf-8", "replace"))


def _git(cwd: str, *args: str, timeout: float = 60) -> str:
    """git's output; a failure is said with git's own last line."""
    code, out, err = _run(["git", *args], cwd, timeout)
    if code != 0:
        raise GitError(_last(err) or f"git {args[0]} failed")
    return out


def _ok(cwd: str, *args: str) -> str | None:
    """git's output, or None when it says no."""
    code, out, _ = _run(["git", *args], cwd)
    return out.strip() if code == 0 else None


def _last(text: str) -> str:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return lines[-1][:300] if lines else ""


def _top(cwd: str) -> str:
    if not cwd or not os.path.isdir(cwd):
        raise GitError(f"the session's folder is not on the laptop any more: {cwd}")
    top = _ok(cwd, "rev-parse", "--show-toplevel")
    if not top:
        raise _NotRepo(f"{cwd} is not a git repository — there are no changes to show")
    return top


class _NotRepo(GitError):
    pass


def default_branch(top: str) -> str | None:
    """The default branch as a ref to diff against: ``origin/HEAD``'s target,
    else a local or origin ``main`` / ``master``; None when there is none."""
    head = _ok(top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if head and head.startswith("refs/remotes/"):
        return head[len("refs/remotes/"):]
    for name in ("main", "master"):
        if _ok(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}") is not None:
            return name
        if _ok(top, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}") is not None:
            return f"origin/{name}"
    return None


def _short(ref: str) -> str:
    """``origin/main`` → ``main``: the branch's own name."""
    return ref.split("/", 1)[1] if ref.startswith("origin/") else ref


def current_branch(top: str) -> str:
    """The branch checked out; "" when HEAD is detached."""
    return _ok(top, "symbolic-ref", "--quiet", "--short", "HEAD") or ""


def _base(top: str, branch: str) -> tuple[str, str]:
    """(the commit to diff against, what to call it)."""
    if _ok(top, "rev-parse", "--verify", "--quiet", "HEAD") is None:
        return EMPTY_TREE, "no commits yet"
    default = default_branch(top)
    if default is None or branch == _short(default):
        return "HEAD", "HEAD"
    found = _ok(top, "merge-base", "HEAD", default)
    return (found, default) if found else ("HEAD", "HEAD")


def _numstat(raw: str) -> list[dict[str, Any]]:
    """``git diff --numstat -z``: "a\\tr\\tpath\\0", or "a\\tr\\t\\0old\\0new\\0" for a rename."""
    parts = raw.split("\0")
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(parts):
        head = parts[i]
        i += 1
        if not head:
            continue
        added, removed, path = (head.split("\t", 2) + ["", ""])[:3]
        old = None
        if not path and i + 1 < len(parts):
            old, path = parts[i], parts[i + 1]
            i += 2
        binary = added == "-"
        out.append({"path": path, **({"old_path": old} if old else {}),
                    "added": 0 if binary else int(added or 0),
                    "removed": 0 if binary else int(removed or 0), "binary": binary})
    return out


def _chunks(diff: str) -> list[str]:
    """The diff, one piece per file, in git's order (the numstat's too)."""
    pieces = re.split(r"(?m)^(?=diff --git )", diff)
    return [p for p in pieces if p.startswith("diff --git ")]


def _status(chunk: str) -> str:
    head = chunk.split("\n@@", 1)[0]
    if "\nnew file mode" in head:
        return "added"
    if "\ndeleted file mode" in head:
        return "deleted"
    if "\nrename from " in head:
        return "renamed"
    return "modified"


def _untracked(top: str, path: str) -> tuple[dict[str, Any], str]:
    """An untracked file as an added one, and its diff."""
    full = os.path.join(top, path)
    head = f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
    try:
        if os.path.getsize(full) > MAX_UNTRACKED:
            return ({"path": path, "added": 0, "removed": 0, "binary": True},
                    head + f"Binary files /dev/null and b/{path} differ (too big to show)\n")
        with open(full, "rb") as f:
            data = f.read()
    except OSError:
        return {"path": path, "added": 0, "removed": 0, "binary": False}, ""
    if b"\0" in data[:8000]:
        return ({"path": path, "added": 0, "removed": 0, "binary": True},
                head + f"Binary files /dev/null and b/{path} differ\n")
    lines = data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)
    text = data.decode("utf-8", "replace")
    body = "".join("+" + ln + "\n" for ln in text.splitlines())
    if text and not text.endswith("\n"):
        body += "\\ No newline at end of file\n"
    return ({"path": path, "added": lines, "removed": 0, "binary": False},
            head + f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n{body}")


def collect(cwd: str) -> dict[str, Any]:
    """What the phone's Changes panel shows. Not a repository: ``repo`` false
    and the sentence in ``message``."""
    try:
        top = _top(cwd)
    except _NotRepo as exc:
        return {"repo": False, "message": str(exc)}
    branch = current_branch(top)
    base, base_name = _base(top, branch)
    stats = _numstat(_git(top, *_DIFF, "--numstat", "-z", base))
    chunks = _chunks(_git(top, *_DIFF, base))
    files: list[dict[str, Any]] = []
    for i, st in enumerate(stats):
        chunk = chunks[i] if i < len(chunks) else ""
        files.append({**st, "status": _status(chunk) if chunk else "modified", "diff": chunk})
    raw = _git(top, "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard", "-z")
    for path in [p for p in raw.split("\0") if p][:MAX_FILES]:
        st, chunk = _untracked(top, path)
        files.append({**st, "status": "untracked", "diff": chunk})
    more = max(0, len(files) - MAX_FILES)
    files = files[:MAX_FILES]
    used, cut = 0, 0
    for f in files:
        size = len(f["diff"].encode("utf-8"))
        if used + size > CAP_BYTES:
            f["diff"], f["cut"] = "", True
            cut += 1
        else:
            used += size
    notes = []
    if cut:
        notes.append(f"the diff is cut at {CAP_BYTES // 1000} KB: {cut} file"
                     f"{'s' if cut != 1 else ''} not shown here — see them on the laptop")
    if more:
        notes.append(f"{more} more files not listed")
    return {"repo": True, "branch": branch, "base": base_name,
            "files": files, "truncated": bool(cut or more), "note": "; ".join(notes)}


def commit(cwd: str, message: str, paths: list[str] | None = None) -> dict[str, Any]:
    """Add the paths (or everything) and commit. Refused when nothing would be."""
    message = message.strip() if isinstance(message, str) else ""
    if not message:
        raise GitError("a commit needs a message")
    if len(message) > MAX_MESSAGE:
        raise GitError(f"a commit message is at most {MAX_MESSAGE} characters")
    if paths is not None:
        if not isinstance(paths, list) or not paths or not all(
                isinstance(p, str) and p and not os.path.isabs(p) and not p.startswith(":")
                and ".." not in p.replace("\\", "/").split("/") for p in paths):
            raise GitError("paths are the repository's own files, as the Changes panel lists them")
    top = _top(cwd)
    spec = ["--", *paths] if paths else []
    _git(top, "add", "-A", *spec)
    if _ok(top, "diff", "--cached", "--quiet", *spec) is not None:
        raise GitError("nothing to commit — there are no changes"
                       + (" in those files" if paths else ""))
    _git(top, "commit", "-q", "-m", message, *spec, timeout=120)
    sha = _ok(top, "rev-parse", "--short", "HEAD") or ""
    branch = current_branch(top)
    first = message.splitlines()[0][:120]
    return {"sha": sha, "branch": branch,
            "text": f"Committed {sha} on {branch or 'a detached HEAD'}: {first}"}


def pr(cwd: str, title: str = "", body: str = "",
       which: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Push the current branch (``-u``, never forced) and open a pull request
    with gh; the URL back. Refused on the default branch."""
    title = title.strip()[:256] if isinstance(title, str) else ""
    body = body[:20_000] if isinstance(body, str) else ""
    top = _top(cwd)
    branch = current_branch(top)
    if not branch:
        raise GitError("HEAD is detached — check out a branch first")
    default = default_branch(top)
    if default is not None and branch == _short(default):
        raise GitError(f"this is the default branch ({branch}) — make a branch first")
    gh = (which or shutil.which)("gh")
    if gh is None:
        raise GitError("gh (the GitHub CLI) is not installed on the laptop — install it and "
                       "run gh auth login there")
    if _run([gh, "auth", "status"], top, timeout=30)[0] != 0:
        raise GitError("gh is not logged in on the laptop — run gh auth login there")
    remote = _ok(top, "config", f"branch.{branch}.remote") or "origin"
    if _ok(top, "remote", "get-url", remote) is None:
        raise GitError(f"the repository has no remote {remote!r} to push to")
    _git(top, "push", "-u", remote, f"refs/heads/{branch}:refs/heads/{branch}", timeout=180)
    args = ["--title", title, "--body", body] if title else ["--fill"]
    code, out, err = _run([gh, "pr", "create", "--head", branch, *args], top, timeout=120)
    found = _URL.search(out) or _URL.search(err)
    if code != 0:
        if found and "already exists" in err:
            return {"url": found.group(0), "branch": branch,
                    "text": f"A pull request for {branch} is already open: {found.group(0)}"}
        raise GitError(f"gh pr create: {_last(err) or 'failed'}")
    url = found.group(0) if found else _last(out)
    return {"url": url, "branch": branch, "text": f"Opened a pull request for {branch}: {url}"}
