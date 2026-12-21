"""Other model providers for Claude Code: DeepSeek, Kimi, Qwen, GLM, … .

Claude Code talks to any server that speaks the Anthropic Messages API; which
one is environment: ``ANTHROPIC_BASE_URL``, a key in ``ANTHROPIC_AUTH_TOKEN``
(or ``ANTHROPIC_API_KEY``) and the model per slot (``ANTHROPIC_MODEL``,
``ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL``, ``ANTHROPIC_SMALL_FAST_MODEL``).
:data:`PRESETS` is the one table of the providers whose Anthropic-compatible
endpoint documents Claude Code — base URL per region, which variable takes
the key, the default model per slot, where its model list is, its docs.

This table is the single source of truth: the heartbeat reports it
(:func:`public`) and the console offers exactly what this laptop's axor-wrap
can start — a newer plane never names a provider an older laptop cannot
spell into an environment. The model ids are defaults only: the account's
own choice, picked in the console from the list this laptop fetched from the
provider (:func:`list_models`), is what a session starts with.

An **account** of a provider is per machine: the preset, the endpoint, the
models chosen and the key — which the console's browser sealed to this
machine's host key (axor_wrap.issued, the runner-secret mechanism), so the
plane keeps only ciphertext. The key is opened here, in memory, as an agent
starts (:func:`env_for`); for a session opened in a terminal it rides there
still sealed and is opened by the process that becomes the agent
(:func:`unseal_environ`, ``axor-wrap provider-exec``) — never in a command
line, a shell's history or a file.

Qwen Code speaks the OpenAI chat API, not Anthropic's: an endpoint that also
serves an OpenAI-compatible one names it (``openai``), and an account on it
starts Qwen Code too — ``OPENAI_BASE_URL``, ``OPENAI_API_KEY`` (the same key)
and ``OPENAI_MODEL`` (the account's model). Checked against Qwen Code's own
auth page (Alibaba Model Studio) and Ollama's OpenAI-compatible API.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, MutableMapping
from typing import Any

AUTH_TOKEN, API_KEY = "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"
# slot -> the variable Claude Code reads it from
SLOTS = {"model": "ANTHROPIC_MODEL", "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
         "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL", "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
         "fast": "ANTHROPIC_SMALL_FAST_MODEL"}
# what a terminal carries to the process that becomes the agent: the key still
# sealed, and what opens it (axor_wrap.issued: bound to the machine and the name)
ENV_SEALED, ENV_NAME, ENV_MACHINE, ENV_VAR = (
    "AXOR_PROVIDER_SEALED", "AXOR_PROVIDER_ACCOUNT", "AXOR_PROVIDER_MACHINE", "AXOR_PROVIDER_VAR")
CUSTOM = "custom"
# Qwen Code (an OpenAI-compatible client): where it is pointed, the key, the model
OPENAI_URL, OPENAI_KEY, OPENAI_MODEL = "OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"
KEY_VARS = (AUTH_TOKEN, API_KEY, OPENAI_KEY)


def _p(id_: str, name: str, region: str, endpoints: list[dict[str, Any]], models: dict[str, str],
       docs: str, *, models_url: str = "", models_style: str = "openai",
       known: list[str] | None = None, auth: str = AUTH_TOKEN, env: dict[str, str] | None = None,
       key: bool = True, unverified: bool = False) -> dict[str, Any]:
    return {"id": id_, "name": name, "region": region, "endpoints": endpoints, "auth": auth,
            "models": models, "known": known or sorted(set(models.values()) - {""}),
            "models_url": models_url, "models_style": models_style, "env": env or {},
            "docs": docs, "key": key, "unverified": unverified}


def _all(model: str, haiku: str = "") -> dict[str, str]:
    return {"model": model, "opus": model, "sonnet": model, "haiku": haiku or model,
            "fast": haiku or model}


def _ep(base_url: str, label: str = "", id_: str = "default", **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": id_, "label": label, "base_url": base_url, **more}


# Checked against each vendor's own Claude Code page on 2026-12-06 (the docs
# link of each); `unverified` marks what could not be read there.
PRESETS: list[dict[str, Any]] = [
    # its one endpoint keeps data in the PRC (DeepSeek's privacy policy): a CN provider
    _p("deepseek", "DeepSeek", "cn", [_ep("https://api.deepseek.com/anthropic")],
       _all("deepseek-flash[1m]", "deepseek-flash"),
       "https://api-docs.deepseek.com/quick_start/agent_integrations/claude_code/",
       models_url="https://api.deepseek.com/models"),
    _p("kimi", "Kimi", "global", [_ep("https://api.moonshot.ai/anthropic")], _all("kimi-k3[1m]"),
       "https://platform.kimi.ai/docs/guide/claude-code-kimi",
       models_url="https://api.moonshot.ai/v1/models"),
    _p("kimi-cn", "Kimi (China)", "cn", [_ep("https://api.moonshot.cn/anthropic")],
       _all("kimi-k3[1m]"), "https://platform.kimi.com/docs/guide/claude-code-kimi",
       models_url="https://api.moonshot.cn/v1/models"),
    _p("qwen", "Qwen", "global", [
        _ep("https://dashscope-intl.aliyuncs.com/apps/anthropic", "Pay-as-you-go",
            openai="https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        _ep("https://coding-intl.dashscope.aliyuncs.com/apps/anthropic", "Coding Plan",
            "coding", models=_all("qwen3.7-plus"),
            openai="https://coding-intl.dashscope.aliyuncs.com/v1"),
        _ep("https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic", "Token Plan",
            "token", openai="https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
            models={"model": "auto", "opus": "qwen4-max", "sonnet": "qwen3.8-flash",
                             "haiku": "qwen3.6-flash", "fast": "qwen3.6-flash"})],
       _all("qwen3.7-max", "qwen3.6-flash"),
       "https://www.alibabacloud.com/help/en/model-studio/claude-code",
       known=["qwen3.7-max", "qwen3.7-plus", "qwen3.6-flash", "qwen3.8-flash", "qwen4-max", "auto"]),
    _p("qwen-cn", "Qwen (China)", "cn", [
        _ep("https://dashscope.aliyuncs.com/apps/anthropic", "Pay-as-you-go",
            openai="https://dashscope.aliyuncs.com/compatible-mode/v1"),
        _ep("https://coding.dashscope.aliyuncs.com/apps/anthropic", "Coding Plan", "coding",
            models=_all("qwen3.7-plus"), openai="https://coding.dashscope.aliyuncs.com/v1"),
        _ep("https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic", "Token Plan",
            "token", openai="https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            models={"model": "auto", "opus": "qwen4-max", "sonnet": "qwen3.8-flash",
                             "haiku": "qwen3.6-flash", "fast": "qwen3.6-flash"})],
       _all("qwen3.7-max", "qwen3.6-flash"), "https://help.aliyun.com/zh/model-studio/claude-code",
       known=["qwen3.7-max", "qwen3.7-plus", "qwen3.6-flash", "qwen3.8-flash", "qwen4-max", "auto"]),
    _p("glm", "GLM (Z.ai)", "global", [_ep("https://api.z.ai/api/anthropic")],
       _all("glm-5.4[1m]", "glm-5.3-flash[1m]"), "https://docs.z.ai/devpack/tool/claude",
       env={"API_TIMEOUT_MS": "3000000", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}),
    _p("glm-cn", "GLM (Zhipu, China)", "cn", [_ep("https://open.bigmodel.cn/api/anthropic")],
       _all("glm-5.4[1m]", "glm-5.3-flash[1m]"), "https://docs.bigmodel.cn/cn/coding-plan/tool/claude",
       env={"API_TIMEOUT_MS": "3000000", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}),
    _p("minimax", "MiniMax", "global", [_ep("https://api.minimax.io/anthropic")],
       _all("MiniMax-M4[1m]"), "https://platform.minimax.io/docs/m-plan/claude-code",
       models_url="https://api.minimax.io/anthropic/v1/models", models_style="anthropic"),
    _p("minimax-cn", "MiniMax (China)", "cn", [_ep("https://api.minimax.cn/anthropic")],
       _all("MiniMax-M4[1m]"), "https://platform.minimax.cn/docs/m-plan/claude-code.md",
       models_url="https://api.minimax.cn/anthropic/v1/models", models_style="anthropic"),
    _p("mimo", "Xiaomi MiMo", "global", [
        _ep("https://api.xiaomimimo.com/anthropic", "Pay-as-you-go"),
        _ep("https://token-plan-cn.xiaomimimo.com/anthropic", "Token Plan (China)", "token-cn")],
       _all("mimo-v2.6-pro"), "https://mimo.mi.com/docs/en-US/tokenplan/integration/claudecode",
       unverified=True),
    _p("stepfun", "StepFun", "global", [
        _ep("https://api.stepfun.ai/step_plan", "Step Plan"),
        _ep("https://api.stepfun.ai", "Pay-as-you-go", "payg")],
       _all("step-5"), "https://platform.stepfun.ai/docs/en/step-plan/integrations/claude-code",
       known=["step-5", "step-3.7-flash", "step-3.5-flash"]),
    _p("stepfun-cn", "StepFun (China)", "cn", [_ep("https://api.stepfun.com/step_plan", "Step Plan")],
       _all("step-5"), "https://platform.stepfun.com/docs/zh/step-plan/integrations/claude-code",
       known=["step-5", "step-3.7-flash", "step-3.5-flash"]),
    _p("openrouter", "OpenRouter", "global", [_ep("https://openrouter.ai/api")],
       {"model": "~anthropic/claude-sonnet-latest[1m]",
        "opus": "~anthropic/claude-opus-latest[1m]",
        "sonnet": "~anthropic/claude-sonnet-latest[1m]",
        "haiku": "~anthropic/claude-haiku-latest", "fast": "~anthropic/claude-haiku-latest"},
       "https://openrouter.ai/docs/guides/guides/claude-code-integration",
       models_url="https://openrouter.ai/api/v1/models"),
    # local: no key — Ollama's docs set the token to "ollama" ("required but ignored")
    _p("ollama", "Ollama", "local", [_ep("http://localhost:11434", "This machine",
                                         openai="http://localhost:11434/v1")],
       _all(""), "https://docs.ollama.com/integrations/claude-code",
       models_url="http://localhost:11434/v1/models", key=False),
    _p(CUSTOM, "Custom (Anthropic-compatible)", "global", [], _all(""), "", known=[]),
]
_BY_ID = {p["id"]: p for p in PRESETS}
LOCAL_TOKEN = "ollama"


def preset(preset_id: str) -> dict[str, Any] | None:
    return _BY_ID.get(preset_id)


def public() -> list[dict[str, Any]]:
    """The table as the heartbeat reports it (the console's provider list)."""
    return [{k: p[k] for k in ("id", "name", "region", "auth", "models", "known", "docs", "key",
                               "unverified")}
            | {"endpoints": [{k: e[k] for k in ("id", "label", "base_url")} | (
                {"models": e["models"]} if e.get("models") else {}) | (
                {"openai_base_url": e["openai"]} if e.get("openai") else {})
                for e in p["endpoints"]],
               "lists_models": bool(p["models_url"]) or p["id"] == CUSTOM}
            for p in PRESETS]


def endpoint(p: dict[str, Any], endpoint_id: str = "") -> dict[str, Any] | None:
    return next((e for e in p["endpoints"] if e["id"] == (endpoint_id or "default")),
                p["endpoints"][0] if p["endpoints"] and not endpoint_id else None)


def base_url(account: dict[str, Any]) -> str:
    """Where an account's sessions go: its endpoint's, or a custom one's own."""
    p = preset(str(account.get("provider") or ""))
    if p is None:
        return ""
    if p["id"] == CUSTOM:
        return str(account.get("base_url") or "").rstrip("/")
    e = endpoint(p, str(account.get("endpoint") or ""))
    return e["base_url"] if e else ""


def openai_url(account: dict[str, Any]) -> str:
    """Where an account's Qwen Code sessions go: its endpoint's
    OpenAI-compatible address; "" when it has none (Claude Code only)."""
    p = preset(str(account.get("provider") or ""))
    e = endpoint(p, str(account.get("endpoint") or "")) if p is not None else None
    return str((e or {}).get("openai") or "")


def agents_of(account: dict[str, Any]) -> list[str]:
    """The agents an account of a provider starts: Claude Code always, Qwen
    Code too where its endpoint speaks OpenAI's API."""
    return ["claude-code", "qwen-code"] if openai_url(account) else ["claude-code"]


def _is(e: dict[str, Any], want: str) -> bool:
    return want in (e["base_url"].lower(), str(e.get("openai") or "").lower())


def name_of(base: str) -> str:
    """The preset a base URL is — its Anthropic-compatible one or its
    OpenAI-compatible one (its display name), "" for none of them."""
    want = (base or "").rstrip("/").lower()
    if not want:
        return ""
    for p in PRESETS:
        if any(_is(e, want) for e in p["endpoints"]):
            return p["name"]
    return ""


def id_of(base: str) -> str:
    want = (base or "").rstrip("/").lower()
    return next((p["id"] for p in PRESETS
                 if want and any(_is(e, want) for e in p["endpoints"])), "")


def key_var(account: dict[str, Any], agent: str = "claude-code") -> str:
    """The variable an account's key goes in for ``agent``."""
    return OPENAI_KEY if agent == "qwen-code" else preset(account["provider"])["auth"]


# Claude Code's own backend: a provider like the others for the team's policy
# (it may be turned off too) and for prices (the plane's catalog)
ANTHROPIC = "anthropic"
_ANTHROPIC_HOSTS = ("api.anthropic.com",)
REGION_WORDS = {"cn": "China (CN)", "global": "global", "local": "local"}


QWEN = "qwen"


def of_base(base: str, agent: str = "claude-code") -> tuple[str, str]:
    """``(provider id, region)`` of a Claude Code whose ``ANTHROPIC_BASE_URL``
    is ``base``: Anthropic's own when unset, a preset's when it is one of
    theirs, else ``custom`` — ``local`` on this machine, region unknown ("")
    anywhere else (an address says nothing of where its data goes). For Qwen
    Code (``agent``) ``base`` is its ``OPENAI_BASE_URL``: a preset's
    OpenAI-compatible endpoint is that preset's; unset is Qwen's own sign-in."""
    from urllib.parse import urlsplit

    url = (base or "").strip().rstrip("/")
    if not url:
        return (QWEN, _BY_ID[QWEN]["region"]) if agent == "qwen-code" else (ANTHROPIC, "global")
    host = (urlsplit(url).hostname or "").lower()
    if host in _ANTHROPIC_HOSTS and agent != "qwen-code":
        return ANTHROPIC, "global"
    found = id_of(url)
    if found:
        return found, _BY_ID[found]["region"]
    return CUSTOM, "local" if host in ("localhost", "127.0.0.1", "::1") else ""


def of_env(env: dict, agent: str) -> tuple[str, str] | None:
    """The provider and region an agent started with ``env`` talks to; None
    for Codex (not a provider here)."""
    if agent == "claude-code":
        return of_base(str(env.get("ANTHROPIC_BASE_URL") or ""))
    if agent == "qwen-code":
        return of_base(str(env.get(OPENAI_URL) or ""), agent)
    return None


def of_account(account: dict[str, Any], agent: str = "") -> tuple[str, str] | None:
    """The provider and region an account's sessions talk to (as ``agent``,
    else the account's own); None for Codex (not a provider here)."""
    agent = agent or str(account.get("agent") or "")
    if account.get("provider"):
        p = preset(str(account["provider"]))
        if p is None:
            return str(account["provider"]), ""
        if p["id"] == CUSTOM:
            return of_base(openai_url(account) if agent == "qwen-code" else base_url(account),
                           agent)
        return p["id"], p["region"]
    if agent == "qwen-code":
        return of_base("", agent)
    return (ANTHROPIC, "global") if agent == "claude-code" else None


def provider_name(provider_id: str) -> str:
    if provider_id == ANTHROPIC:
        return "Anthropic"
    p = preset(provider_id)
    return p["name"] if p else provider_id


def refusal(policy: dict | None, provider_id: str, region: str) -> str | None:
    """Why the team's policy refuses an agent on this provider, in words;
    None when it allows it — everything is, until an admin turns it off
    (``providers``: ``{"off": [ids], "regions_off": [regions]}``)."""
    rule = policy.get("providers") if isinstance(policy, dict) else None
    if not isinstance(rule, dict) or not provider_id:
        return None
    off = {str(x) for x in rule.get("off") or [] if isinstance(x, str)}
    regions = {str(x) for x in rule.get("regions_off") or [] if isinstance(x, str)}
    name = provider_name(provider_id)
    if provider_id in off:
        return f"{name} is turned off by your team's policy"
    if region and region in regions:
        return (f"{name} is a {REGION_WORDS.get(region, region)} provider, and those are "
                "turned off by your team's policy")
    return None


def env_for(account: dict[str, Any], key: str | None,
            agent: str = "claude-code") -> dict[str, str]:
    """The environment Claude Code starts with for this account: the base
    URL, the models, the preset's own variables, the key in the variable the
    preset reads (``key`` None: left out — a terminal's launch, which opens it
    itself) and the other key variable empty, so a key in the person's shell
    never goes to another provider. For Qwen Code (``agent``): the
    endpoint's OpenAI-compatible address, the model, the key in
    ``OPENAI_API_KEY``."""
    p = preset(str(account.get("provider") or ""))
    if p is None:
        raise ValueError(f"no provider {account.get('provider')!r} in this axor-wrap — update it")
    url = base_url(account)
    if not url:
        raise ValueError(f"the {p['name']} account has no address — add it again")
    models = {**p["models"], **(endpoint(p, str(account.get("endpoint") or "")) or {}).get(
        "models", {}), **{k: v for k, v in (account.get("models") or {}).items() if v}}
    if agent == "qwen-code":
        openai = openai_url(account)
        if not openai:
            raise ValueError(f"the {p['name']} account has no OpenAI-compatible address: "
                             "Qwen Code cannot use it")
        env = {OPENAI_URL: openai}
        if models.get("model"):
            env[OPENAI_MODEL] = str(models["model"])
        if key is not None:
            env[OPENAI_KEY] = key or (LOCAL_TOKEN if not p["key"] else "")
        return env
    env = dict(p["env"])
    env["ANTHROPIC_BASE_URL"] = url
    for slot, var in SLOTS.items():
        if models.get(slot):
            env[var] = str(models[slot])
    auth = p["auth"]
    env[API_KEY if auth == AUTH_TOKEN else AUTH_TOKEN] = ""
    if key is not None:
        env[auth] = key or (LOCAL_TOKEN if not p["key"] else "")
    return env


def label(account: dict[str, Any]) -> str:
    """"Kimi · kimi-k3[1m]": the provider and the model its sessions start with."""
    p = preset(str(account.get("provider") or ""))
    model = (account.get("models") or {}).get("model") or (p or {}).get("models", {}).get("model")
    name = p["name"] if p else str(account.get("provider") or "")
    return f"{name} · {model}" if model else name


# ── on the laptop: what the console asks of a new account ───────────────────

Get = Callable[[str, dict[str, str]], Any]


def _get(url: str, headers: dict[str, str]) -> Any:  # noqa: ANN401 - JSON
    req = urllib.request.Request(url, headers={**headers, "User-Agent": "axor-wrap"})
    with urllib.request.urlopen(req, timeout=15) as resp:   # noqa: S310 - a preset's https URL
        return json.loads(resp.read(2_000_000).decode("utf-8"))


def models_url(account: dict[str, Any]) -> tuple[str, str]:
    """Where an account's model list is and its style ("openai" or
    "anthropic"); ("", "") when its provider has none."""
    p = preset(str(account.get("provider") or ""))
    if p is None:
        return "", ""
    if p["id"] == CUSTOM:
        url = base_url(account)
        return (f"{url}/v1/models", "anthropic") if url else ("", "")
    return p["models_url"], p["models_style"]


def list_models(account: dict[str, Any], key: str, get: Get = _get) -> tuple[list[str], str]:
    """The model ids the provider offers this key, and where they came from:
    ``"provider"`` (its /models answered) or ``"preset"`` (it has none, or it
    did not answer: the preset's own list). Never raises."""
    p = preset(str(account.get("provider") or "")) or {"known": []}
    url, style = models_url(account)
    if url:
        headers = {"Authorization": f"Bearer {key}"} if style == "openai" else \
            {"x-api-key": key, "Authorization": f"Bearer {key}", "anthropic-version": "2023-06-01"}
        try:
            data = get(url, headers)
            items = data.get("data") if isinstance(data, dict) else None
            ids = sorted({str(m["id"]) for m in items or [] if isinstance(m, dict)
                          and isinstance(m.get("id"), str) and 0 < len(m["id"]) <= 128})
            if ids:
                return ids[:500], "provider"
        except (OSError, ValueError, urllib.error.URLError):
            pass
    return list(p["known"]), "preset"


# ── opening a key ────────────────────────────────────────────────────────────

def open_key(account: dict[str, Any], machine: str, private: Any = None) -> str:  # noqa: ANN401
    """The account's key, opened with this machine's host key, in memory."""
    from axor_wrap import issued

    if private is None:
        from axor_wrap.remote.devices import HostKey

        private = HostKey().private()
    return issued.open_sealed(private, machine, str(account["id"]), str(account.get("sealed") or ""))


def launch_env(account: dict[str, Any], machine: str,
               agent: str = "claude-code") -> dict[str, str]:
    """What a terminal carries for a session of this account: everything but
    the key, which goes still sealed (:func:`unseal_environ` opens it in the
    process that becomes the agent)."""
    env = env_for(account, None, agent)
    env.update({ENV_SEALED: str(account.get("sealed") or ""), ENV_NAME: str(account["id"]),
                ENV_MACHINE: machine, ENV_VAR: key_var(account, agent)})
    return env


def unseal_environ(environ: MutableMapping[str, str], private: Any = None) -> None:  # noqa: ANN401
    """Open a sealed key carried in ``environ`` into the variable it goes in;
    the sealed value and its companions leave, an empty other-key variable
    is unset, and the key is named as issued (axor_wrap.issued: redacted from
    whatever the hooks send). Nothing to do when nothing is sealed."""
    from axor_wrap import issued

    sealed = environ.pop(ENV_SEALED, "")
    name, machine = environ.pop(ENV_NAME, ""), environ.pop(ENV_MACHINE, "")
    var = environ.pop(ENV_VAR, "")
    if not sealed:
        return
    if var not in KEY_VARS:
        raise issued.IssuedError("the provider account names no key variable this axor-wrap knows")
    if private is None:
        from axor_wrap.remote.devices import HostKey

        private = HostKey().private()
    try:
        environ[var] = issued.open_sealed(private, machine, name, sealed)
    except issued.IssuedError:
        raise issued.IssuedError("it was sealed to another key than this machine's — add the "
                                 "account again in the console (Settings → machines)") from None
    for other in (AUTH_TOKEN, API_KEY):
        if other != var and environ.get(other) == "":
            del environ[other]
    named = [n for n in environ.get(issued.ENV_ISSUED, "").split(",") if n]
    environ[issued.ENV_ISSUED] = ",".join(sorted({*named, var}))


# ── the accounts the plane holds for this machine ───────────────────────────

POLICY_TTL = 30.0


class ProviderRefused(ValueError):
    """The team's policy turned this provider off."""


class Accounts:
    """This machine's provider accounts, as the plane holds them (sealed),
    fetched again when the heartbeat's answer says they changed
    (``provider_rev``); an account waiting for its model list is answered
    from here: the key opened in memory, the provider asked, the list sent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.http: Callable[[str, str, dict | None], dict] | None = None
        self.machine = ""
        self.private: Callable[[], Any] | None = None
        self.rev: str | None = None
        self.items: list[dict[str, Any]] = []
        self.get: Get = _get
        self._asked: set[tuple[str, str]] = set()
        # the team's coding policy (its `providers` rule), asked of the plane
        # at most every POLICY_TTL seconds; an outage keeps the last answer
        self._policy: tuple[float, dict | None] = (0.0, None)
        self._policy_seq = 0

    def configure(self, http: Callable[[str, str, dict | None], dict], machine: str,
                  private: Callable[[], Any]) -> None:
        with self._lock:
            self.http, self.machine, self.private = http, machine, private

    def policy(self) -> dict | None:
        """The team's coding policy as this machine takes it: with an org root
        pinned, or operator keys, a provider turned back on only from a signed
        policy (axor_wrap.agents.signed, .operator_keys)."""
        import time

        fetched, policy = self._policy
        if self.http is None or time.time() - fetched < POLICY_TTL:
            return policy
        try:
            answer = self.http("GET", "/v1/coding/policy", None)
        except Exception:  # noqa: BLE001 - an outage keeps the last answer
            answer = None
        if isinstance(answer, dict):
            from axor_wrap.agents import operator_keys as operators
            from axor_wrap.agents.signed import (
                OrgTrust,
                org_root,
                policy_namespace,
                trusted_policy,
            )

            pinned = org_root()
            policy = answer
            if pinned:
                policy, _ = trusted_policy(
                    OrgTrust(pinned, policy_namespace=policy_namespace()), answer)
            elif keys := operators.operator_keys():
                policy, self._policy_seq, _ = operators.trusted_policy(keys, answer, self._policy_seq)
        self._policy = (time.time(), policy)
        return policy

    def refuse(self, account: dict[str, Any], agent: str = "") -> None:
        """Raise when the team's policy refuses the provider an account's
        sessions would talk to: nothing starts on it, said in words."""
        found = of_account(account, agent)
        if found is None:
            return
        why = refusal(self.policy(), *found)
        if why:
            raise ProviderRefused(f"{why} — pick another account")

    def accounts(self) -> list[dict[str, Any]]:
        """As agent accounts (axor_wrap.remote.accounts): ready ones only."""
        with self._lock:
            return [a for a in self.items if a.get("state") == "ready"]

    def on_heartbeat(self, answer: Any) -> None:  # noqa: ANN401 - the plane's JSON
        rev = answer.get("provider_rev") if isinstance(answer, dict) else None
        if not isinstance(rev, str) or rev == self.rev or self.http is None:
            return
        try:
            got = self.http("GET", f"/v1/machines/{self.machine}/provider-accounts", None)
        except Exception:  # noqa: BLE001 - kept as they were; asked again next beat
            return
        items = [a for a in (got or {}).get("accounts") or [] if isinstance(a, dict)
                 and isinstance(a.get("id"), str) and preset(str(a.get("provider") or ""))]
        with self._lock:
            self.items, self.rev = [{**a, "agent": "claude-code", "agents": agents_of(a),
                                     "standard": False,
                                     "name": str(a.get("name") or label(a))} for a in items], rev
        for a in items:
            if a.get("state") == "listing" and (a["id"], str(a.get("sealed"))) not in self._asked:
                self._asked.add((a["id"], str(a.get("sealed"))))
                threading.Thread(target=self.answer_models, args=(a,), daemon=True,
                                 name="axor-provider-models").start()

    def answer_models(self, account: dict[str, Any]) -> None:
        """Open the key, ask the provider for its models, tell the plane."""
        from axor_wrap import issued

        body: dict[str, Any]
        try:
            key = open_key(account, self.machine, self.private() if self.private else None)
            ids, source = list_models(account, key, self.get)
            del key
            body = {"models": ids, "source": source}
        except issued.IssuedError:
            body = {"models": [], "source": "preset",
                    "error": "the key was sealed to another key than this machine's — "
                             "add the account again"}
        except Exception as exc:  # noqa: BLE001 - said to the console, never the key
            body = {"models": [], "source": "preset", "error": type(exc).__name__}
        if self.http is not None:
            try:
                self.http("POST", f"/v1/machines/{self.machine}/provider-accounts/"
                                  f"{account['id']}/models", body)
            except Exception:  # noqa: BLE001 - asked again when the account changes
                self._asked.discard((account["id"], str(account.get("sealed"))))


PLANE = Accounts()
