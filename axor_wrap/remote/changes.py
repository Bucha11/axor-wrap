"""A session's changes, for the phone's Changes panel: the diff, a commit, a PR.

Run in the session's folder (its repository's top), always as argv lists,
never through a shell. What git prints is read as UTF-8 with errors replaced:
a Windows console's code page (cp1251) never decides how a diff reads.

* :func:`collect` — the branch against where it left the default branch
  (``origin/HEAD``, else ``main`` / ``master``); on the default branch, or with
  none found, against ``HEAD``: the work not committed yet. Untracked files
  count as added. The diffs together are cut at :data:`CAP_BYTES`. All of it
  within :data:`ANSWER_S`: the phone waits 30 s, so a git that is slow in this
  folder is said — "took longer than …" — before the phone gives up, never
  left unanswered. Besides the session's folder, every other repository its
  agent worked in (the folders and files its transcript names) that has
  changes or commits of its own: ``repos``.
* :func:`repo_for` — where an act runs: the session's folder, or one of
  those other repositories, named by the phone; never any other.
* :func:`commit` — ``git add`` the paths given (or everything), then commit.
* :func:`pr` — push the current branch (``-u``, never forced) and open a pull
  request with ``gh``; never from the default branch.
* :func:`git_identity` — ``git config --global user.name / user.email``, when
  git does not know who commits on this laptop.
* :func:`branch` — ``git switch -c``: a branch to open the pull request from.
* :func:`pull` — ``git pull --rebase``, when the remote has newer commits;
  a conflict is undone and said, never left half-done.

A refusal is a :class:`GitError` whose message is the sentence for the phone;
its ``code`` says which one (the phone offers the way out: set the identity,
pull first, make a branch), its ``copy`` a command to run on the laptop.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

from axor_wrap.windows import CREATE_NO_WINDOW, IS_WINDOWS

CAP_BYTES = 300_000          # the diffs of one answer, together
MAX_FILES = 1000             # files listed in one answer
MAX_MESSAGE = 5000
MAX_UNTRACKED = 20_000_000    # an untracked file bigger than this is not read
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ANSWER_S = 20.0              # collect answers within this; the phone waits 30 s
COUNT_BYTES = 2_000_000      # an untracked file past the cap is still counted up to this
_deadline = threading.local()
_DIFF = ["-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
         "-M", "--src-prefix=a/", "--dst-prefix=b/"]
_URL = re.compile(r"https://\S+/pull/\d+")


_EMAIL = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")
MAX_BRANCH = 100
MAX_REPOS = 20               # other repositories a session worked in, read at most


class GitError(ValueError):
    """Refused or failed; the message is the sentence for the phone. ``code``:
    ``no_identity``, ``behind``, ``conflict``, ``dirty``, ``gh_auth``, ``no_gh``,
    ``detached``, ``default_branch``, ``nothing``, ``exists`` — or "" for
    anything else; ``copy``: a command for the person to run on the laptop."""

    def __init__(self, message: str, code: str = "", copy: str = "") -> None:
        super().__init__(message)
        self.code, self.copy = code, copy

    def frame(self) -> dict[str, Any]:
        """The refusal as the act frame carries it."""
        return {"text": str(self), **({"code": self.code} if self.code else {}),
                **({"copy": self.copy} if self.copy else {})}


NO_IDENTITY = "Git doesn't know who you are on this laptop — set it?"
BEHIND = "the remote has newer commits — pull first?"
GH_AUTH = "gh isn't signed in on this laptop: run `gh auth login` there"


def _left() -> float | None:
    """Seconds left of the answer's time, or None outside :func:`collect`."""
    until = getattr(_deadline, "at", None)
    return None if until is None else until - time.monotonic()


def _slow() -> GitError:
    return GitError(f"git is slow in this folder: reading the changes took longer than "
                    f"{int(ANSWER_S)} s — see them on the laptop", "slow")


def _run(argv: list[str], cwd: str, timeout: float = 60) -> tuple[int, str, str]:
    left = _left()
    if left is not None:
        if left <= 0:
            raise _slow()
        timeout = min(timeout, left)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=timeout, check=False, env=env,
                           creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0)
    except FileNotFoundError:
        raise GitError(f"{os.path.basename(argv[0])} is not installed on the laptop") from None
    except subprocess.TimeoutExpired:
        if left is not None and timeout == left:
            raise _slow() from None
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


def _untracked(top: str, path: str, room: int = CAP_BYTES) -> tuple[dict[str, Any], str]:
    """An untracked file as an added one, and its diff. ``room``: what is left
    of the answer's diff: a file past it is counted, not shown."""
    full = os.path.join(top, path)
    head = f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
    try:
        size = os.path.getsize(full)
        if size > room and size <= COUNT_BYTES:
            with open(full, "rb") as f:
                data = f.read()
            binary = b"\0" in data[:8000]
            lines = 0 if binary else data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
            return ({"path": path, "added": lines, "removed": 0, "binary": binary,
                     "cut": not binary}, "")
        if size > MAX_UNTRACKED or size > room:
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


def collect(cwd: str, folders: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """What the phone's Changes panel shows. Not a repository: ``repo`` false
    and the sentence in ``message``. Within :data:`ANSWER_S`, or a GitError
    saying git was slow.

    The session's folder's repository is the answer's own fields (as before);
    ``repos`` lists it first, then every other repository among ``folders``
    (the folders and files its agent worked in) with changes or commits of
    its own: a session started in one repository that edits another shows
    both. Each with its ``top`` and ``name``; the diffs of all of them
    together within :data:`CAP_BYTES`."""
    _deadline.at = time.monotonic() + ANSWER_S
    try:
        return _collect(cwd, folders)
    finally:
        _deadline.at = None


def _key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _repo_of(path: str) -> str | None:
    """The repository a path is in: the nearest folder up from it with a
    ``.git`` (a folder, or a worktree's file); None outside any."""
    d = path
    while d and not os.path.isdir(d):
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def _others(primary: str | None, folders: list[str] | tuple[str, ...]) -> list[str]:
    """The repositories of ``folders`` other than ``primary``, once each."""
    seen = {_key(primary)} if primary else set()
    out = []
    for path in folders:
        top = _repo_of(path)
        if top is not None and _key(top) not in seen:
            seen.add(_key(top))
            out.append(top)
    return out[:MAX_REPOS]


def repo_for(cwd: str, folders: list[str] | tuple[str, ...], wanted: str | None) -> str:
    """Where an act runs: the session's folder, or ``wanted`` when it is one
    of the repositories the session worked in."""
    if not wanted:
        return cwd
    try:
        primary: str | None = _top(cwd)
    except GitError:
        primary = None
    if any(_key(top) == _key(wanted) for top in [*([primary] if primary else []),
                                                  *_others(primary, folders)]):
        return wanted
    raise GitError("that repository is not one this session worked in — read the changes again")


def _collect(cwd: str, folders: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    try:
        top: str | None = _top(cwd)
    except _NotRepo as exc:
        top, main = None, {"repo": False, "message": str(exc)}
    else:
        main = _read(top, CAP_BYTES)
    repos = [main] if top else []
    room = CAP_BYTES - _used(main)
    notes = []
    for other in _others(top, folders):
        if (_left() or 1) <= 0:
            notes.append("git was slow: other repositories this session worked in not read")
            break
        try:
            got = _read(other, max(0, room))
        except GitError as exc:
            notes.append(f"{os.path.basename(other)}: {exc}")
            continue
        if got["files"] or got["ahead"]:
            room -= _used(got)
            repos.append(got)
    # what kept another repository out: said apart from the first one's note
    return {**main, "repos": repos, **({"others_note": "; ".join(notes)} if notes else {})}


def _used(found: dict[str, Any]) -> int:
    return sum(len(f["diff"].encode("utf-8")) for f in found.get("files", []))


def _read(top: str, cap: int) -> dict[str, Any]:
    """One repository's changes, its diffs within ``cap`` bytes."""
    branch = current_branch(top)
    base, base_name = _base(top, branch)
    stats = _numstat(_git(top, *_DIFF, "--numstat", "-z", base))
    chunks = _chunks(_git(top, *_DIFF, base))
    files: list[dict[str, Any]] = []
    for i, st in enumerate(stats):
        chunk = chunks[i] if i < len(chunks) else ""
        files.append({**st, "status": _status(chunk) if chunk else "modified", "diff": chunk})
    raw = _git(top, "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard", "-z")
    room = cap - sum(len(f["diff"].encode("utf-8")) for f in files)
    for path in [p for p in raw.split("\0") if p][:MAX_FILES]:
        if (_left() or 1) <= 0:
            raise _slow()
        st, chunk = _untracked(top, path, max(0, room))
        room -= len(chunk.encode("utf-8"))
        files.append({**st, "status": "untracked", "diff": chunk})
    more = max(0, len(files) - MAX_FILES)
    files = files[:MAX_FILES]
    used, cut = 0, 0
    for f in files:
        size = len(f["diff"].encode("utf-8"))
        if f.get("cut"):
            cut += 1
        elif used + size > cap:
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
    return {"repo": True, "top": os.path.normpath(top), "name": os.path.basename(top.rstrip("/\\")) or top,
            "branch": branch, "base": base_name, **_header(top, branch),
            "files": files, "truncated": bool(cut or more), "note": "; ".join(notes)}


def _header(top: str, branch: str) -> dict[str, Any]:
    """The panel's header: how far the branch is ahead of and behind its
    upstream (``upstream``; else the default branch it left), and its last
    commit. ``ahead``/``behind`` are None with nothing to count against."""
    found = _ok(top, "log", "-1", "--format=%h%x00%s")
    last = None
    if found:
        sha, _, subject = found.partition("\0")
        last = {"sha": sha, "subject": subject[:200]}
    against = _ok(top, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}") \
        if branch else None
    if not against and last:
        default = default_branch(top)
        against = default if default and branch != _short(default) else None
    ahead = behind = None
    counted = _ok(top, "rev-list", "--left-right", "--count", f"{against}...HEAD") \
        if against else None
    if counted:
        left, _, right = counted.partition("\t")
        behind, ahead = int(left or 0), int(right or 0)
    return {"ahead": ahead, "behind": behind, "upstream": against or None,
            "last_commit": last}


def _identity(top: str) -> bool:
    """Whether git knows who commits here: a name and an email, from its
    config or the environment git reads them from."""
    name = _ok(top, "config", "user.name") or os.environ.get("GIT_AUTHOR_NAME")
    email = (_ok(top, "config", "user.email") or os.environ.get("GIT_AUTHOR_EMAIL")
             or os.environ.get("EMAIL"))
    return bool(name and email)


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
    branch = current_branch(top)
    if not branch and _ok(top, "rev-parse", "--verify", "--quiet", "HEAD") is not None:
        raise GitError("HEAD is detached — a commit here would be on no branch; make a "
                       "branch first", "detached")
    if not _identity(top):
        raise GitError(NO_IDENTITY, "no_identity")
    spec = ["--", *paths] if paths else []
    _git(top, "add", "-A", *spec)
    if _ok(top, "diff", "--cached", "--quiet", *spec) is not None:
        raise GitError("nothing to commit — there are no changes"
                       + (" in those files" if paths else ""), "nothing")
    code, _, err = _run(["git", "commit", "-q", "-m", message, *spec], top, timeout=120)
    if code != 0:
        if re.search(r"tell me who you are|empty ident|unable to auto-detect email", err, re.I):
            raise GitError(NO_IDENTITY, "no_identity")
        raise GitError(_last(err) or "git commit failed")
    sha = _ok(top, "rev-parse", "--short", "HEAD") or ""
    branch = current_branch(top)
    first = message.splitlines()[0][:120]
    return {"sha": sha, "branch": branch, "text": f"Committed {sha} on {branch}: {first}"}


def git_identity(cwd: str, name: str, email: str) -> dict[str, Any]:
    """Tell git who commits on this laptop: ``git config --global``."""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    email = email.strip() if isinstance(email, str) else ""
    if not name or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise GitError("a name is 1 to 100 characters on one line")
    if len(email) > 254 or not _EMAIL.match(email):
        raise GitError("that is not an email address")
    top = _top(cwd)
    _git(top, "config", "--global", "user.name", name)
    _git(top, "config", "--global", "user.email", email)
    return {"name": name, "email": email,
            "text": f"Git now knows you as {name} <{email}> on this laptop"}


def branch(cwd: str, name: str) -> dict[str, Any]:
    """``git switch -c name``: a new branch from here, the work not committed
    coming along."""
    name = name.strip() if isinstance(name, str) else ""
    top = _top(cwd)
    if not name or len(name) > MAX_BRANCH or name.startswith("-") \
            or _ok(top, "check-ref-format", "--branch", name) is None:
        raise GitError(f"{name!r} cannot be a branch name" if name else "a branch needs a name")
    if _ok(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}") is not None:
        raise GitError(f"a branch named {name} already exists", "exists")
    _git(top, "switch", "-q", "-c", name)
    return {"branch": name, "text": f"Switched to a new branch {name}"}


def pull(cwd: str) -> dict[str, Any]:
    """``git pull --rebase`` of the current branch. A conflict is undone (the
    rebase aborted) and said: the branch is as it was."""
    top = _top(cwd)
    name = current_branch(top)
    if not name:
        raise GitError("HEAD is detached — make a branch first", "detached")
    if _ok(top, "status", "--porcelain", "--untracked-files=no"):
        raise GitError("there are changes not committed — commit them first, then pull",
                       "dirty")
    code, _, err = _run(["git", "pull", "--rebase", "--no-autostash"], top, timeout=180)
    if code != 0:
        gitdir = _ok(top, "rev-parse", "--absolute-git-dir") or ""
        if "conflict" in err.lower() or any(
                os.path.isdir(os.path.join(gitdir, d)) for d in ("rebase-merge", "rebase-apply")):
            _run(["git", "rebase", "--abort"], top)
            raise GitError("the remote's commits conflict with yours — nothing was changed; "
                           "resolve it on the laptop", "conflict")
        if "no tracking information" in err:
            raise GitError(f"{name} has no remote branch to pull from yet")
        raise GitError(f"git pull: {_last(err) or 'failed'}")
    return {"branch": name, **_header(top, name),
            "text": f"Pulled the remote's commits into {name}"}


def pr(cwd: str, title: str = "", body: str = "",
       which: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Push the current branch (``-u``, never forced) and open a pull request
    with gh; the URL back. Refused on the default branch."""
    title = title.strip()[:256] if isinstance(title, str) else ""
    body = body[:20_000] if isinstance(body, str) else ""
    top = _top(cwd)
    branch = current_branch(top)
    if not branch:
        raise GitError("HEAD is detached — make a branch first", "detached")
    default = default_branch(top)
    if default is not None and branch == _short(default):
        raise GitError(f"this is the default branch ({branch}) — make a branch first",
                       "default_branch")
    gh = (which or shutil.which)("gh")
    if gh is None:
        raise GitError("gh (the GitHub CLI) is not installed on the laptop — install it and "
                       "run `gh auth login` there", "no_gh", "gh auth login")
    if _run([gh, "auth", "status"], top, timeout=30)[0] != 0:
        raise GitError(GH_AUTH, "gh_auth", "gh auth login")
    remote = _ok(top, "config", f"branch.{branch}.remote") or "origin"
    if _ok(top, "remote", "get-url", remote) is None:
        raise GitError(f"the repository has no remote {remote!r} to push to")
    code, _, err = _run(["git", "push", "-u", remote,
                         f"refs/heads/{branch}:refs/heads/{branch}"], top, timeout=180)
    if code != 0:
        if re.search(r"\[rejected\]|non-fast-forward|fetch first", err):
            raise GitError(BEHIND, "behind")
        raise GitError(_last(err) or "git push failed")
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
