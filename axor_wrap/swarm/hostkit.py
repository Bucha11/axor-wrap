"""One swarm host, put together: what it starts for each lane on the
machine's accounts (axor_wrap.swarm.runtime), what each agent spent
(axor_wrap.swarm.spend), its launcher and the host loop. The same for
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
    idle: int = 900
    origin: str = ""                    # the swarm's repository: each agent's ./repo
    salt: str = ""                      # AXOR_SWARM_SALT: reads hashed, shared by the client's hosts
    base_env: dict | None = None        # what agents start from (None: this process's own)


def build_host(relay: Relay, cfg: HostConfig, trust: Any, spec: Any = None, *,  # noqa: ANN401
               key: Any = None, pubkey: str = "",  # noqa: ANN401 - a core signer
               prices: Any = None,  # noqa: ANN401 - spend.Prices
               signins: Callable[[], list[dict]] = list,
               accounts: Callable[[], list[dict]] = list,
               env_of: Callable[[dict, str], dict] | None = None,
               refuse: Callable[[dict, str], None] | None = None) -> tuple[Any, Any]:
    """(HostService, its SpendBook)."""
    from axor_core.federation.signing import Ed25519Verifier

    from axor_wrap.swarm import reads as reads_mod
    from axor_wrap.swarm import sessions as sessions_mod
    from axor_wrap.swarm.launcher import ProcessLauncher
    from axor_wrap.swarm.runtime import Runtimes
    from axor_wrap.swarm.services import HostService
    from axor_wrap.swarm.spend import Prices, SpendBook

    book = reads_mod.ReadBook(cfg.salt.encode()) if cfg.salt and reads_mod.available() else None
    if cfg.salt and book is None:
        print("axor swarm host: AXOR_SWARM_SALT is set but axor-sentinel is not installed — "
              "reads are not reported", file=sys.stderr)
    sessions = sessions_mod.SessionBook() if sessions_mod.available() else None
    cfg.dir.mkdir(parents=True, exist_ok=True)
    prices = prices if prices is not None else Prices({})
    spent = SpendBook(prices)
    lanes = {ln.name: ln for ln in spec.lanes} if spec is not None else {}
    runtimes = Runtimes(prices=prices, signins=signins, accounts=accounts, env_of=env_of,
                        refuse=refuse, command=cfg.command,
                        focus=lambda lane: getattr(lanes.get(lane), "focus", ""),
                        origin=cfg.origin)

    def planner(agent: str, labels: dict) -> Any:  # noqa: ANN401 - runtime.Plan
        plan = runtimes.plan(agent, labels)
        if plan.agent:
            spent.track(agent, launcher.workdir(agent), plan.agent, plan.provider, plan.model)
        return plan

    launcher = ProcessLauncher(cfg.command, cfg.dir, planner=planner, origin=cfg.origin,
                               base_env=cfg.base_env)
    svc = HostService(relay, cfg.name, Ed25519Verifier(bytes.fromhex(cfg.federation)), trust,
                      launcher, key=key, pubkey=pubkey,
                      gates=tuple(spec.gate_pool) if spec is not None else (),
                      gate_key=spec.gate_key if spec is not None else "",
                      reads=book, sessions=sessions, idle_limit=cfg.idle,
                      spend=spent.cents, tokens=spent.tokens)
    return svc, spent


def catalog_prices(http: Callable[[str, str, dict | None], dict]) -> Any:  # noqa: ANN401
    """The plane's price catalog, read once, as spend.Prices."""
    from axor_wrap.swarm.runtime import price_table
    from axor_wrap.swarm.spend import Prices

    try:
        table = price_table(http("GET", "/v1/models/catalog", None) or {})
    except Exception as exc:  # noqa: BLE001 - no catalog: every lane is refused, said so
        print(f"axor swarm host: the plane's price catalog could not be read ({exc}) — "
              "no agent can start: the swarm's budget could not count it", file=sys.stderr)
        table = {}
    return Prices(table)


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
