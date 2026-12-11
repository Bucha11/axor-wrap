"""``axor-wrap swarm …`` — the client's side of a mass swarm.

  keygen    a key pair (operator, federation or gate runner)
  sign      sign a spec or a command with an operator key
  launch    put a signed spec on the plane (a new swarm, or a new version)
  command   send a signed narrowing command
  signer    the client's signer, next to the federation key
  host      run agents on this machine for the swarm
  gate      the merge gate, on a gate_pool machine with its own key
  controller  the reconcile loop (hosted by us; runnable anywhere for a trial)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ACTIONS = ("keygen", "sign", "launch", "command", "signer", "host", "gate", "controller")


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("swarm", help="a mass swarm: keys, signed spec, signer, hosts")
    p.add_argument("action", choices=ACTIONS)
    p.add_argument("file", type=Path, nargs="?", help="sign/launch/command: the document")
    p.add_argument("--swarm", help="the swarm's id (default: the document's)")
    p.add_argument("--key", type=Path, help="a private key file (keygen writes one)")
    p.add_argument("--out", type=Path, help="keygen: where to write the private key")
    p.add_argument("--as", dest="kind", choices=["spec", "command", "gate"], default="spec")
    p.add_argument("--operator", action="append", default=[],
                   help="a pinned operator public key (hex); repeat for several")
    p.add_argument("--federation", help="host: the federation public key (hex)")
    p.add_argument("--spec", type=Path,
                   help="signer/gate/host: the operator-signed spec, pinned locally")
    p.add_argument("--name", help="host: this machine's name in the spec's pools")
    p.add_argument("--dir", type=Path, default=Path.cwd() / ".axor-swarm")
    p.add_argument("--period", type=float, default=10.0)
    p.add_argument("--upstream", default="https://api.anthropic.com",
                   help="host: the provider its spend meter forwards agents' calls to")
    p.add_argument("--prices", type=Path,
                   help="host: the meter's price table, {model: [in, out, cache write, "
                        "cache read]} in USD per 1M tokens (default: list prices)")
    p.add_argument("--no-meter", action="store_true",
                   help="host: run without the spend meter — the spec's usd limits are "
                        "then not enforced for this host's agents")
    p.add_argument("--idle", type=int, default=900,
                   help="host: stop an agent that wrote nothing for this many seconds (0: off)")
    g = p.add_argument_group("gate")
    g.add_argument("--repo", help="the remote agents push their branches to")
    g.add_argument("--tests", help="the test command (exit 0: pass)")
    g.add_argument("--deck", help="the deck command (last stdout line: an integer score)")
    g.add_argument("--invariant", action="append", default=[], help="an invariant command")
    g.add_argument("--post-merge", dest="post_merge", help="run on main after each merge")
    g.add_argument("--held-out", dest="held_out", help="milestones; lives only on this machine")
    p.add_argument("--run", dest="agent_command", default="",
                   help="host: the agent command line ({agent}, {lane}, {template} filled in)")


def _load(path: Path) -> dict:
    text = path.read_text()
    if path.suffix in (".yaml", ".yml"):
        import yaml

        return yaml.safe_load(text)
    return json.loads(text)


def _signer(path: Path):  # noqa: ANN202 - a core signer
    from axor_core.federation.signing import Ed25519Signer

    return Ed25519Signer(bytes.fromhex(path.read_text().strip()))


def _trust(operators: list[str]):  # noqa: ANN202
    from axor_core.federation.signing import Ed25519Verifier
    from axor_core.federation.swarm import SwarmTrust

    return SwarmTrust(operators={k.lower(): Ed25519Verifier(bytes.fromhex(k)) for k in operators},
                      verifier_for=lambda k: Ed25519Verifier(bytes.fromhex(k)))


def _pub(path: Path) -> str:
    from axor_core.federation.signing import _ed25519

    ed = _ed25519()
    priv = ed.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(path.read_text().strip()))
    from cryptography.hazmat.primitives import serialization

    return priv.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw).hex()


def _relay(swarm: str):  # noqa: ANN202
    from axor_wrap import connection
    from axor_wrap.swarm.relay import Relay
    from axor_wrap.worker import http_client

    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        raise SystemExit("not connected — run `axor-wrap connect <plane-url> --key <key>` first")
    return Relay(http_client(url, key), swarm)


def main(args: argparse.Namespace) -> int:  # noqa: PLR0911, PLR0912 - one branch per action
    from axor_core.federation.swarm import GATE_TAG, SPEC_TAG, SWARM_COMMAND_TAG, sign

    if args.action == "keygen":
        from axor_core.federation.signing import generate_ed25519_keypair

        if args.out is None:
            print("error: --out <file> for the private key", file=sys.stderr)
            return 2
        priv, pub = generate_ed25519_keypair()
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(priv.hex() + "\n")
        print(pub.hex())
        return 0
    if args.action == "sign":
        if args.file is None or args.key is None:
            print("error: sign <file> --key <private key>", file=sys.stderr)
            return 2
        tag = {"spec": SPEC_TAG, "command": SWARM_COMMAND_TAG, "gate": GATE_TAG}[args.kind]
        doc = _load(args.file)
        if args.kind == "spec":
            from axor_core.kernel.swarm import SpecError, parse_spec

            try:
                parse_spec(doc)
            except SpecError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        print(json.dumps(sign(_signer(args.key), tag, doc, _pub(args.key)), indent=2))
        return 0
    if args.action in ("launch", "command"):
        signed = _load(args.file)
        swarm = args.swarm or signed["doc"].get("swarm")
        if not swarm:
            print("error: --swarm <id>", file=sys.stderr)
            return 2
        relay = _relay(swarm)
        tail = "spec" if args.action == "launch" else "commands"
        print(json.dumps(relay.http("POST", f"/v1/swarms/{swarm}/{tail}", signed)))
        return 0
    if not args.operator:
        print("error: --operator <public key> (the operator keys you trust)", file=sys.stderr)
        return 2
    trust = _trust(args.operator)
    from axor_wrap.swarm.services import ControllerService, HostService, SignerService, run

    if args.action == "controller":
        import time

        svc = ControllerService(_relay(args.swarm), trust, started=int(time.time()))
        run(svc.step, args.period)
    elif args.action == "signer":
        signed = _load(args.spec)
        svc = SignerService(_relay(args.swarm or signed["doc"]["swarm"]), _signer(args.key),
                            _pub(args.key), trust, signed)
        run(svc.step, args.period)
    elif args.action == "gate":
        from axor_core.federation.signing import Ed25519Verifier

        from axor_wrap.swarm.gate import GateConfig, GateRunner

        if not (args.name and args.federation and args.key and args.repo and args.tests
                and args.deck and (args.spec or args.swarm)):
            print("error: gate --name <gate host> --key <gate key> --federation <pub> "
                  "--swarm <id> | --spec <signed spec> --repo <remote> --tests '<cmd>' "
                  "--deck '<cmd>'", file=sys.stderr)
            return 2
        # without --spec the gate checks main for the pre-launch check and takes
        # the spec from the plane once an operator launches it
        spec = None
        if args.spec:
            spec = trust.spec(_load(args.spec))
            if spec is None:
                print("error: the spec is not signed by an --operator key", file=sys.stderr)
                return 2
        gate = GateRunner(_relay(args.swarm or spec.swarm), args.name, _signer(args.key),
                          _pub(args.key), Ed25519Verifier(bytes.fromhex(args.federation)), trust,
                          spec,
                          GateConfig(repo=args.repo, work=args.dir / "gate", tests=args.tests,
                                     deck=args.deck, invariants=args.invariant,
                                     post_merge=args.post_merge, held_out=args.held_out))
        gate.start()
        run(lambda _now: gate.step(), args.period)
    elif args.action == "host":
        from axor_core.federation.signing import Ed25519Verifier

        from axor_wrap.swarm.launcher import ProcessLauncher

        import shlex

        command = shlex.split(args.agent_command)
        if not (args.name and args.federation and command):
            print("error: host --name <host> --federation <pub> --run '<agent command>'",
                  file=sys.stderr)
            return 2
        # with its key (pinned in the spec's host_keys) the host signs what its
        # agents announce — PRs and reviews — and sends it to the spec's gates
        gates: tuple[str, ...] = ()
        gate_key = ""
        swarm = args.swarm
        if args.spec:
            spec = trust.spec(_load(args.spec))
            if spec is None:
                print("error: the spec is not signed by an --operator key", file=sys.stderr)
                return 2
            gates, gate_key = tuple(spec.gate_pool), spec.gate_key
            swarm = swarm or spec.swarm
        if not swarm:
            print("error: host --swarm <id> or --spec <signed spec>", file=sys.stderr)
            return 2
        # what agents read, hashed with a salt the client's hosts share
        # (AXOR_SWARM_SALT, never on the plane), resource ids by axor-sentinel
        from axor_wrap.swarm import reads as reads_mod

        salt = os.environ.get(reads_mod.ENV_SALT, "")
        book = reads_mod.ReadBook(salt.encode()) if salt and reads_mod.available() else None
        if salt and book is None:
            print("axor swarm host: AXOR_SWARM_SALT is set but axor-sentinel is not "
                  "installed — reads are not reported", file=sys.stderr)
        from axor_wrap.swarm import sessions as sessions_mod

        # sentinel's exfiltration predicates over its agents' sessions, here
        sessions = sessions_mod.SessionBook() if sessions_mod.available() else None
        # spend: the host holds the provider key, its agents call through its meter
        meter = None
        if not args.no_meter:
            from axor_wrap.swarm.meter import Meter, load_prices

            api_key = os.environ.get("ANTHROPIC_API_KEY", "")
            if not api_key:
                print("error: the spend meter needs the provider key in ANTHROPIC_API_KEY "
                      "on the host (or --no-meter, and the spec's usd limits are not "
                      "enforced)", file=sys.stderr)
                return 2
            args.dir.mkdir(parents=True, exist_ok=True)
            meter = Meter(args.upstream, api_key, ledger=args.dir / "meter.json",
                          prices=load_prices(args.prices) if args.prices else None)
        else:
            print("axor swarm host: --no-meter — spend is not metered here",
                  file=sys.stderr)
        svc = HostService(_relay(swarm), args.name,
                          Ed25519Verifier(bytes.fromhex(args.federation)), trust,
                          ProcessLauncher(command, args.dir,
                                          env_for=meter.env if meter else None),
                          key=_signer(args.key) if args.key else None,
                          pubkey=_pub(args.key) if args.key else "", gates=gates,
                          gate_key=gate_key, reads=book, sessions=sessions,
                          idle_limit=args.idle,
                          spend=meter.usd_cents if meter else None,
                          tokens=meter.tokens if meter else None,
                          hold=meter.hold if meter else None)
        run(svc.step, args.period)
    return 0


__all__ = ["add_parser", "main"]
