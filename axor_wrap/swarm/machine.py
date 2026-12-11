"""A swarm host on a connected machine: the ``swarm_host`` job.

The machine's owner queues it from the console (Swarms → run on machines),
as any job: the plane offers a machine only what its owner put on it. The
job names the swarm, the keys it trusts — the operators' who sign its spec,
the client signer's who signs its orders — and, if not the repository's own
``origin``, the repository its agents work on. The machine is then one of the
swarm's hosts under its machine id, until the job is cancelled.

Its swarm key: an Ed25519 key made on this machine (``swarm-host.key`` beside
its other keys, never sent), the public half in the heartbeat
(``swarm_key``). A spec that puts the machine in a pool pins that key in
``host_keys``: what the machine's agents hand in is signed with it.

What each lane runs is the machine's own: its provider accounts (DeepSeek,
Qwen, OpenRouter, … — their keys sealed to this machine, opened in memory),
its Anthropic API key if it has one, prices from the plane's catalog
(axor_wrap.swarm.runtime).
"""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

KEY_FILE = "swarm-host.key"
STEP_S = 5.0
# how often the job says it is alive — and so how soon a stop from the
# console reaches it (the plane answers each progress with cancel_requested)
BEAT_S = 10.0


class SwarmJobError(ValueError):
    """Said to the owner as it is."""


def _key_path() -> Path:
    from axor_wrap.remote import registry

    return registry.base_dir() / KEY_FILE


def swarm_key(path: Path | None = None) -> tuple[Any, str]:  # noqa: ANN401 - a core signer
    """(signer, public key hex) of this machine's swarm key, made on first use."""
    from axor_core.federation.signing import Ed25519Signer
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    path = path or _key_path()
    if path.exists():
        raw = bytes.fromhex(path.read_text().strip())
    else:
        raw = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
            serialization.NoEncryption())
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(raw.hex())
    pub = Ed25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    return Ed25519Signer(raw), pub


def public_key() -> str:
    """For the heartbeat: "" when this install cannot hold one."""
    try:
        return swarm_key()[1]
    except (ImportError, OSError, ValueError):
        return ""


def _hex(value: Any, what: str) -> str:  # noqa: ANN401 - the job's JSON
    if not isinstance(value, str) or len(value) != 64:
        raise SwarmJobError(f"{what} is a 64-hex-character public key")
    try:
        bytes.fromhex(value)
    except ValueError:
        raise SwarmJobError(f"{what} is a 64-hex-character public key") from None
    return value.lower()


def origin_of(repo: Path) -> str:
    """The repository the swarm's agents push to: the folder's ``origin``."""
    got = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],  # noqa: S603, S607
                         capture_output=True, text=True, check=False)
    url = got.stdout.strip()
    if got.returncode != 0 or not url:
        raise SwarmJobError(f"{repo} has no git remote 'origin' — the swarm's agents push "
                            "their branches there; pick a folder that has one")
    return url


def _env_of(account: dict, agent: str, machine: str, private: Callable[[], Any]) -> dict:
    """What a session of ``account`` starts with (``accounts.spawn_env``): a
    provider account's key opened with this machine's key, in memory."""
    if account.get("provider"):
        from axor_wrap.remote import providers

        key = providers.open_key(account, machine, private())
        return providers.env_for(account, key, agent)
    from axor_wrap.remote import accounts

    return accounts.spawn_env(account, agent)


def run_swarm_host(job: dict, root: Path, *, http: Callable[[str, str, dict | None], dict],
                   machine: str, private: Callable[[], Any],
                   cancelled: Callable[[], bool], beat: Callable[[str], Any] = lambda _s: None,
                   on_note: Callable[[str], None] = lambda _l: None,
                   step_s: float = STEP_S, beat_s: float = BEAT_S,
                   now: Callable[[], float] = time.time,
                   sleep: Callable[[float], None] = time.sleep,
                   environ: Mapping[str, str] | None = None) -> dict:
    """Serve as the swarm's host until ``cancelled()``; what it did, for the
    job's result. ``beat(words)`` every ``beat_s``: the job's progress (its
    answer is how a stop arrives). ``environ``: what its agents start from —
    the worker's own, taken before any other job set its variables, since the
    host runs beside the machine's other jobs."""
    env = dict(os.environ if environ is None else environ)
    from axor_wrap.remote import providers
    from axor_wrap.swarm.hostkit import HostConfig, build_host, catalog_prices, env_salt, trust_of
    from axor_wrap.swarm.relay import Relay

    spec_in = job.get("spec") or {}
    swarm = str(spec_in.get("swarm") or "")
    if not swarm:
        raise SwarmJobError("the job names no swarm")
    federation = _hex(spec_in.get("federation"), "federation")
    operators = [_hex(k, "an operator key") for k in spec_in.get("operators") or ()]
    if not operators:
        raise SwarmJobError("the job names no operator key: nothing could check the swarm's spec")
    trust = trust_of(operators)
    relay = Relay(http, swarm)
    spec = trust.spec(relay.spec())
    if spec is None:
        raise SwarmJobError(f"swarm {swarm!r}: its spec is not signed by the operator keys "
                            "the job names")
    if machine not in spec.hosts():
        raise SwarmJobError(f"this machine ({machine}) is in none of swarm {swarm!r}'s pools")
    signer, pub = swarm_key()
    pinned = spec.host_keys.get(machine, "")
    if pinned and pinned != pub:
        raise SwarmJobError(f"swarm {swarm!r} pins another key for this machine — sign a spec "
                            "with the key its heartbeat reports")
    origin = str(spec_in.get("origin") or "") or origin_of(root)
    if origin.startswith("-") or any(c.isspace() for c in origin):
        raise SwarmJobError("origin: a repository URL or path")
    from axor_wrap.remote import registry

    cfg = HostConfig(name=machine, federation=federation,
                     dir=registry.base_dir() / "swarms" / swarm,
                     idle=int(spec_in.get("idle") or 900), origin=origin,
                     salt=env_salt(env), base_env=env)
    from axor_wrap.remote import accounts as accounts_mod

    plane = providers.PLANE
    # the machine's own sign-ins (the agents' folders, as its sessions start)
    # and its provider accounts, each key opened as its agent starts
    svc, spent = build_host(
        relay, cfg, trust, spec, key=signer, pubkey=pub, prices=catalog_prices(http),
        signins=lambda: accounts_mod.detect(env=env), accounts=plane.accounts,
        env_of=lambda a, agent: _env_of(a, agent, machine, private), refuse=plane.refuse)
    on_note(f"host of swarm {swarm} v{spec.version} as {machine} · agents push to {origin}")
    last_beat = 0.0
    try:
        while not cancelled():
            t = now()
            try:
                svc.step(int(t))
            except Exception as exc:  # noqa: BLE001 - the loop outlives a bad step
                on_note(f"step failed: {exc}")
            if t - last_beat >= beat_s:
                live = len(svc.live())
                beat(f"swarm {swarm}: {live} agent{'' if live == 1 else 's'} running here")
                last_beat = t
            sleep(step_s)
    finally:
        for agent in svc.live():
            svc._end(agent, "host job ended")
    cents = [spent.cents(a) or 0 for a in svc.agents]
    tokens = [spent.tokens(a) or 0 for a in svc.agents]
    return {"swarm": swarm, "host": machine, "agents": len(svc.agents),
            "usd_cents": sum(cents), "tokens": sum(tokens)}


__all__ = ["KEY_FILE", "SwarmJobError", "origin_of", "public_key", "run_swarm_host", "swarm_key"]
