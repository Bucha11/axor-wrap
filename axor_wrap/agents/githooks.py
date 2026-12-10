"""Git as an edge (axor-core plan, phase 3: W3).

A tree node's commits carry who made them and what its context held:

    Axor-Node: <node id>        (a retry is a new node: the id names the attempt)
    Axor-Run:  <tree run>
    Axor-Root: web,file | clean (the node's context root when it committed)

They are added by a ``commit-msg`` hook that the node's git finds through
``core.hooksPath``, set for the node's processes only (``GIT_CONFIG_*`` in its
environment), never in the repository's config. The hook then runs the
repository's own hook of the same name, so a project's hooks keep working.

Merging a node's commits is a gate: :func:`merge_refusal` lets a merge,
rebase or cherry-pick through only when the content it brings in is the
artifact the parent's acceptance check accepted (plan E7), by tree hash.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

HOOK_NAMES = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "post-rewrite",
    "reference-transaction", "push-to-checkout", "pre-auto-gc", "fsmonitor-watchman",
)
ENV_ORIGINAL = "AXOR_GIT_HOOKS_ORIGINAL"
TRAILERS = ("Axor-Node", "Axor-Run", "Axor-Root")


def _git(root: str, *args: str, env: dict | None = None) -> str:
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True,
                          timeout=30, check=True, env=env).stdout.strip()


def original_hooks(root: str) -> str:
    """The repository's own hooks directory, as git would find it."""
    try:
        configured = _git(root, "config", "--get", "core.hooksPath")
    except (OSError, subprocess.SubprocessError):
        configured = ""
    if configured:
        return str(Path(root, os.path.expanduser(configured)).resolve())
    try:
        common = _git(root, "rev-parse", "--git-common-dir")
    except (OSError, subprocess.SubprocessError):
        return ""
    return str(Path(root, common, "hooks").resolve())


def hooks_dir(state_dir: str) -> str:
    """A directory of dispatchers, one per hook name, all into this module."""
    d = Path(state_dir) / "git-hooks"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in HOOK_NAMES:
        p = d / name
        body = (f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m axor_wrap.agents.githooks "
                f"{name} \"$@\"\n")
        if not p.exists() or p.read_text() != body:
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(d)


def git_env(root: str, state_dir: str, base: dict | None = None) -> dict[str, str]:
    """Environment entries that point a node's git at the dispatchers,
    appended to any ``GIT_CONFIG_*`` entries already there."""
    base = base if base is not None else dict(os.environ)
    try:
        n = int(base.get("GIT_CONFIG_COUNT", "0") or 0)
    except ValueError:
        n = 0
    return {
        "GIT_CONFIG_COUNT": str(n + 1),
        f"GIT_CONFIG_KEY_{n}": "core.hooksPath",
        f"GIT_CONFIG_VALUE_{n}": hooks_dir(state_dir),
        ENV_ORIGINAL: original_hooks(root),
    }


# ── trailers ─────────────────────────────────────────────────────────────────


def root_trailer(sources: list[str]) -> str:
    return ",".join(sorted(sources)) or "clean"


def add_trailers(message_file: str, env: dict) -> None:
    node = env.get("AXOR_NODE_ID", "")
    if not node:
        return
    sources = _ask_root(env)
    pairs = [("Axor-Node", node), ("Axor-Run", env.get("AXOR_TREE_RUN", "")),
             ("Axor-Root", root_trailer(sources) if sources is not None else "unknown")]
    args = ["git", "interpret-trailers", "--in-place", "--if-exists", "replace"]
    for k, v in pairs:
        args += ["--trailer", f"{k}: {v}"]
    subprocess.run([*args, message_file], check=True, timeout=30)


def _ask_root(env: dict) -> list[str] | None:
    try:
        from axor_wrap.agents import client

        root = client.workspace_root(os.getcwd())
        return client.node_root(root, env.get("AXOR_NODE_ID", ""))
    except Exception:  # noqa: BLE001 - a commit is never blocked on the sidecar
        return None


def trailers(root: str, sha: str) -> dict[str, str]:
    raw = _git(root, "log", "-1", "--format=%(trailers:only,unfold)", sha)
    out = {}
    for line in raw.splitlines():
        k, _, v = line.partition(":")
        if k.strip() in TRAILERS:
            out[k.strip()] = v.strip()
    return out


def root_of(trailer: str) -> Any:
    """``Axor-Root`` as a CausalRoot; anything unreadable is cross_process_in."""
    from axor_core.contracts.taint import TaintSource
    from axor_core.taint.causal_root import CausalRoot

    if trailer == "clean":
        return CausalRoot()
    try:
        return CausalRoot(sources=frozenset(TaintSource(s) for s in trailer.split(",") if s))
    except ValueError:
        return CausalRoot.cross_process_in()


# ── the merge gate ───────────────────────────────────────────────────────────

_INTEGRATES = re.compile(r"(?:^|[;&|(]\s*)git\s+(?:-C\s+\S+\s+)?(merge|rebase|cherry-pick)\b([^;&|]*)")


def integrations(command: str) -> list[tuple[str, list[str]]]:
    """``(verb, refs)`` for each merge / rebase / cherry-pick in a shell line."""
    out = []
    for verb, rest in _INTEGRATES.findall(command):
        try:
            words = shlex.split(rest)
        except ValueError:
            words = rest.split()
        refs = [w for w in words if not w.startswith("-")]
        if any(w in ("--abort", "--continue", "--quit", "--skip") for w in words):
            continue
        out.append((verb, refs))
    return out


def _commits(root: str, verb: str, ref: str) -> list[str]:
    if verb == "cherry-pick":
        if ".." in ref:
            return _git(root, "rev-list", ref).split()
        return [_git(root, "rev-parse", f"{ref}^{{commit}}")]
    return _git(root, "rev-list", f"HEAD..{ref}").split()


def node_commits(root: str, command: str) -> list[tuple[str, str, dict]]:
    """``(verb, sha, trailers)`` of tree-node commits the command would bring in."""
    out = []
    for verb, refs in integrations(command):
        for ref in refs[:8]:
            try:
                shas = _commits(root, verb, ref)
            except (OSError, subprocess.SubprocessError):
                continue
            for sha in shas[:500]:
                t = trailers(root, sha)
                if t.get("Axor-Node"):
                    out.append((verb, sha, t))
    return out


def tree_of(root: str, rev: str) -> str:
    return _git(root, "rev-parse", f"{rev}^{{tree}}")


def merge_refusal(root: str, command: str, accepted: dict[str, dict],
                  tree_run: str = "") -> str | None:
    """Why this command may not bring tree-node commits in, or None.

    ``accepted`` maps an accepted artifact's tree hash to its record
    (``node``, ``tree_run``, ``decision``). A merge or rebase must bring in a
    tip whose tree was accepted; a cherry-pick, each picked commit's tree."""
    found = node_commits(root, command)
    if not found:
        return None
    to_check: dict[str, dict] = {}
    for verb, refs in integrations(command):
        for ref in refs[:8]:
            try:
                if verb == "cherry-pick":
                    for sha in _commits(root, verb, ref):
                        if trailers(root, sha).get("Axor-Node"):
                            to_check[sha] = trailers(root, sha)
                else:
                    tip = _git(root, "rev-parse", f"{ref}^{{commit}}")
                    if any(sha for v, sha, _ in found if v == verb):
                        to_check[tip] = trailers(root, tip)
            except (OSError, subprocess.SubprocessError):
                return f"the commit {ref!r} could not be resolved, so its acceptance cannot be checked"
    for sha, t in to_check.items():
        rec = accepted.get(tree_of(root, sha))
        run = tree_run or t.get("Axor-Run", "")
        if rec is None or (run and rec.get("tree_run") != run):
            return (f"commit {sha[:12]} brings in work by tree node "
                    f"{t.get('Axor-Node') or 'unknown'} that no acceptance check accepted — "
                    "merge only the artifact the parent's check passed")
        if rec.get("decision") != "open":
            return (f"commit {sha[:12]} was accepted by an eval written under an untrusted "
                    "root — an operator must approve this merge")
    return None


# ── tree → sidecar acceptance, authenticated per run ─────────────────────────


def sign_accepted(key: bytes, record: dict) -> str:
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def verify_accepted(key: bytes, record: dict, mac: str) -> bool:
    return hmac.compare_digest(sign_accepted(key, record), mac)


# ── the dispatcher ───────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return 0
    name, args = argv[0], argv[1:]
    if name == "commit-msg" and args:
        try:
            add_trailers(args[0], dict(os.environ))
        except Exception as exc:  # noqa: BLE001 - never block a commit on provenance
            print(f"axor: could not add provenance trailers: {exc}", file=sys.stderr)
    original = os.environ.get(ENV_ORIGINAL, "")
    hook = Path(original, name) if original else None
    if hook is not None and hook.is_file() and os.access(hook, os.X_OK):
        env = {k: v for k, v in os.environ.items() if k != ENV_ORIGINAL}
        return subprocess.run([str(hook), *args], env=env).returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
