"""The end of a program (plans PG4, PG11 step 6), on the owner's laptop.

1. **The final check.** Every gate before the approval is run again by the
   program's own gate runner on the integration branch's head, in route
   order, and each pass is a ``gate_result`` signed with the program's
   ``service: gate`` key (a member's "reached" is a claim; this is the
   world). They all name the same commit: nothing unchecked rides along.
2. **The owner's approval** of that commit, signed with the program-owner key.
3. **The end holds** (:func:`axor_core.kernel.route.may_end`): then, and
   only then, the integration branch goes to the forge and one PR to the main branch.

A pushed branch may run by itself: a workflow it changed starts on the push,
with what CI holds, before anybody reads the pull request. So a change of
those files (``GUARDED``) is pushed only once a person let exactly that
content through (``allowed``), whoever asks for the push.
"""
from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from axor_wrap.agents import base_branch
from axor_wrap.agents.program_gate import Check, ProgramGateRunner, _git


# what governs the agents themselves: no agent's to change, by any way there
AGENT_GUARD = ("**/.axor/**", "**/.claude/settings.json", "**/.claude/settings.local.json", "**/.codex/hooks.json",
               "**/.codex/config.toml", "**/.qwen/settings.json", "**/.qwen/.env")
# what a forge or a CI reads from the branch that is pushed
GUARDED = (".github/**", ".circleci/**", ".buildkite/**", ".azure-pipelines/**", ".woodpecker/**", ".gitlab-ci.yml",
           "azure-pipelines.yml", ".travis.yml", "Jenkinsfile", "bitbucket-pipelines.yml", ".woodpecker.yml",
           ".drone.yml", ".cirrus.yml", "appveyor.yml", ".appveyor.yml", *AGENT_GUARD)
HELD = "it changes what CI runs, or what guards the agents, and nobody allowed that:"


def guarded(repo: Path, base: str, head: str, branch: str, remote: str = "origin") -> tuple[dict[str, str], str]:
    """({path: its blob at ``head``, "" where it is deleted} of the guarded files
    that are neither as the base has them nor in the remote's ``branch`` already,
    the commit the work is compared with). What is there now is asked of the
    remote: a local ``origin/main`` is a file an agent's git may have written."""
    from axor_core.kernel.program_gate import matches

    from axor_wrap.agents.worktrees import _files

    asked = [f"refs/heads/{base.removeprefix(f'{remote}/')}", f"refs/heads/{branch}"]
    said = _git(repo, "ls-remote", remote, *asked, check=False, GIT_TERMINAL_PROMPT="0")
    there = {ref: sha for sha, _, ref in (x.partition("\t") for x in said.stdout.splitlines())} \
        if said.returncode == 0 else {}
    for sha in there.values():
        if _git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode:
            _git(repo, "fetch", "--quiet", remote, sha, GIT_TERMINAL_PROMPT="0")
    tip = there.get(asked[0]) or base                 # no remote to ask: nothing goes there either
    since = _git(repo, "merge-base", tip, head).stdout.strip()
    known = [_files(repo, rev) for rev in (since, tip, there.get(asked[1])) if rev]
    now = _files(repo, head)
    return {p: now.get(p, "") for p in sorted({p for files in (now, *known) for p in files})
            if matches(p, GUARDED) and all(files.get(p) != now.get(p) for files in known)}, since


def changes(repo: Path, since: str, head: str, files: list[str]) -> str:
    return _git(repo, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                since, head, "--", *files).stdout


def gate_identity(keys: dict, program: str, *, now: int | None = None) -> dict:
    """This machine's ``service: gate`` key for the program, from its owner (PG0)."""
    from axor_core.federation import org as fo

    from axor_wrap import keys as kk

    held = keys.get("program_gates", {}).get(program)
    if held:
        return held
    owner = kk.program_owner(keys, program)
    now = int(time.time()) if now is None else now
    sk, pk = fo.new_key()
    cert = fo.sign(fo.cert_body(
        keys["org"], f"gate-{program}-{now}", f"{program}-gate", pk, "service",
        issuer_id=keys["operator"], issuer_serial=owner["cert"]["body"]["serial"],
        not_before=now - 3600, not_after=now + kk.YEAR, service_kind="gate",
        constraints={"program": program}), owner["sk"])
    held = {"sk": sk, "chain": [keys["certs"]["admin"], owner["cert"], cert]}
    keys.setdefault("program_gates", {})[program] = held
    kk._save(keys)
    return held


def final_check(program: Any, repo: Path, check: Check, base: str) -> tuple[str, list[str]]:  # noqa: ANN401
    """The integration head, and every gate before the approval that does
    not pass there (empty: they all do)."""
    got = _git(repo, "rev-parse", f"refs/heads/{program.integration_branch}", check=False)
    if got.returncode != 0:
        raise SystemExit(f"no {program.integration_branch} in {repo}")
    head = got.stdout.strip()
    since = _git(repo, "merge-base", base, head, check=False).stdout.strip()
    if not since:
        raise SystemExit(f"{base} is not in {repo}, or shares no history with the program")
    runner = ProgramGateRunner(program, repo, check, holder=lambda _w: None, admitted=lambda _m: None)
    failed = []
    for gate in program.route.gates[:-1]:
        passed, saw = runner._gate(
            gate.id, since, head, lost=False)    # lost tests were judged at each merge
        if not passed:
            failed.append(saw)
    return head, failed


def finish(keys: dict, program: Any, repo: Path, check: Check, *,  # noqa: ANN401
           approve: Callable[[str, str], bool], remote: str = "origin",
           base: str = "", run: Callable[..., Any] = subprocess.run,
           now: int | None = None, closes: int = 0, title: str = "",
           draft: bool = False, allowed: Mapping[str, str] | None = MappingProxyType({}),
           into: str = "") -> str:
    """Check, sign, approve, end: the PR's URL, or SystemExit saying why not.
    ``into``: a branch here takes the head instead, and nothing is pushed
    (work handed over on this computer, axor_wrap.work): its name is returned.
    ``approve(head, summary)`` asks the owner; ``closes``: the issue it came from, ``title`` its title.
    ``base``: the branch it goes to, the remote's (``origin/main``) or one here; "": the
    default one (:mod:`axor_wrap.agents.base_branch`). ``allowed``: what a person
    let through of the guarded files ({path: blob}); None: ``approve`` shows them to one."""
    from axor_core.federation import org as fo
    from axor_core.kernel import org as ko
    from axor_core.kernel import program_gate as rules
    from axor_core.kernel import route as rt

    from axor_wrap import keys as kk

    now = int(time.time()) if now is None else now
    try:
        base = base_branch.look(repo, base, remote).ref
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    root = ko.root_state([keys["genesis"]], keys["pinned"], now, fo.verify, {})
    owner = kk.program_owner(keys, program.id)
    gate = gate_identity(keys, program.id, now=now)

    def authority(doc: dict, chain: list) -> Any:  # noqa: ANN401
        return ko.chain_valid(root, chain, doc, now, None, fo.verify)

    def held(head: str) -> list[str]:
        files, _ = guarded(repo, base, head, program.integration_branch, remote)
        return [p for p, blob in files.items() if (allowed or {}).get(p) != blob]

    if allowed is not None:                           # first: the checks take their time
        at = _git(repo, "rev-parse", f"refs/heads/{program.integration_branch}", check=False).stdout.strip()
        if at and (names := held(at)):
            raise SystemExit(f"{HELD} {', '.join(names)}")
    head, failed = final_check(program, repo, check, base)
    if failed:
        raise SystemExit("the integration head does not pass:\n  " + "\n  ".join(failed))
    base_sha = _git(repo, "merge-base", base, head, check=False).stdout.strip()
    if not base_sha:
        raise SystemExit(f"{base} is not in {repo}, or shares no history with the program")
    probe = fo.sign({"kind": "program", "org": keys["org"], "doc_id": f"program/{program.id}",
                     "seq": program.seq, "issued_at": now, "not_after": now + 60,
                     "namespace": f"program/{program.id}",
                     "scope": {"program": program.id}}, owner["sk"])
    pinned = rules.pin(program, authority(probe, [keys["certs"]["admin"], owner["cert"]]),
                       base_sha)
    if isinstance(pinned, ko.Refusal):
        raise SystemExit(f"the program's route: {pinned.reason}")
    common = {"org": keys["org"], "seq": 1, "issued_at": now, "not_after": now + 86_400,
              "namespace": f"program/{program.id}", "scope": {"program": program.id},
              "run_id": pinned.run_id, "route_hash": pinned.hash, "base_sha": base_sha}
    reached: dict[str, str] = {}
    for g in program.route.gates[:-1]:
        record = {**common, "kind": "gate_result", "doc_id": f"gate/{program.id}/{g.id}/{head}",
                  "gate": g.id, "head_sha": head, "verdict": "pass",
                  "after": {a: reached[a] for a in g.after if a in reached},
                  "outputs": {o.name: head for o in g.outputs}}
        doc = fo.sign(record, gate["sk"])
        got = rt.accept_result(pinned, reached, record, authority(doc, gate["chain"]))
        if isinstance(got, ko.Refusal):
            raise SystemExit(f"gate {g.id}: {got.reason}")
        reached[g.id] = got[f"{g.id}.sha"]
    stat = _git(repo, "diff", "--stat", f"{base_sha}..{head}").stdout.strip()
    names = held(head)
    if names and allowed is not None:                 # the branch moved while it was checked
        raise SystemExit(f"{HELD} {', '.join(names)}")
    if not approve(head, stat + (f"\nIt changes what CI runs, or what guards the agents: {', '.join(names)}"
                                 if names else "")):
        raise SystemExit("not approved: the program goes on")
    approval = {**common, "kind": "approval", "doc_id": f"approve/{program.id}/{head}",
                "decision": "approve", "head_sha": head}
    doc = fo.sign(approval, owner["sk"])
    why = rt.may_end(pinned, reached,
                     [(approval, authority(doc, [keys["certs"]["admin"], owner["cert"]]))], head)
    if why is not None:
        raise SystemExit(f"the program may not end: {why.reason}")
    if into:
        return _into(repo, into, head)
    branch = program.integration_branch
    pushed = run(["git", "-C", str(repo), "push", remote, f"{head}:refs/heads/{branch}"],
                 capture_output=True, text=True)
    if pushed.returncode != 0:
        raise SystemExit(f"push failed: {pushed.stderr.strip()[:300]}")
    pr = run(["gh", "pr", "create", *(["--draft"] if draft else []), "--repo", program.repo, "--base", base.removeprefix(f"{remote}/"), "--head", branch,
              "--title", title or f"{program.feature.strip().splitlines()[0][:180]} (program {program.id})",
              "--body", (f"Closes #{closes}" if closes else program.feature.strip()[:20_000])
                        + f"\n\nProgram {program.id}: every gate passed at {head}, "
                        + ("led here by the axor factory" if closes else "approved by its owner")
                        + f".\n\n{stat}"],
             cwd=repo, capture_output=True, text=True)
    there = re.search(r"already exists:\s*(https://\S+)", pr.stderr or "") if pr.returncode else None
    if there:                                # an earlier round opened it: it has the new commits
        return there.group(1)
    if pr.returncode != 0:
        raise SystemExit(f"the PR was not opened: {pr.stderr.strip()[:300]}")
    return pr.stdout.strip()


def _into(repo: Path, branch: str, head: str) -> str:
    """``branch`` points at ``head``, and nothing else of the checkout changes:
    a branch checked out somewhere would change under its files, so it is refused."""
    ref = f"refs/heads/{branch}"
    out = _git(repo, "worktree", "list", "--porcelain", check=False).stdout
    if f"branch {ref}" in out.splitlines():
        raise SystemExit(f"{branch} is checked out in a worktree: it is not moved under its files")
    was = _git(repo, "rev-parse", "--verify", "-q", ref, check=False).stdout.strip()
    moved = _git(repo, "update-ref", "-m", "axor: the work's last checks passed", ref, head, was or "0" * len(head),
                 check=False)
    if moved.returncode != 0:
        raise SystemExit(f"{branch} was not moved: {moved.stderr.strip()[:300]}")
    return branch
