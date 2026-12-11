"""One swarm host, put together: its meter, what it starts for each lane
(axor_wrap.swarm.runtime), its launcher and the host loop. The same for
``axor-wrap swarm host`` started by hand and for a machine's ``swarm_host``
job (axor_wrap.worker), so the two never drift apart."""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axor_wrap.swarm.relay import Relay


@dataclass
class HostConfig:
    name: str
    federation: str                     # the signer's public key (hex)
    dir: Path
    command: list[str] = field(default_factory=list)   # --run: lanes that name no agent
    meter: bool = True
    upstream: str = "https://api.anthropic.com"
    prices: dict | None = None          # the meter's own table (lanes on --run)
    anthropic_key: str = ""             # this host's Anthropic API key, if any
    openai_key: str = ""                # this host's OpenAI API key (Codex lanes), if any
    idle: int = 900
    origin: str = ""                    # the swarm's repository: each agent's ./repo
    salt: str = ""                      # AXOR_SWARM_SALT: reads hashed, shared by the client's hosts
    base_env: dict | None = None        # what agents start from (None: this process's own)


def build_host(relay: Relay, cfg: HostConfig, trust: Any, spec: Any = None, *,  # noqa: ANN401
               key: Any = None, pubkey: str = "",  # noqa: ANN401 - a core signer
               accounts: Callable[[], list[dict]] = list,
               open_key: Callable[[dict], str] | None = None,
               refuse: Callable[[dict, str], None] | None = None,
               price_of: Callable[[str, str], Any] | None = None) -> tuple[Any, Any]:
    """(HostService, its Meter or None)."""
    from axor_core.federation.signing import Ed25519Verifier

    from axor_wrap.swarm import reads as reads_mod
    from axor_wrap.swarm import sessions as sessions_mod
    from axor_wrap.swarm.launcher import ProcessLauncher
    from axor_wrap.swarm.runtime import Runtimes
    from axor_wrap.swarm.services import HostService

    book = reads_mod.ReadBook(cfg.salt.encode()) if cfg.salt and reads_mod.available() else None
    if cfg.salt and book is None:
        print("axor swarm host: AXOR_SWARM_SALT is set but axor-sentinel is not installed — "
              "reads are not reported", file=sys.stderr)
    sessions = sessions_mod.SessionBook() if sessions_mod.available() else None
    meter = None
    cfg.dir.mkdir(parents=True, exist_ok=True)
    if cfg.meter:
        from axor_wrap.swarm.meter import Meter

        # the default route (lanes on --run) forwards with the host's own key
        meter = Meter(cfg.upstream, cfg.anthropic_key, ledger=cfg.dir / "meter.json",
                      prices=cfg.prices)
    lanes = {ln.name: ln for ln in spec.lanes} if spec is not None else {}
    runtimes = Runtimes(meter=meter, price_of=price_of or (lambda _p, _m: None),
                        accounts=accounts, open_key=open_key, refuse=refuse,
                        anthropic_key=cfg.anthropic_key, openai_key=cfg.openai_key,
                        command=cfg.command,
                        focus=lambda lane: getattr(lanes.get(lane), "focus", ""),
                        origin=cfg.origin)
    launcher = ProcessLauncher(cfg.command, cfg.dir, planner=runtimes.plan, origin=cfg.origin,
                               base_env=cfg.base_env)
    svc = HostService(relay, cfg.name, Ed25519Verifier(bytes.fromhex(cfg.federation)), trust,
                      launcher, key=key, pubkey=pubkey,
                      gates=tuple(spec.gate_pool) if spec is not None else (),
                      gate_key=spec.gate_key if spec is not None else "",
                      reads=book, sessions=sessions, idle_limit=cfg.idle,
                      spend=meter.usd_cents if meter else None,
                      tokens=meter.tokens if meter else None,
                      hold=meter.hold if meter else None)
    return svc, meter


def catalog_prices(http: Callable[[str, str, dict | None], dict]) -> Callable[[str, str], Any]:
    """The plane's price catalog, read once: (provider, model) -> its row."""
    from axor_wrap.swarm.runtime import price_lookup, price_table

    try:
        table = price_table(http("GET", "/v1/models/catalog", None) or {})
    except Exception as exc:  # noqa: BLE001 - no catalog: every provider lane is refused, said so
        print(f"axor swarm host: the plane's price catalog could not be read ({exc}) — "
              "lanes on a provider will not start", file=sys.stderr)
        table = {}
    return price_lookup(table)


def trust_of(operators: list[str]) -> Any:  # noqa: ANN401 - core SwarmTrust
    """The operator keys a spec must be signed with."""
    from axor_core.federation.signing import Ed25519Verifier
    from axor_core.federation.swarm import SwarmTrust

    return SwarmTrust(operators={k.lower(): Ed25519Verifier(bytes.fromhex(k)) for k in operators},
                      verifier_for=lambda k: Ed25519Verifier(bytes.fromhex(k)))


def env_salt(environ: Mapping[str, str] | None = None) -> str:
    from axor_wrap.swarm.reads import ENV_SALT

    return (os.environ if environ is None else environ).get(ENV_SALT, "")


__all__ = ["HostConfig", "build_host", "catalog_prices", "env_salt", "trust_of"]
