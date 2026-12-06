"""Which account a session runs under: "personal", "work", ….

How a developer separates two Claude Code (or Codex) accounts is not known in
advance — a second ``CLAUDE_CONFIG_DIR``, an API key, a gateway, another
``HOME``, a wrapper script that sets one of these. So recognition is a chain of
detectors over the agent's environment, each producing a non-secret input; the
inputs reduce to one **fingerprint**, and ``~/.axor/profiles.json`` names
fingerprints (or matches inputs directly):

    {"profiles": [
      {"name": "Личный", "color": "#3b82f6",
       "match": {"claude_config_dir": "~/.claude-personal"}},
      {"name": "Работа", "color": "#f59e0b",
       "match": {"claude_config_dir": "~/.claude-work"},
       "env": {"CLAUDE_CONFIG_DIR": "~/.claude-work"}}
    ]}

No profiles file: every session belongs to one implicit profile, ``default``
— a developer with one account configures nothing. Once the file exists, a
session no profile matches is **unknown**, and its content is not sent
anywhere until it is named (fail-closed).

Keys are never kept: a key's input is the first 8 hex digits of its SHA-256.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

DEFAULT = "default"
ENV_FILE = "AXOR_PROFILES"

_KEY_ENV = {
    "anthropic_key_fp": "ANTHROPIC_API_KEY",
    "anthropic_token_fp": "ANTHROPIC_AUTH_TOKEN",
    "openai_key_fp": "OPENAI_API_KEY",
}
# what decides the account, strongest first, per agent
_ORDER = {
    "claude-code": ("anthropic_key_fp", "anthropic_token_fp", "provider", "base_url",
                    "claude_config_dir", "account_email"),
    "codex": ("openai_key_fp", "codex_home", "account_email"),
    "qwen-code": ("openai_key_fp", "openai_provider", "openai_base_url", "qwen_home"),
}


def _fp(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:8]


def _norm(path: str, home: str) -> str:
    if path.startswith("~"):
        path = home + path[1:]
    return os.path.normpath(path)


def inputs(env: dict[str, str]) -> dict[str, str]:
    """The non-secret inputs of an agent's environment (run in the hook)."""
    home = env.get("HOME") or str(Path.home())
    out: dict[str, str] = {"home": home}
    out["claude_config_dir"] = _norm(env.get("CLAUDE_CONFIG_DIR") or "~/.claude", home)
    out["codex_home"] = _norm(env.get("CODEX_HOME") or "~/.codex", home)
    out["qwen_home"] = _norm(env.get("QWEN_HOME") or "~/.qwen", home)
    for name, var in _KEY_ENV.items():
        if env.get(var):
            out[name] = _fp(env[var])
    if env.get("ANTHROPIC_BASE_URL"):
        out["base_url"] = env["ANTHROPIC_BASE_URL"].rstrip("/")
        # a provider's endpoint (axor_wrap.remote.providers) is named as its preset
        from axor_wrap.remote.providers import id_of

        if id_of(out["base_url"]):
            out["provider"] = id_of(out["base_url"])
    if env.get("ANTHROPIC_MODEL"):
        out["model"] = env["ANTHROPIC_MODEL"][:128]
    if env.get("OPENAI_BASE_URL"):
        # Qwen Code on a provider's OpenAI-compatible endpoint (a preset's, or any)
        out["openai_base_url"] = env["OPENAI_BASE_URL"].rstrip("/")
        from axor_wrap.remote.providers import id_of

        if id_of(out["openai_base_url"]):
            out["openai_provider"] = id_of(out["openai_base_url"])
    if env.get("OPENAI_MODEL"):
        out["openai_model"] = env["OPENAI_MODEL"][:128]
    for var, provider in (("CLAUDE_CODE_USE_BEDROCK", "bedrock"),
                          ("CLAUDE_CODE_USE_VERTEX", "vertex")):
        if env.get(var, "") not in ("", "0", "false"):
            out["provider"] = provider
    return out


def account_email(agent: str, ins: dict[str, str]) -> str:
    """The signed-in account's email, where the agent's config shows one.

    Claude Code keeps it in ``.claude.json`` (inside CLAUDE_CONFIG_DIR when
    that is set, else in the home directory) under ``oauthAccount``. The
    format is not documented: anything unexpected is simply no email."""
    if agent != "claude-code":
        return ""
    home = ins.get("home") or str(Path.home())
    cfg = ins.get("claude_config_dir") or ""
    default = os.path.normpath(os.path.join(home, ".claude"))
    candidates = [Path(cfg) / ".claude.json"] if cfg and cfg != default else []
    candidates.append(Path(home) / ".claude.json")
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        account = data.get("oauthAccount") if isinstance(data, dict) else None
        if isinstance(account, dict) and isinstance(account.get("emailAddress"), str):
            return account["emailAddress"]
    return ""


def fingerprint(agent: str, ins: dict[str, str]) -> str:
    """One string naming the account: the strongest input that is set."""
    for name in _ORDER.get(agent, ()):
        value = ins.get(name)
        if value:
            return f"{name}:{value}"
    return f"home:{ins.get('home', '')}"


def config_path() -> Path:
    return Path(os.environ.get(ENV_FILE) or Path.home() / ".axor" / "profiles.json")


def load() -> list[dict[str, Any]] | None:
    """The configured profiles; None when there is no profiles file at all."""
    path = config_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []          # a broken file is "configured, matches nothing": fail closed
    items = data.get("profiles") if isinstance(data, dict) else None
    return [p for p in items or [] if isinstance(p, dict) and isinstance(p.get("name"), str)]


def _matches(match: dict[str, Any], agent: str, ins: dict[str, str]) -> bool:
    if not match:
        return False
    home = ins.get("home") or str(Path.home())
    for key, want in match.items():
        if not isinstance(want, str):
            return False
        if key not in _ORDER.get(agent, ()) and key not in ("agent", "fingerprint", "home"):
            # a Claude Code config dir says nothing about a Codex session's
            # account (everyone has the default one): such a rule is not this
            # agent's
            return False
        if key == "agent":
            got = agent
        elif key == "fingerprint":
            got = fingerprint(agent, ins)
        else:
            got = ins.get(key, "")
            if key.endswith(("_dir", "_home")) or key == "home":
                want = _norm(want, home)
        if got != want:
            return False
    return True


def resolve(agent: str, ins: dict[str, str],
            configured: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """The profile a session belongs to — ``{"name", "color", "env"}`` — or
    None when profiles are configured and none matches."""
    if configured is None:
        return {"name": DEFAULT, "color": None, "env": {}}
    if "account_email" not in ins:
        email = account_email(agent, ins)
        if email:
            ins = {**ins, "account_email": email}
    for p in configured:
        if _matches(p.get("match") or {}, agent, ins):
            return {"name": p["name"], "color": p.get("color"), "env": spawn_env(p),
                    "notify": p.get("notify")}
    return None


def spawn_env(profile: dict[str, Any]) -> dict[str, str]:
    """The environment a new session of this profile starts with: the
    profile's own ``env``, else what its match names (a config dir)."""
    env = profile.get("env")
    if isinstance(env, dict):
        return {str(k): os.path.expanduser(str(v)) for k, v in env.items()}
    match = profile.get("match") or {}
    out = {}
    if isinstance(match.get("claude_config_dir"), str):
        out["CLAUDE_CONFIG_DIR"] = os.path.expanduser(match["claude_config_dir"])
    if isinstance(match.get("codex_home"), str):
        out["CODEX_HOME"] = os.path.expanduser(match["codex_home"])
    if isinstance(match.get("qwen_home"), str):
        out["QWEN_HOME"] = os.path.expanduser(match["qwen_home"])
    return out


def by_name(name: str | None, configured: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if configured is None or not name or name == DEFAULT:
        return {"name": DEFAULT, "color": None, "env": {}} if configured is None or not name \
            else None
    p = next((p for p in configured if p.get("name") == name), None)
    return {"name": p["name"], "color": p.get("color"), "env": spawn_env(p)} if p else None


def notify_now(window: Any, now_minutes: int) -> bool:  # noqa: ANN401 - profile JSON
    """Whether a profile's ``"notify": "09:00-19:00"`` window is open at
    ``now_minutes`` (minutes since local midnight). No window: always. A window
    that wraps midnight ("22:00-08:00") works too; a malformed one never mutes."""
    if not isinstance(window, str) or "-" not in window:
        return True
    try:
        start, end = (int(h) * 60 + int(m) for h, m in
                      (part.strip().split(":") for part in window.split("-", 1)))
    except ValueError:
        return True
    if start == end:
        return True
    return start <= now_minutes < end if start < end else (now_minutes >= start
                                                           or now_minutes < end)
