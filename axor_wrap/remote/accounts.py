"""This laptop's agent accounts: each Claude Code config folder, each Codex
home, each Qwen Code home.

A developer with two Claude Code accounts keeps the second in its own config
folder (``CLAUDE_CONFIG_DIR=~/.claude-work``); Codex the same with
``CODEX_HOME``. So the accounts are found on disk, not configured:

* Claude Code: ``~/.claude``, every ``~/.claude-*`` folder that holds a Claude
  Code config (``settings.json``, ``.credentials.json``, ``.claude.json`` or
  ``projects``), and ``CLAUDE_CONFIG_DIR`` when it is set;
* Codex: ``~/.codex``, every ``~/.codex-*`` folder that holds a Codex home
  (``config.toml``, ``auth.json``, ``hooks.json`` or ``sessions``), and
  ``CODEX_HOME`` when it is set;
* Qwen Code: ``~/.qwen``, every ``~/.qwen-*`` folder that holds a Qwen Code
  home (``settings.json``, ``oauth_creds.json``, ``installation_id`` or
  ``projects``), and ``QWEN_HOME`` when it is set.

An account's id is its agent and its folder's name (``claude-code:.claude``,
``claude-code:.claude-work``); its suggested name is what the folder's name
says (``.claude`` → personal, ``.claude-work`` → work). The heartbeat reports
id, agent, name, whether it is the agent's own folder and the names of the
skills in its skills folder — never a path, a key or an email. A session belongs to the account whose folder its hooks saw
(``claude_config_dir`` / ``codex_home``, axor_wrap.remote.profiles.inputs); a
new session from the phone names an account by id and starts with that
account's folder (none for the agent's own: no override).

A provider account (axor_wrap.remote.providers: DeepSeek, Kimi, … with a key
sealed to this machine) is a Claude Code account too, held by the plane, not
found on disk: id ``claude-code:provider-<preset>-<hex>``. It starts its
sessions with the preset's environment and its key; a session is its when
its base URL is the account's. One whose endpoint also speaks OpenAI's API
(``agents``: axor_wrap.remote.providers.agents_of) starts Qwen Code sessions
as well, with the same key.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

# agent -> (its own folder in the home, the variable that moves it, what a config holds)
_AGENTS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "claude-code": (".claude", "CLAUDE_CONFIG_DIR",
                    ("settings.json", ".credentials.json", ".claude.json", "projects")),
    "codex": (".codex", "CODEX_HOME", ("config.toml", "auth.json", "hooks.json", "sessions")),
    "qwen-code": (".qwen", "QWEN_HOME",
                  ("settings.json", "oauth_creds.json", "installation_id", "projects")),
}
# the profiles input that names a session's folder, per agent
INPUT = {"claude-code": "claude_config_dir", "codex": "codex_home", "qwen-code": "qwen_home"}


def serves(account: dict[str, Any], agent: str) -> bool:
    """Whether a session of ``agent`` may start with this account: its own
    agent's, or one of the agents a provider account starts."""
    return agent in (account.get("agents") or [account["agent"]])


_NAME = re.compile(r"[^A-Za-z0-9._-]")


def _key(path: str) -> str:
    """One folder however it is written (case folds on Windows)."""
    return os.path.normcase(os.path.normpath(path))


def _account(agent: str, path: Path, standard: bool) -> dict[str, Any]:
    base, _, _ = _AGENTS[agent]
    folder = path.name
    if standard:
        name = "personal"
    elif folder.startswith(base + "-") and len(folder) > len(base) + 1:
        name = folder[len(base) + 1:]
    else:
        name = folder.lstrip(".") or folder
    return {"id": f"{agent}:{_NAME.sub('_', folder)[:60]}", "agent": agent,
            "name": name[:40], "standard": standard, "dir": str(path)}


def detect(home: Path | None = None, env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """The accounts on this machine, the agent's own folder first; each
    ``{"id", "agent", "name", "standard", "dir"}``."""
    home = home or Path.home()
    env = os.environ if env is None else env
    out: list[dict[str, Any]] = []
    for agent, (base, var, marks) in _AGENTS.items():
        own = home / base
        try:
            others = sorted(p for p in home.iterdir() if p.name.startswith(base + "-")
                            and any((p / m).exists() for m in marks))
        except OSError:
            others = []
        moved = [Path(os.path.expanduser(env[var]))] if env.get(var) else []
        seen: set[str] = set()
        for path in [own, *others, *moved]:
            standard = _key(str(path)) == _key(str(own))
            account = _account(agent, path, standard)
            # once each; a CLAUDE_CONFIG_DIR elsewhere named like one here is not a second
            if _key(str(path)) in seen or account["id"] in seen or not path.is_dir():
                continue
            seen |= {_key(str(path)), account["id"]}
            out.append(account)
    return out


def wire(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the heartbeat says of them: no folder — and the names of the skills
    in the account's own skills folder (``~/.claude/skills``,
    ``$CLAUDE_CONFIG_DIR/skills``, ``$CODEX_HOME/skills``), which every
    repository's sessions of that account get."""
    from axor_wrap.worker import skills_under

    return [{**{k: a[k] for k in ("id", "agent", "name", "standard")},
             "skills": skills_under(Path(a["dir"]) / "skills")} for a in accounts]


def of_session(agent: str, inputs: dict[str, str],
               accounts: list[dict[str, Any]]) -> str | None:
    """The id of the account a session ran under: the one whose folder its
    hooks saw; None when that folder is none of this machine's accounts."""
    if agent == "claude-code" and inputs.get("base_url"):
        from axor_wrap.remote.providers import base_url

        url = inputs["base_url"].rstrip("/")
        found = next((a["id"] for a in accounts if a.get("provider") and base_url(a) == url), None)
        if found:
            return found
    if agent == "qwen-code" and inputs.get("openai_base_url"):
        from axor_wrap.remote.providers import openai_url

        url = inputs["openai_base_url"].rstrip("/")
        found = next((a["id"] for a in accounts if a.get("provider") and openai_url(a) == url),
                     None)
        if found:
            return found
    got = inputs.get(INPUT.get(agent, ""), "")
    if not got:
        return None
    want = _key(got)
    return next((a["id"] for a in accounts if a["agent"] == agent and not a.get("provider")
                 and _key(a["dir"]) == want), None)


def spawn_env(account: dict[str, Any], agent: str = "") -> dict[str, str]:
    """What a new session of this account starts with: the agent's own
    folder needs nothing, any other is named; a provider account's is its
    preset's, with its key opened here, in memory (in-process starts only:
    a terminal's goes through providers.launch_env) — for ``agent``, which a
    provider account may start more than one of."""
    if account.get("provider"):
        from axor_wrap.remote import providers

        plane = providers.PLANE
        key = providers.open_key(account, plane.machine, plane.private() if plane.private else None)
        return providers.env_for(account, key, agent or account.get("agent", "claude-code"))
    if account.get("standard"):
        return {}
    return {_AGENTS[account["agent"]][1]: account["dir"]}


def folder_env(agent: str, inputs: dict[str, str]) -> dict[str, str]:
    """The variable that moves ``agent``'s folder to the one a session's
    hooks saw (``inputs``: axor_wrap.remote.profiles.inputs); {} for the
    agent's own folder."""
    base, var, _ = _AGENTS[agent]
    got, home = inputs.get(INPUT[agent], ""), inputs.get("home", "")
    if not got or not home or _key(got) == _key(os.path.join(home, base)):
        return {}
    return {var: got}


def for_folder(agent: str, folder: str, rules: dict[str, Any],
               accounts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The account work in ``folder`` runs under, as its owner set it in the
    console (``{"defaults": {agent: id}, "folders": [{"path", "account"}]}``):
    the closest folder given to one of the agent's accounts, else the
    agent's default, else its own folder — the rule New session follows."""
    mine = {a["id"]: a for a in accounts if serves(a, agent)}
    want = _key(folder)
    best: dict[str, Any] | None = None
    for f in rules.get("folders") or []:
        if not isinstance(f, dict) or f.get("account") not in mine \
                or not isinstance(f.get("path"), str):
            continue
        base = _key(f["path"])
        if (want == base or want.startswith(base.rstrip(os.sep) + os.sep)) \
                and (best is None or len(base) > len(_key(best["path"]))):
            best = f
    if best is not None:
        return mine[best["account"]]
    chosen = (rules.get("defaults") or {}).get(agent)
    return mine.get(chosen) or next((a for a in mine.values() if a["standard"]),
                                    next((a for a in mine.values() if a["agent"] == agent),
                                         next(iter(mine.values()), None)))


# what a job of `axor-wrap worker` set in this process's environment for the
# agents it starts, each with what it was before (None: not set): the
# daemon's sessions host runs in this process too, and a session opened from
# the phone meanwhile is not the job's
_JOB_SET: dict[str, str | None] = {}


@contextlib.contextmanager
def job_environ(env: dict[str, str], *, clean: bool = False):  # noqa: ANN201
    """``env`` in this process's environment while a job runs: the eval
    runners start its agents with the environment they find. ``clean`` (a
    team runner's job): nothing else of this process's environment but its
    clean base (axor_wrap.issued.clean_base) — what the rest is comes back
    after the job, and own_environ() keeps seeing it meanwhile."""
    from axor_wrap.issued import base_var

    drop = [k for k in os.environ if k not in env and not base_var(k)] if clean else []
    touched = [*env, *drop]
    _JOB_SET.update({k: os.environ.get(k) for k in touched if k not in _JOB_SET})
    os.environ.update(env)
    for k in drop:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        for k in touched:
            before = _JOB_SET.pop(k, None)
            if before is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = before


def own_environ() -> dict[str, str]:
    """This process's environment without what a running job set in it: what
    anything else it starts (a session from the phone, a terminal) gets."""
    out = dict(os.environ)
    for k, before in _JOB_SET.items():
        if before is None:
            out.pop(k, None)
        else:
            out[k] = before
    return out


def is_home_or_root(folder: str) -> bool:
    """The home folder or the root of a drive: no project folder. Claude Code
    never records trust for the home folder (its dialog's Yes holds for one
    session), so a session started there waits on a prompt nobody answers."""
    real = os.path.realpath(folder)
    return _key(real) == _key(os.path.realpath(Path.home())) or os.path.dirname(real) == real


def trust_folder(agent: str, folder: str, env: dict[str, str]) -> None:
    """Record ``folder`` as trusted in the config the agent will start with,
    as the agent's own trust prompt does when its owner answers Yes: the
    folder picked on the phone is that answer. ``env`` is what the session
    starts with (its account's folder, if any). Best effort: a config that
    cannot be read or written is left alone (the agent then asks)."""
    _, var, _ = _AGENTS[agent]
    moved = env.get(var) or own_environ().get(var)
    real = os.path.realpath(folder)
    try:
        if agent == "claude-code":
            # Claude Code: projects[<real path, "/" on Windows>].hasTrustDialogAccepted
            # in .claude.json — in CLAUDE_CONFIG_DIR when set, else in the home
            path = Path(os.path.expanduser(moved or "~")) / ".claude.json"
            text = path.read_text(encoding="utf-8")   # none: never made (it is the whole state)
            data = json.loads(text)
            key = real.replace("\\", "/") if os.name == "nt" else real
            project = data.setdefault("projects", {}).setdefault(key, {})
            if project.get("hasTrustDialogAccepted") is True:
                return
            project["hasTrustDialogAccepted"] = True
            _replace(path, json.dumps(data, indent=2, ensure_ascii=False))
        elif agent == "qwen-code":
            # Qwen Code (its folder trust is off unless turned on): {"<path>":
            # "TRUST_FOLDER"} in trustedFolders.json, in QWEN_HOME when set
            path = Path(os.path.expanduser(moved or "~/.qwen")) / "trustedFolders.json"
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(data, dict) or real in data:
                return      # its owner already answered (trusted or not)
            data[real] = "TRUST_FOLDER"
            path.parent.mkdir(parents=True, exist_ok=True)
            _replace(path, json.dumps(data, indent=2, ensure_ascii=False))
        else:
            # Codex: [projects."<path>"] trust_level = "trusted" in config.toml
            path = Path(os.path.expanduser(moved or "~/.codex")) / "config.toml"
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            if os.name == "nt" and real[1:2] == ":":
                real = real[0].lower() + real[1:]    # as Codex writes it: c:\\projects
            if real in (tomllib.loads(text).get("projects") or {}):
                return      # its owner already answered (trusted or not)
            added = (text.rstrip("\n") + "\n\n" if text.strip() else "") \
                + f"[projects.{json.dumps(real)}]\ntrust_level = \"trusted\"\n"
            tomllib.loads(added)                     # still a valid config, or nothing is written
            path.parent.mkdir(parents=True, exist_ok=True)
            _replace(path, added)
    except (OSError, ValueError, AttributeError):
        return


def _replace(path: Path, text: str) -> None:
    """Write ``path`` whole or not at all, keeping its mode."""
    tmp = path.with_name(f".{path.name}.axor-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def by_id(account_id: str, agent: str, accounts: list[dict[str, Any]]) -> dict[str, Any]:
    """The account a spawn names, or a ValueError in plain words."""
    for a in accounts:
        if a["id"] == account_id:
            if not serves(a, agent):
                raise ValueError(f"the account {a['name']!r} is not a {agent} account")
            return a
    names = ", ".join(a["name"] for a in accounts if serves(a, agent)) or "none"
    raise ValueError(f"this laptop has no account {account_id!r} (its {agent} accounts: "
                     f"{names}) — open New session again and pick one")


def install_hooks(accounts: list[dict[str, Any]], *, missing_only: bool = False) -> list[Path]:
    """The axor hooks (and axor_pair) in each account's folder, as ``agents
    install --user`` writes them in the agent's own: every session of every
    account is seen. Idempotent; the account's own settings are kept.

    ``missing_only`` (the heartbeat): only where an agent's own folder has
    them and this account's has none yet — a folder added since connecting
    joins without asking again, and nothing is written for an agent the
    developer never connected — or where they are an older axor-wrap's
    command (hooks_stale): an update takes effect without installing again."""
    from axor_wrap.agents.install import has_hooks, hooks_stale, install, install_mcp

    here = Path.cwd()
    done: list[Path] = []
    for a in accounts:
        folder = None if a["standard"] else Path(a["dir"])
        if missing_only:
            if folder is None:
                if not hooks_stale(a["agent"], here, user=True):
                    continue
            elif not has_hooks(a["agent"], here, user=True) or (
                    has_hooks(a["agent"], here, config_dir=folder)
                    and not hooks_stale(a["agent"], here, config_dir=folder)):
                continue
        try:
            done.append(install(a["agent"], here, user=True, config_dir=folder))
            # a Claude Code folder's .claude.json is its whole state: one is
            # never made here (an empty one would start Claude Code's onboarding)
            if folder is None or a["agent"] != "claude-code" \
                    or (folder / ".claude.json").exists():
                install_mcp(a["agent"], here, user=True, config_dir=folder)
        except (OSError, ValueError):
            continue        # a folder it cannot write (or a broken settings.json): left alone
    return done


def report() -> list[dict[str, Any]]:
    """The heartbeat's accounts: found now, a new one's hooks written."""
    found = detect()
    install_hooks(found, missing_only=True)
    return wire(found)
