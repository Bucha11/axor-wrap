"""axor-wrap CLI.

    axor-wrap scan <path>                     table of detected tools + effect guesses
    axor-wrap manifest <path> -o <dir>        one manifest per tool + wrap.json sidecar
    axor-wrap config <manifests-dir>          governance YAML to stdout
    axor-wrap connect-lab --base-url ... --runtime-label ...  register a Lab runtime

Exit codes: 0 ok; 2 nothing found / bad input.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from axor_wrap import __version__
from axor_wrap.compile import governance_yaml
from axor_wrap.connect import LabRuntimeConnector
from axor_wrap.detect import DetectedTool, scan_project
from axor_wrap.errors import ConnectorError, ManifestValidationError
from axor_wrap.manifest import SCHEMA_VERSION, build_manifest, ensure_valid
from axor_wrap.roles import EffectGuess, infer_effect

EXIT_OK = 0
EXIT_EMPTY = 2
AGENT_CHOICES = ("claude-code", "codex", "qwen-code")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        from axor_wrap.windows import IS_WINDOWS

        # Windows: this launcher copied to ~/.axor/bin as claude.exe / codex.exe /
        # qwen.exe is the shim (axor_wrap.remote.shim) — its arguments are the agent's
        name = Path(sys.argv[0]).name.lower().removesuffix(".exe") if sys.argv else ""
        if IS_WINDOWS and name in ("claude", "codex", "qwen"):
            from axor_wrap.remote import shim

            return shim.run(name, sys.argv[1:])
    parser = _build_parser()
    args = parser.parse_args(argv)
    handler = {
        "scan": _cmd_scan,
        "manifest": _cmd_manifest,
        "config": _cmd_config,
        "connect-lab": _cmd_connect_lab,
        "hook": _cmd_hook,
        "agents": _cmd_agents,
        "tree": _cmd_tree,
        "skill": _cmd_skill,
        "connect": _cmd_connect,
        "disconnect": _cmd_disconnect,
        "worker": _cmd_worker,
        "daemon": _cmd_daemon,
        "service": _cmd_service,
        "host": _cmd_host,
        "session": _cmd_session,
        "provider-exec": _cmd_provider_exec,
        "mcp-gate": _cmd_mcp_gate,
        "keys": _cmd_keys,
        "swarm": _cmd_swarm,
        "program": _cmd_program,
        "neighbour": _cmd_neighbour,
        "work": _cmd_work,
        "tools": _cmd_tools,
    }[args.command]
    return handler(args)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="axor-wrap",
        description="Wrap engine: scan agent code, emit tool manifests, compile governance",
    )
    parser.add_argument("--version", action="version", version=f"axor-wrap {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="detect tools in a project")
    p_scan.add_argument("path", type=Path)

    p_manifest = sub.add_parser("manifest", help="write tool-manifest/v1 files + wrap.json")
    p_manifest.add_argument("path", type=Path)
    p_manifest.add_argument("-o", "--out", type=Path, required=True, metavar="DIR")

    p_config = sub.add_parser("config", help="print governance YAML for a manifests dir")
    p_config.add_argument("manifests_dir", type=Path)

    p_lab = sub.add_parser("connect-lab", help="register this runtime with an axor-lab server")
    p_lab.add_argument("--base-url", required=True)
    # a display name for the connection; Lab does not call any model. `--model`
    # is kept as a deprecated alias for older scripts.
    p_lab.add_argument("--runtime-label", "--model", dest="runtime_label", required=True)
    p_lab.add_argument("--agent-ref", default=None)
    p_lab.add_argument("--control-token", default=None)

    p_conn = sub.add_parser("connect", help="connect this machine to a Control Plane, once")
    p_conn.add_argument("url", nargs="?", help="the plane's address, e.g. https://plane.useaxor.net")
    p_conn.add_argument("--key", default=None, help="a key from the plane's Connect page")
    p_conn.add_argument("--operator-key", action="append", default=[], metavar="OP=HEX",
                        help="an operator's ed25519 public key (repeatable): with one, the "
                             "sidecar takes only what an operator signed as widening")
    p_conn.add_argument("--org-root", default=None, metavar="FINGERPRINT",
                        help="the org's root fingerprint (sha256:…), from axor Keys or the "
                             "printed kit — never from the plane: with it, the sidecar takes "
                             "as widening only what a certificate chain to that root signed")
    p_conn.add_argument("--policy-namespace", default=None, metavar="NS",
                        help="this machine's owner: 'org' (default: the team policy an org "
                             "admin signs, and only the org's brake commands it) or "
                             "'operator/<id>' (that operator's policy, and its commands — "
                             "a resume needs one)")
    p_conn.add_argument("--file-names", choices=["on", "off"], default=None,
                        help="whether the plane learns the names of the files Sentinel marks, "
                             "or only their levels and how many there are (default: off)")
    p_conn.add_argument("--no-service", action="store_true",
                        help="do not install the background service (axor-wrap daemon)")
    sub.add_parser("disconnect", help="forget this machine's Control Plane")
    p_worker = sub.add_parser("worker", help="run, in this repository, the jobs you queue "
                                             "from the Control Plane's UI (a skill eval)")
    p_worker.add_argument("--repo", type=Path, default=Path.cwd(),
                          help="the repository the jobs run in (default: here)")
    sub.add_parser("daemon", help="this machine for the Control Plane: your sessions on the "
                                  "phone and the jobs you queue, every repository "
                                  "(what the background service runs)")
    p_service = sub.add_parser("service", help="the background service axor-wrap connect "
                                               "installs (it runs axor-wrap daemon)")
    p_service.add_argument("action", choices=["status", "stop", "uninstall"])
    p_host = sub.add_parser("host", help="this laptop's terminal agents on your phone: "
                                         "watch and type into them from the Control Plane")
    p_host.add_argument("action", nargs="?", default="run",
                        choices=["run", "status", "doctor", "pair", "devices"])
    p_host.add_argument("rest", nargs="*", help="devices: [grant <id> view|control | "
                                                "revoke <id>]")
    p_host.add_argument("--allow-spawn", action="store_true",
                        help="devices grant … control: may also open new sessions")
    p_host.add_argument("--url", default=None,
                        help="pair: the plane's address as the phone reaches it "
                             "(default: the one this machine reports to)")
    p_session = sub.add_parser("session", help="run Claude Code / Codex / Qwen Code so your phone can type "
                                               "into it, in any terminal (axor-wrap host)")
    p_session.add_argument("agent", choices=list(AGENT_CHOICES))
    p_session.add_argument("args", nargs=argparse.REMAINDER,
                           help="passed to the agent unchanged")
    p_pexec = sub.add_parser("provider-exec", help="(internal) open a provider account's sealed "
                                                   "key, then become the agent")
    p_pexec.add_argument("agent", choices=list(AGENT_CHOICES))
    p_pexec.add_argument("args", nargs=argparse.REMAINDER, help="passed to the agent unchanged")

    p_gate = sub.add_parser("mcp-gate", help="run a stdio MCP server through Axor: a tool that "
                                             "changed since it was approved waits for approval "
                                             "(install / uninstall: in Claude Code's config)")
    p_gate.add_argument("--name", default=None, help="the server's name in the agent's config")
    p_gate.add_argument("rest", nargs=argparse.REMAINDER,
                        help="install | uninstall | -- CMD [ARGS...]")

    # coding-agent CLIs (axor_wrap.agents)
    p_hook = sub.add_parser("hook", help="hook command run by a coding-agent CLI (reads stdin)")
    p_hook.add_argument("agent", choices=list(AGENT_CHOICES))
    p_agents = sub.add_parser("agents", help="govern Claude Code / Codex / Qwen Code through their hooks")
    p_agents.add_argument("action", choices=["install", "uninstall"])
    p_agents.add_argument("agent", choices=list(AGENT_CHOICES))
    p_agents.add_argument("--project", type=Path, default=Path.cwd())
    p_agents.add_argument("--user", action="store_true",
                          help="the user-wide config instead of this project's")
    p_agents.add_argument("--shim", action="store_true",
                          help="also put a `claude`/`codex`/`qwen` first on PATH that starts the "
                               "agent inside `axor-wrap session`, so your phone can type "
                               "into it in any terminal (axor-wrap host)")
    p_agents.add_argument("--work", action="store_true",
                          help="also give it axor_work (MCP): hand work to this computer's factory, and follow it")
    from axor_wrap.work import cli as work_cli

    work_cli.add(sub)
    p_tree = sub.add_parser("tree", help="run a tree of coding agents (axor.tree.yaml)")
    p_tree.add_argument("action", choices=["run", "check"])
    p_tree.add_argument("spec", type=Path, nargs="?", default=Path("axor.tree.yaml"))
    p_tree.add_argument("--workspace", type=Path, default=Path.cwd())
    p_skill = sub.add_parser("skill", help="check a skill folder, dry-run an agent with it, "
                                           "or share it with the team on the Control Plane")
    p_skill.add_argument("action", choices=["check", "try", "share"])
    p_skill.add_argument("path", type=Path, help="the skill folder (SKILL.md and its files)")
    p_skill.add_argument("--json", action="store_true", help="the report as JSON")
    p_skill.add_argument("--agent", choices=list(AGENT_CHOICES), default="claude-code")
    p_skill.add_argument("--task", default="", help="what to ask the agent (default: use the skill)")
    p_skill.add_argument("--model", default="")
    p_skill.add_argument("--repo", type=Path, default=Path.cwd(),
                         help="the repository to try it on — a copy is used, never this one")
    p_skill.add_argument("--timeout", type=float, default=900.0)
    p_skill.add_argument("--keep", action="store_true", help="keep the copy the agent worked in")
    p_keys = sub.add_parser("keys", help="axor Keys: make your org's keys, and sign a swarm's "
                                         "spec or a command to it")
    k_sub = p_keys.add_subparsers(dest="keys_command", required=True)
    k_init = k_sub.add_parser("init", help="a new org on this machine, you its owner")
    k_init.add_argument("--org", required=True)
    k_init.add_argument("--operator", required=True, help="your name in the org")
    k_sub.add_parser("show", help="this machine's org and its root fingerprint")
    k_rq = k_sub.add_parser("request", help="join a colleague's org: make your keys and "
                                             "print the request for its admin")
    k_rq.add_argument("--org", required=True)
    k_rq.add_argument("--operator", required=True, help="your name in the org")
    k_inv = k_sub.add_parser("invite", help="(admin) answer a colleague's request")
    k_inv.add_argument("file", type=Path)
    k_acc = k_sub.add_parser("accept", help="take the admin's invite")
    k_acc.add_argument("file", type=Path)
    k_acc.add_argument("--org-root", required=True,
                       help="the org root's fingerprint, as the admin told you")
    k_two = k_sub.add_parser("promote", help="(admin) two operators take each other's word as their own")
    k_two.add_argument("one")
    k_two.add_argument("other")
    k_took = k_sub.add_parser("promoted", help="take what the admin signed about you and a colleague")
    k_took.add_argument("file", type=Path)
    k_spec = k_sub.add_parser("spec", help="sign a swarm's spec (JSON) and post it")
    k_spec.add_argument("swarm")
    k_spec.add_argument("file", type=Path)
    k_spec.add_argument("--yes", action="store_true", help="sign without asking")
    k_ceil = k_sub.add_parser("ceiling", help="sign the org ceiling (JSON: max_replicas_per_lane, "
                                              "max_replicas_total, tokens_per_hour, tokens_total, "
                                              "runtimes, providers, account_classes) over "
                                              "every swarm")
    k_ceil.add_argument("file", type=Path)
    k_ceil.add_argument("--yes", action="store_true", help="sign without asking")
    k_cmd = k_sub.add_parser("command", help="sign a narrowing command and post it")
    k_cmd.add_argument("swarm")
    k_cmd.add_argument("action", choices=["pause", "drain", "stop", "throttle", "quarantine",
                                          "recycle", "scale_down", "halt_merge_train"])
    k_cmd.add_argument("--select", action="append", default=[], metavar="KEY=VALUE",
                       help="lane, variant, cohort, template, host or slot; none: the whole "
                            "swarm")
    k_cmd.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                       help="scale_down replicas=N; throttle open_prs=N, "
                            "open_prs_per_agent=N or tokens_per_hour=N")
    k_cmd.add_argument("--yes", action="store_true", help="sign without asking")
    k_req = k_sub.add_parser("requests", help="what the console asked you to sign")
    k_req.add_argument("swarm", nargs="?", default="")
    k_sign = k_sub.add_parser("sign", help="show a request from the console in words, then "
                                           "sign it or decline it")
    k_sign.add_argument("swarm")
    k_sign.add_argument("id")
    k_sign.add_argument("--yes", action="store_true", help="sign without asking")
    p_near = sub.add_parser("neighbour", help="a colleague's computer does pieces of your swarms, or yours of theirs")
    n_sub = p_near.add_subparsers(dest="neighbour_command", required=True)
    n_join = n_sub.add_parser("join", help="in your clone: this computer does pieces for a colleague's lead")
    n_join.add_argument("code", nargs="?", default="", help="the code they sent back (none: begin, and be asked for it)")
    n_join.add_argument("--as", dest="name", default="", help="your name, where no keys are here yet")
    n_join.add_argument("--agents", type=int, choices=range(1, 21), default=2, metavar="N", help="at once, at most (default: 2)")
    n_join.add_argument("--runtime", choices=["claude-code", "codex"], default="", help="none: the one installed here")
    n_join.add_argument("--model", default="")
    n_join.add_argument("--at", default="", metavar="HOST[:PORT]", help="where they reach this computer, or the URL of what "
                        "leads to it (none: its address on the network, port 8470)")
    n_join.add_argument("--listen", default="", metavar="HOST:PORT", help="where it is taken here, when that is another place")
    n_join.add_argument("--checkout", type=Path, default=Path.cwd())
    n_join.add_argument("--yes", action="store_true", help="do not ask")
    n_add = n_sub.add_parser("add", help="a colleague's computer may do pieces for leads here")
    n_add.add_argument("code", nargs="?", default="", help="the code they sent (none: be asked for it)")
    n_add.add_argument("--name", default="", help="what leads call it (none: the colleague's name)")
    n_add.add_argument("--yes", action="store_true", help="do not ask")
    n_sub.add_parser("list", help="who does pieces for whom, and whether they answer")
    n_rm = n_sub.add_parser("remove", help="end it, with a neighbour or with whom you do pieces for")
    n_rm.add_argument("name")
    n_serve = n_sub.add_parser("serve", help="(internal) what the background service runs")
    n_serve.add_argument("swarm")
    p_prog = sub.add_parser("program", help="a program across members' swarms (you its owner)")
    pr_sub = p_prog.add_subparsers(dest="program_command", required=True)
    pr_sign = pr_sub.add_parser("sign", help="sign the program (JSON) and post it to the plane")
    pr_sign.add_argument("file", type=Path)
    pr_sign.add_argument("--seq", type=int, required=True)
    pr_post = pr_sub.add_parser("post", help="post on the program's board, signed as its owner")
    pr_post.add_argument("program")
    pr_post.add_argument("channel", help="program, or a workstream")
    pr_post.add_argument("text")
    pr_post.add_argument("--url", required=True, help="the program gateway, http://host:port")
    pr_cmd = pr_sub.add_parser("command", help="hold members' program work (pause, drain, "
                                               "stop, quarantine) or what merges of it "
                                               "(halt_merge_train); --lift takes it back")
    pr_cmd.add_argument("program")
    pr_cmd.add_argument("action", choices=["pause", "drain", "stop", "quarantine", "halt_merge_train"])
    pr_cmd.add_argument("--select", action="append", default=[], metavar="KEY=VALUE",
                        help="member, workstream, lane, variant, ...; none: all program work")
    pr_cmd.add_argument("--lift", action="store_true", help="take back the commands over "
                                                            "this selector")
    pr_fin = pr_sub.add_parser("finish", help="check every gate on the integration head, "
                                              "approve it, and open the one PR")
    pr_fin.add_argument("program")
    pr_fin.add_argument("--checkout", type=Path, required=True)
    pr_fin.add_argument("--check", required=True, help="the gate command, as for the gateway")
    pr_fin.add_argument("--remote", default="origin")
    pr_fin.add_argument("--base", default="", help="the branch its PR goes to (none: the remote's default)")
    pr_fin.add_argument("--yes", action="store_true", help="approve without asking")
    pr_fin.add_argument("--head", default="", help="approve only this commit")
    pr_fin.add_argument("--allow", action="append", default=[], metavar="BLOB:PATH",
                        help="with --yes: a file CI runs, or that guards the agents, that a person let through as it is")
    pr_fin.add_argument("--closes", type=int, default=0, help="the GitHub issue its PR closes")
    pr_fin.add_argument("--title", default="", help="its PR's title")
    pr_fin.add_argument("--draft", action="store_true", help="open its PR as a draft")
    pr_fin.add_argument("--report", action="store_true", help="say on the program's page how it goes")
    pr_fin.add_argument("--into", default="", help="a branch here takes the head, and nothing is pushed "
                                                   "(work handed over on this computer)")
    pr_gw = pr_sub.add_parser("gateway", help="the program's gateway: members join, legs go "
                                              "to them, the program gate trains their heads")
    pr_gw.add_argument("program")
    pr_gw.add_argument("--listen", default="127.0.0.1:8480", metavar="HOST:PORT")
    pr_gw.add_argument("--checkout", type=Path, required=True,
                       help="a clone holding the integration branch program/<id>")
    pr_gw.add_argument("--check", required=True,
                       help='the gate command run in the merged tree, e.g. "pytest -q"')
    pr_gw.add_argument("--remote", action="append", default=[], metavar="MEMBER=URL",
                       help="where the gate fetches a member's heads by sha (repeat)")
    pr_run = pr_sub.add_parser("run", help="run your program on your own swarm on this "
                                           "machine, all in one process (what Start runs)")
    pr_run.add_argument("program")
    pr_run.add_argument("--swarm", required=True, help="your swarm that works on it")
    pr_run.add_argument("--checkout", type=Path, default=Path.cwd(),
                        help="the repository (program/<id> is made if missing)")
    pr_run.add_argument("--check", required=True,
                        help='the gate command run in the merged tree, e.g. "pytest -q"')
    pr_run.add_argument("--slots", type=int, default=4, help="agents at once")
    pr_run.add_argument("--branch-from", default="",
                        help="where the program's branch starts when it is not there "
                             "(none: at the remote's default branch, as it is now)")
    pr_run.add_argument("--agent", default="", help="run this command per task instead of "
                                                     "the variant's CLI (tests, other tools)")
    pr_run.add_argument("--runtimes", default="",
                        help="the CLIs signed in here, e.g. claude-code,codex")
    pr_run.add_argument("--engine", default="", help="another tool does the work (factory settings' engines); "
                                                     "with --runtimes for who reviews it")
    pr_run.add_argument("--engine-settings", default="{}", help=argparse.SUPPRESS)
    p_tools = sub.add_parser("tools", help="the person's own tools beside axor: connect and check them")
    t_sub = p_tools.add_subparsers(dest="tools_command", required=True)
    t_conn = t_sub.add_parser("connect", help="connect a tool to axor's guard (gnomish: its boxes get axor's image)")
    t_conn.add_argument("tool")
    t_conn.add_argument("--image", default=None, help="the image's name (default axor-gnomish:<version>)")
    t_conn.add_argument("--write", action="store_true", help="change the tool's settings, keeping a copy")
    t_conn.add_argument("--yes", action="store_true", help="ask nothing")
    t_conn.add_argument("--dir", type=Path, default=None, help="the clone the tool knows (default: here)")
    t_check = t_sub.add_parser("check", help="one tiny task through the tool itself: the level axor holds there")
    t_check.add_argument("tool")
    t_check.add_argument("--json", action="store_true")
    t_check.add_argument("--dir", type=Path, default=None, help="the clone the tool knows (default: here)")
    t_check.add_argument("--runtime", default="claude-code")
    p_swarm = sub.add_parser("swarm", help="run a swarm on your own machines: its signer, or "
                                           "this machine as one of its hosts")
    s_sub = p_swarm.add_subparsers(dest="swarm_command", required=True)
    s_signer = s_sub.add_parser("signer", help="sign the swarm's orders on this laptop (it "
                                               "holds axor Keys)")
    s_signer.add_argument("swarm")
    s_signer.add_argument("--host", action="append", default=[], metavar="NAME:POOL[:gate]",
                          help="a machine the signer may give agents to (repeat)")
    s_signer.add_argument("--repo", default="", help="owner/name the merge gate guards")
    s_signer.add_argument("--checkout", type=Path, default=None,
                          help="a clone of it: merges go onto its remote's default branch")
    s_signer.add_argument("--once", action="store_true", help="one pass, then exit")
    s_reset = s_sub.add_parser("reset-signer", help="start a locked signer anew: what it kept is put "
                                                    "aside, and it starts no agent for 15 minutes")
    s_reset.add_argument("swarm")
    s_reset.add_argument("--yes", action="store_true", help="do not ask")
    s_card = s_sub.add_parser("card", help="the swarm's signed federation card, for peer "
                                           "swarms (they declare its public_key in peers)")
    s_card.add_argument("swarm")
    s_card.add_argument("--endpoint", default="", help="where peers reach this swarm's gateway")
    s_gw = s_sub.add_parser("gateway", help="the swarm's gateway: take peer swarms' tasks "
                                            "into its entry lanes (agents here work on them)")
    s_gw.add_argument("swarm")
    s_gw.add_argument("--listen", default="127.0.0.1:8470", metavar="HOST:PORT")
    s_gw.add_argument("--endpoint", default="", help="the URL peers reach it at (in the card)")
    s_ask = s_sub.add_parser("ask", help="send a task to a peer swarm and wait for its result")
    s_ask.add_argument("swarm")
    s_ask.add_argument("text")
    s_ask.add_argument("--peer", required=True, help="the peer swarm, as the spec's peers names it")
    s_ask.add_argument("--url", required=True, help="the peer's gateway")
    s_ask.add_argument("--lane", required=True, help="the peer's entry lane")
    s_ask.add_argument("--from-lane", required=True,
                       help="our lane it is sent from (one the spec lets send to the peer)")
    s_ask.add_argument("--wait", type=float, default=3600.0, help="seconds to wait for the result")
    s_ask.add_argument("--part-of", default="", metavar="TASK",
                       help="the task from a peer that this is a part of (its key in this swarm's inbox): "
                            "cancelled with it, and sent only while its sender stands behind it")
    s_join = s_sub.add_parser("join", help="join a program with this swarm (its gateway must "
                                           "be up at --endpoint)")
    s_join.add_argument("swarm")
    s_join.add_argument("--program-url", required=True, help="the program gateway's URL")
    s_join.add_argument("--endpoint", required=True,
                        help="where the program reaches this swarm's gateway")
    s_join.add_argument("--keep", action="store_true",
                        help="stay joined: present the card again every 10 minutes (and a "
                             "minute after a refusal), and take the program owner's commands "
                             "every minute")
    s_host = s_sub.add_parser("host", help="run the swarm's agents on this machine")
    s_host.add_argument("swarm")
    s_host.add_argument("--name", required=True, help="this machine's name in the swarm")
    s_host.add_argument("--pool", required=True)
    s_host.add_argument("--slots", type=int, default=2, help="agents at once on this machine")
    s_host.add_argument("--agent", default="",
                        help='the command that runs one agent, e.g. claude -p "$AXOR_FOCUS"')
    s_host.add_argument("--runtimes", default="",
                        help="instead of --agent: the CLIs signed in on this machine "
                             "(claude-code,codex); each slot runs its variant's CLI, governed "
                             "and in the CLI's sandbox")
    s_host.add_argument("--workdir", type=Path, default=Path.cwd())
    return parser


def _cmd_swarm(args: argparse.Namespace) -> int:
    import logging

    # long-running: a line reaches a redirected log as it is printed
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)

    from axor_wrap import connection, keys
    from axor_wrap.agents import programs_here, swarm_run
    from axor_wrap.agents.swarm_signer import HostInfo
    from axor_wrap.worker import http_client

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.swarm_command == "host" and (why := programs_here.cannot_run_here(args.runtimes.split(","))):
        print(f"error: {why}", file=sys.stderr)
        return 2
    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        print("not connected: run `axor-wrap connect <url> --key <key>` first", file=sys.stderr)
        return 2
    call = http_client(url, key)
    if args.swarm_command == "card":
        try:
            print(json.dumps(swarm_run.swarm_card(
                args.swarm, call("GET", f"/v1/swarms/{args.swarm}/documents", None),
                endpoint=args.endpoint), indent=2))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.swarm_command in ("gateway", "ask"):
        from axor_core.federation.peer_http import PeerRefused

        from axor_wrap.agents import swarm_gateway as sg
        from axor_wrap.agents.signed import OrgTrust, org_root

        pinned = org_root()
        if not pinned:
            print("no org root pinned: run `axor-wrap connect <url> --org-root <fingerprint>` "
                  "(axor-wrap keys show prints it)", file=sys.stderr)
            return 2
        docs = call("GET", f"/v1/swarms/{args.swarm}/documents", None)
        trust = OrgTrust(pinned)
        limits = sg.InForce(trust, args.swarm, call)
        trust.ingest(docs.get("org"))
        try:
            body = trust.spec(args.swarm, docs)
            gateway = sg.make_gateway(args.swarm, body, trust.org(body))
            if args.swarm_command == "ask":
                part_of = sg.Part(gateway, sg.inbox_for(args.swarm), args.part_of) if args.part_of else None
                print(json.dumps(sg.ask(gateway, args.peer, args.url, from_lane=args.from_lane,
                                        lane=args.lane, text=args.text, wait_s=args.wait,
                                        card=sg.card_of(args.swarm, docs), part_of=part_of),
                                 indent=2))
                return 0
            host, _, port = args.listen.rpartition(":")
            service = sg.GatewayService(
                gateway, sg.inbox_for(args.swarm), host=host or "127.0.0.1", port=int(port),
                # signed afresh for each peer that asks: a card lasts a day
                card=lambda: sg.card_of(args.swarm, docs, endpoint=args.endpoint),
                held=lambda item: sg.held_back(limits(), item), org=lambda: trust.org(body))
        except (ValueError, PeerRefused) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        sg.run_gateway(service)
        return 0
    if args.swarm_command == "join":
        import time

        from axor_wrap.agents import program_run

        joined_at = 0.0
        while True:
            # joined again every 10 minutes: a gateway that restarted and lost
            # this member takes it back at once (a join is idempotent)
            if args.keep and time.time() - joined_at < 600:
                try:
                    held = program_run.pull_commands(keys.load(), args.swarm, args.program_url)
                    log_line = f"{len(held)} program command(s) in force"
                    print(log_line)
                except Exception as exc:  # noqa: BLE001 - the loop keeps the member in
                    print(f"warning: the program's commands: {exc}", file=sys.stderr)
                time.sleep(60)
                continue
            try:
                request = program_run.join_request(
                    keys.load(), args.swarm,
                    call("GET", f"/v1/swarms/{args.swarm}/documents", None),
                    endpoint=args.endpoint)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            code, body = program_run.post_join(args.program_url, request)
            if code != 0 and code != 200:
                program_run.clear_commands(args.swarm)      # not a member: no holds stay
            if code != 200:
                print("refused:\n  " + "\n  ".join(body.get("refused") or [str(body)]),
                      file=sys.stderr)
                if not args.keep:
                    return 1
                time.sleep(60)                              # tried again in a minute
                continue
            print(f"joined as {body['member']} with swarm {body['swarm']}")
            if not args.keep:
                return 0
            joined_at = time.time()
    if args.swarm_command == "reset-signer":
        import time

        from axor_wrap.agents.swarm_signer import SwarmSigner

        kept = swarm_run.state_dir(args.swarm) / swarm_run.SIGNER_STATE
        if not kept.exists():
            print(f"error: no signer of swarm {args.swarm} ran on this computer", file=sys.stderr)
            return 2
        print(f"  the signer of swarm {args.swarm} forgets which agents it started, the org ceiling and the "
              "narrowing commands it was given\n  it takes again only what the plane or these keys still hold: "
              "check the ceiling and the stops after\n  it starts no agent for 15 minutes, until those it "
              "forgot have no lease left")
        if not args.yes and input("reset? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
        print(f"reset; what it kept is in {SwarmSigner.reset(kept, time.time())}")
        return 0
    if args.swarm_command == "signer":
        hosts = {}
        for h in args.host:
            name, _, rest = h.partition(":")
            pool, _, gate = rest.partition(":")
            if not name or not pool or gate not in ("", "gate"):
                print(f"error: --host {h!r} is NAME:POOL or NAME:POOL:gate", file=sys.stderr)
                return 2
            hosts[name] = HostInfo(pool, gate=gate == "gate")
        signer = swarm_run.make_signer(keys.load(), args.swarm, hosts, repo=args.repo,
                                       main_sha=swarm_run.git_main(args.checkout))
        print(f"signing for swarm {args.swarm}, hosts {sorted(hosts) or 'none'}")
        try:
            swarm_run.run_signer(signer, call, once=args.once)
        except KeyboardInterrupt:
            pass
        return 0
    from axor_wrap.agents.signed import OrgTrust, org_root
    from axor_wrap.agents.swarm_gateway import inbox_for

    pinned = org_root()
    if not pinned:
        print("no org root pinned: run `axor-wrap connect <url> --org-root <fingerprint>` "
              "(axor-wrap keys show prints it)", file=sys.stderr)
        return 2
    runtimes = tuple(r for r in args.runtimes.split(",") if r)
    if bool(args.agent) == bool(runtimes) or set(runtimes) - set(swarm_run.RUNTIMES):
        print(f"error: give either --agent or --runtimes (of {', '.join(swarm_run.RUNTIMES)})",
              file=sys.stderr)
        return 2
    start = (swarm_run.shell_agent(_named_agent(args.agent, args.workdir), args.workdir) if args.agent
             else swarm_run.variant_agent(runtimes, args.workdir))
    host = swarm_run.SwarmHost(OrgTrust(pinned), args.swarm, args.name, args.pool, args.slots,
                               call, start,
                               cursor_path=swarm_run.state_dir(args.swarm) / f"host-{args.name}.json",
                               inbox=inbox_for(args.swarm), workdir=args.workdir)
    print(f"host {args.name} in pool {args.pool}: up to {args.slots} agents of swarm {args.swarm}")
    swarm_run.run_host(host)
    return 0


def _cmd_program(args: argparse.Namespace) -> int:
    import logging

    # long-running: a line reaches a redirected log as it is printed
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)

    from axor_wrap import keys
    from axor_wrap.agents import program_run

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    k = keys.load()
    if args.program_command == "post":
        code, got = program_run.post_join(
            args.url, program_run.sign_board_post(k, args.program, args.channel, args.text),
            path="/board")
        if code != 200:
            print(f"error: not posted: {got}", file=sys.stderr)
            return 1
        print(f"posted in #{args.channel}")
        return 0
    if args.program_command == "command":
        selector = keys._pairs(args.select, "--select")
        if args.lift:
            n = program_run.lift_commands(args.program, selector, args.action)
            print(f"{n} command(s) over {selector or 'all program work'} lifted")
            return 0
        program_run.sign_command(k, args.program, args.action, selector)
        print(f"{args.action} over {selector or 'all program work'}: signed; members' hosts "
              "apply it once their `swarm join --keep` takes it (within a minute)")
        return 0
    if args.program_command == "sign":
        try:
            body = json.loads(args.file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: {args.file}: {exc}", file=sys.stderr)
            return 2
        try:
            signed = program_run.sign_and_keep(k, body, args.seq)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        program = signed["doc"]["body"]["program"]["id"]
        key = signed["doc"]["body"]["program"]["gateway"]["key"]
        print(f"program {program} version {args.seq} signed; its gateway is the peer "
              f'"program-{program}" with public_key {key} (for your swarm spec\'s peers)')
        keys.post_program(keys._plane(), k, signed)
        print("posted to the plane")
        return 0
    from axor_wrap.agents.program_gate import command_check

    if args.program_command == "run":
        return _program_run(args, k)
    if args.program_command == "finish":
        from axor_wrap.agents import program_finish

        try:
            program = program_run.gateway_for(k, args.program).program
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        def approve(head: str, stat: str) -> bool:
            print(f"program {args.program}: every gate passed at {head}\n{stat}")
            if args.head and head != args.head:
                raise SystemExit(f"the work moved on since you looked ({args.head[:12]}): look again")
            if args.yes:
                return True
            return input("approve this diff and open the PR? [y/N] ").strip().lower() == "y"

        def say(state: str, **more: str) -> None:
            if args.report:
                keys._plane()("POST", f"/v1/programs/{args.program}/finish",
                              {"seq": program.seq, "state": state, "head": args.head, **more})

        say("checking")
        try:
            url = program_finish.finish(k, program, args.checkout,
                                        command_check(shlex.split(args.check),
                                                      sandbox=program.ceiling.sandbox),
                                        approve=approve,
                                        remote=args.remote, base=args.base, closes=args.closes,
                                        title=args.title, draft=args.draft, into=args.into,
                                        # who types y has read it; --yes is a process that has not
                                        allowed={p: blob for blob, _, p in (x.partition(":") for x in args.allow)}
                                        if args.yes else None)
        except (SystemExit, Exception) as exc:
            say("refused", why=str(exc) or type(exc).__name__)
            raise
        say("opened", url=url)
        print(url)
        return 0

    host, _, port = args.listen.rpartition(":")
    try:
        service = program_run.gateway_service(
            k, args.program, args.checkout, shlex.split(args.check), host=host or "127.0.0.1",
            port=int(port), remotes=keys._pairs(args.remote, "--remote"))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for member in service.load():
        print(f"{member} must join again (its join no longer holds)")
    call = keys._plane()
    program_run.run_program(
        service, post=lambda report: call("POST", f"/v1/programs/{args.program}/report",
                                          report))
    return 0


def _program_run(args: argparse.Namespace, k: dict) -> int:
    from axor_wrap import connection
    from axor_wrap.agents import programs_here, swarm_run
    from axor_wrap.agents.solo import Solo
    from axor_wrap.worker import http_client

    if why := programs_here.cannot_run_here(args.runtimes.split(",")):
        print(f"error: {why}", file=sys.stderr)
        return 2
    url, key = connection.plane_url(), connection.ingest_key()
    if not url or not key:
        print("not connected: run `axor-wrap connect <url> --key <key>` first", file=sys.stderr)
        return 2
    runtimes = tuple(r for r in args.runtimes.split(",") if r)
    if bool(args.agent) == bool(runtimes) or set(runtimes) - set(swarm_run.RUNTIMES):
        print(f"error: give either --agent or --runtimes (of {', '.join(swarm_run.RUNTIMES)})",
              file=sys.stderr)
        return 2
    start = (swarm_run.shell_agent(_named_agent(args.agent, args.checkout), args.checkout) if args.agent
             else swarm_run.engine_agent(args.engine, args.engine_settings, runtimes, args.checkout) if args.engine
             else swarm_run.variant_agent(runtimes, args.checkout))
    held = swarm_run.only_one(args.program)      # kept open as long as this runs
    if held is None:
        print(f"error: program {args.program} runs here already", file=sys.stderr)
        return 2
    try:
        solo = Solo(k, args.program, args.swarm, call=http_client(url, key),
                    checkout=args.checkout, check=shlex.split(args.check), start=start,
                    slots=args.slots, branch_from=args.branch_from)
        print(f"program {args.program} on swarm {args.swarm}: up to {args.slots} agents")
        solo.run()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def _named_agent(agent: str, checkout: Path) -> str:
    """``--agent <name>``: the command the repository's factory settings give that engine (outside-tools §11.4)."""
    from axor_wrap.tools import command

    if " " in agent.strip():                           # a command line, as before
        return agent
    return command.named(agent, checkout) or agent


def _cmd_tools(args: argparse.Namespace) -> int:
    """``tools connect|check gnomish|legion``: the engines' part of axor-wrap tools."""
    from axor_wrap.tools import gnomish, legion

    modules = {"gnomish": gnomish, "legion": legion}
    if args.tool not in modules or (args.tools_command == "connect" and args.tool == "legion"):
        print(f"error: {args.tools_command} {args.tool}: " + ("Legion runs in its own containers, where axor has no place: "
              "there is nothing to connect" if args.tool == "legion" else "not a tool of this command"), file=sys.stderr)
        return 2
    return modules[args.tool].connect(args) if args.tools_command == "connect" else modules[args.tool].check(args)


def _cmd_keys(args: argparse.Namespace) -> int:
    from axor_wrap import keys

    return keys.run(args)


def _cmd_neighbour(args: argparse.Namespace) -> int:
    import logging

    from axor_wrap import neighbours

    logging.basicConfig(level=logging.INFO if args.neighbour_command == "serve" else logging.WARNING,
                        format="%(asctime)s %(name)s %(message)s")
    return neighbours.run(args)


def _cmd_work(args: argparse.Namespace) -> int:
    from axor_wrap.work import cli as work_cli

    return work_cli.run(args)


def _cmd_hook(args: argparse.Namespace) -> int:
    from axor_wrap.agents.client import hook_main

    return hook_main(args.agent)


def _cmd_agents(args: argparse.Namespace) -> int:
    from axor_wrap.agents.install import (
        WORK_NAME,
        agent_on_path,
        install,
        install_mcp,
        uninstall,
        uninstall_mcp,
    )

    if args.action == "uninstall":
        path = uninstall(args.agent, args.project, user=args.user)
        print(f"removed axor hooks from {path}" if path else "nothing installed")
        mcp = uninstall_mcp(args.agent, args.project, user=args.user)
        if mcp:
            print(f"removed the axor_pair MCP server from {mcp}")
        if args.work and (mcp := uninstall_mcp(args.agent, args.project, user=args.user, name=WORK_NAME)):
            print(f"removed the axor_work MCP server from {mcp}")
        if args.agent == "claude-code" and args.user:
            from axor_wrap import mcp_gate

            for where, name in mcp_gate.uninstall():
                print(f"{name} ({where}): no longer gated")
        if args.shim:
            from axor_wrap.remote import shim

            try:
                gone = shim.uninstall(args.agent)
            except OSError as exc:
                print(f"shim not removed: {exc}", file=sys.stderr)
                return EXIT_EMPTY
            print(f"removed the shim {gone['shim']}" if gone["shim"] else "no shim installed")
            for rc in gone["rc"]:
                print(f"removed the PATH line from {rc}")
            if gone.get("path"):
                print("removed ~/.axor/bin from your user PATH")
        return EXIT_OK
    path = install(args.agent, args.project, user=args.user)
    print(f"axor hooks written to {path}")
    mcp = install_mcp(args.agent, args.project, user=args.user)
    print(f"axor_pair (agents of a pair write to each other) registered in {mcp}")
    if args.work:
        mcp = install_mcp(args.agent, args.project, user=args.user, name=WORK_NAME)
        print(f"axor_work (hand work to this computer's factory, and follow it) registered in {mcp}; "
              "the factory takes it only from tools its settings name (From your tools)")
    if args.agent == "claude-code" and not args.user:
        print("Claude Code asks once before it starts a project's MCP servers: approve "
              "axor_pair when it does.")
        print("Background sessions work in git worktrees, which hold only what is "
              "committed: commit .claude/settings.json and .mcp.json, or install with --user.")
    if args.agent == "codex":
        print("Codex runs new hooks only after you review and trust them: run /hooks in codex.")
    if args.agent == "qwen-code" and not args.user:
        print("Qwen Code runs a project's hooks and MCP servers only after you approve them "
              "when it next starts there (or install with --user).")
    if not agent_on_path(args.agent):
        print(f"note: {args.agent} is not on PATH here")
    if args.shim:
        from axor_wrap.remote import shim

        try:
            done = shim.install(args.agent)
        except (FileExistsError, FileNotFoundError) as exc:
            print(f"shim not written: {exc}", file=sys.stderr)
            return EXIT_EMPTY
        print(f"shim written to {done['shim']}: new terminals start {args.agent} inside "
              "`axor-wrap session` (AXOR_SHIM=0 skips it for one command)")
        for rc in done["rc"]:
            print(f"put ~/.axor/bin first on PATH in {rc} — open a new terminal")
        if done.get("path"):
            print("put ~/.axor/bin first on your user PATH — open a new terminal")
    from axor_wrap import connection

    url = connection.plane_url()
    print(f"reports to {url}" if url else f"not reported anywhere yet — {NOT_CONNECTED}")
    return EXIT_OK


NOT_CONNECTED = ("connect this machine once: axor-wrap connect <plane address> --key <key> "
                 "(both are on the plane's Connect page)")


def _cmd_connect(args: argparse.Namespace) -> int:
    from axor_wrap import connection

    if not args.url:
        url = connection.plane_url()
        if not url:
            print(f"not connected — {NOT_CONNECTED}")
            return EXIT_EMPTY
        if args.file_names:
            if connection.load().get("url") != url.rstrip("/"):
                print("the plane's address comes from the environment here: connect this machine first")
                return EXIT_EMPTY
            connection.set_file_names(args.file_names == "on")
            print("Sentinel tells it the names of the files it marks" if args.file_names == "on" else
                  "Sentinel tells it only the levels and how many files it marks")
        try:
            connection.check(url, connection.ingest_key())
        except connection.ConnectError as exc:
            print(f"connected to {url}, but {exc}")
            return EXIT_EMPTY
        print(f"connected to {url} — the plane accepts this machine's key"
              if connection.ingest_key() else f"connected to {url} (no key)")
        return EXIT_OK
    url = args.url.rstrip("/")
    if "://" not in url:
        url = f"https://{url}"
    key = args.key or connection.saved_key(url)
    try:
        connection.check(url, key)
    except connection.ConnectError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EMPTY
    from axor_wrap.agents.signed import normalize_root

    root = ""
    if args.org_root is not None:
        root = normalize_root(args.org_root)
        if not root:
            print(f"error: --org-root {args.org_root!r} is sha256:<64 hex digits>",
                  file=sys.stderr)
            return EXIT_EMPTY
    ns = args.policy_namespace
    if ns is not None and not (ns == "org" or (ns.startswith("operator/") and
                                               len(ns.split("/")) == 2 and ns.split("/")[1])):
        print(f"error: --policy-namespace {ns!r} is 'org' or 'operator/<id>'", file=sys.stderr)
        return EXIT_EMPTY
    old = connection.load()
    keys: dict[str, str] = {}
    for item in args.operator_key:
        op, _, hexkey = item.partition("=")
        try:
            ok = bool(op) and len(bytes.fromhex(hexkey)) == 32
        except ValueError:
            ok = False
        if not ok:
            print(f"error: --operator-key {item!r} is OP=<64 hex digits>", file=sys.stderr)
            return EXIT_EMPTY
        keys[op] = hexkey.lower()
    why = ""
    saved = old.get("operator_keys") if old.get("url") == url else None
    if not keys and not root and not (
            old.get("org_root") and old.get("url") == url) and (args.key or not saved):
        # the operators' keys the plane lists, pinned as if passed with
        # --operator-key (trust on first use: compare the fingerprint); a
        # re-run without --key keeps what is pinned
        try:
            keys = connection.fetch_operator_keys(url, key)
        except connection.ConnectError as exc:
            why = str(exc)
        else:
            why = "" if keys else "the plane lists none"
    from axor_wrap.agents.repo import _git

    top = _git(str(Path.cwd()), "rev-parse", "--show-toplevel")
    # git says C:/… on Windows: kept as the system writes it
    where = connection.save(url, key, operator_keys=keys or None, org_root=root or None, policy_namespace=ns,
                            repo=os.path.normpath(top) if top else None)
    if args.file_names:
        connection.set_file_names(args.file_names == "on")
    # the id this machine reports as, settled before the service starts the
    # daemon: a new team runner's is its own (axor_wrap.machine)
    from axor_wrap import machine

    runner = connection.is_runner(url, key)
    machine.assign(key, runner=runner, same_connection=(
        old.get("url") == url and str(old.get("key") or "") == (key or "")))
    print(f"connected to {url} — every axor command on this machine reports there "
          f"(saved in {where})")
    from axor_wrap.agents.signed import root_fingerprint_words

    from axor_wrap.agents.operator_keys import fingerprint

    pinned = str(connection.load().get("org_root") or "")
    keys = connection.load().get("operator_keys") or {}
    print(f"signed posture: org root {root_fingerprint_words(pinned)} — compare it with "
          f"axor Keys or the printed kit; rules, team skills and notes widen only when a "
          f"certificate chain to that root signed them" if pinned else
          f"signed posture: {len(keys)} operator key(s), fingerprint {fingerprint(keys)} — "
          f"compare it with the plane's Connect page; rules, team skills and notes widen "
          f"only when an operator signed them" if keys else
          "open posture: no operator keys — the plane's word is taken as it is "
          "(add --operator-key OP=HEX to require signatures)" + (f" — {why}" if why else ""))
    _install_hooks()
    if not args.no_service:
        from axor_wrap import service

        service.install_main(service.manager())
    if runner:
        # the team's machine: who may use it is the workspace's (remote.team)
        print("a team runner — whoever the workspace lets use its runners queues jobs on it "
              "and chats with its agents from the console, with nothing to pair")
        from axor_wrap.issued import own_seal_fingerprint

        fp = own_seal_fingerprint()
        if fp:
            print(f"its seal key: {fp} — Settings → runners shows the same; if it ever "
                  "asks you to accept a new key, compare it with `axor-wrap daemon`'s line")
    else:
        _offer_pairing()
    return EXIT_OK


PAIR_LATER = "Sessions → Pair a phone, in the plane's console on this laptop"


def _offer_pairing() -> None:
    """Pair a phone now, while the person is at the laptop: the QR in this
    terminal. Never in a run with no one to answer (no terminal)."""
    from axor_wrap.windows import machine_traits

    if "remote_sessions" not in machine_traits().get("capabilities", []):
        return
    try:
        import cryptography  # noqa: F401 - the phone's sessions are end-to-end encrypted
    except ImportError:
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"pair your phone later to drive this laptop's agents from it: {PAIR_LATER}")
        return
    from axor_wrap.remote.devices import Devices

    if Devices().load():
        print(f"a phone is paired already — another: {PAIR_LATER}")
        return
    print("scan with your phone to drive this laptop's agents from it "
          "(or later: Sessions → Pair a phone)")
    from axor_wrap.remote import host

    try:
        done = host.pair_main() == 0
    except Exception as exc:  # noqa: BLE001 - connecting is done; pairing can wait
        print(f"no pairing now ({exc})")
        done = False
    if not done:
        print(f"pair it later: {PAIR_LATER}")


def _install_hooks() -> None:
    """The axor hooks for every coding agent on this machine, user-wide: a
    session in any repository is governed, and shows on the phone."""
    from axor_wrap.agents.install import (
        AGENTS,
        agent_on_path,
        config_path,
        has_hooks,
        install,
        install_mcp,
    )

    # a repository's own axor hooks run beside the user-wide ones; the hook
    # judges an event once however often it is called, and a project's
    # config is the team's (often committed): it is left as it is
    for repo in _repos_here():
        if any(config_path(a, repo, False) != config_path(a, repo, True)
               and has_hooks(a, repo) for a in AGENTS):
            print(f"{repo}: project hooks for axor found — they stay; "
                  "each event is still judged once")
    from axor_wrap.agents.hooks_on import switched_off, warning

    for folder in [Path.home(), *_repos_here()]:
        off = switched_off(folder)
        if off:
            print(f"WARNING: {warning(folder, off)}")
    from axor_wrap.remote import accounts

    found = [a for a in AGENTS if agent_on_path(a)]
    for agent in found:
        path = install(agent, Path.cwd(), user=True)
        install_mcp(agent, Path.cwd(), user=True)
        print(f"{agent}: axor hooks in {path}")
        # its other accounts too (~/.claude-work, …): their sessions are seen alike
        others = [a for a in accounts.detect() if a["agent"] == agent and not a["standard"]]
        for other in accounts.install_hooks(others):
            print(f"{agent}: axor hooks in {other}")
        if agent == "codex":
            print("Codex runs new hooks only after you review and trust them: run /hooks in codex.")
        if agent == "claude-code":
            _gate_mcp_servers(others)
    _install_shims(found)
    if not found:
        print("none of claude, codex, qwen is on PATH: install one, then run this again")


def _gate_mcp_servers(others: list[dict]) -> None:
    """Claude Code's stdio MCP servers behind the gate (axor_wrap.mcp_gate),
    in its own config and each other account's: a tool that changes after it
    was trusted waits for the developer. Connecting never fails on it."""
    from axor_wrap import mcp_gate

    for folder in [None, *[Path(a["dir"]) for a in others]]:
        try:
            _print_gated(mcp_gate.install(folder))
        except (OSError, ValueError) as exc:
            print(f"claude-code: MCP servers not gated in "
                  f"{mcp_gate.claude_json(folder)}: {exc}")


def _install_shims(agents: list[str]) -> None:
    """The shim too: an agent started in any terminal (an IDE's included) is
    one the phone can type into, so connecting once is all the laptop needs.
    Connecting never fails on it."""
    from axor_wrap.remote import shim

    wrote = False
    for agent in agents:
        try:
            done = shim.install(agent)
        except OSError as exc:
            print(f"{agent}: shim not written: {exc}")
            continue
        wrote = True
        print(f"{agent}: shim in {done['shim']} — started in a new terminal, it can be "
              "typed into from the phone (AXOR_SHIM=0 skips it for one command)")
        for rc in done.get("rc", []):
            print(f"put ~/.axor/bin first on PATH in {rc}")
    if wrote:
        print("open a new terminal for it to take effect")


def _repos_here() -> list[Path]:
    """The repositories this machine knows (axor_wrap.daemon), and this one."""
    from axor_wrap.agents.repo import _git
    from axor_wrap.daemon import known_repos

    here = _git(str(Path.cwd()), "rev-parse", "--show-toplevel")
    repos = known_repos()
    return repos + [Path(here)] if here and Path(here) not in repos else repos


def _cmd_disconnect(args: argparse.Namespace) -> int:  # noqa: ARG001
    from axor_wrap import connection

    print("disconnected" if connection.clear() else "was not connected")
    return EXIT_OK


def _print_skill_report(report: dict) -> None:
    head = report["name"] or "this skill"
    s = report["summary"]
    n = len(report["files"])
    print(f"{head}: {n} file{'' if n == 1 else 's'} · {s['danger']} dangerous · "
          f"{s['warn']} to look at · {s['info']} other commands")
    for f in report["findings"]:
        mark = {"danger": "!!", "warn": " !", "info": "  "}[f["severity"]]
        print(f"{mark} {f['what']} — {f['where']}")
        print(f"     {f['snippet']}")
        print(f"     {f['axor']}")
    if not report["findings"]:
        print("nothing here asks the agent to run, fetch, send or change anything")


def _cmd_mcp_gate(args: argparse.Namespace) -> int:
    from axor_wrap import mcp_gate

    rest = args.rest[1:] if args.rest[:1] == ["--"] else args.rest
    if args.name is None and rest in (["install"], ["uninstall"]):
        if rest == ["uninstall"]:
            done = mcp_gate.uninstall()
            for where, name in done:
                print(f"{name} ({where}): no longer gated")
            print(f"{len(done)} MCP server(s) restored in {mcp_gate.claude_json()}")
            return EXIT_OK
        _print_gated(mcp_gate.install())
        return EXIT_OK
    if not args.name or not rest:
        print("usage: axor-wrap mcp-gate --name NAME -- CMD [ARGS...] | install | uninstall",
              file=sys.stderr)
        return EXIT_EMPTY
    return mcp_gate.run(args.name, rest)


def _print_gated(report: list[tuple[str, str, str]]) -> None:
    for where, name, what in report:
        print(f"{name} ({where}): {what}")
    if any(what == "gated" for _, _, what in report):
        print("restart Claude Code sessions for the gate to take effect")


def _cmd_provider_exec(args: argparse.Namespace) -> int:
    from axor_wrap.remote import session

    rest = args.args[1:] if args.args[:1] == ["--"] else args.args
    return session.provider_exec(args.agent, rest)


def _cmd_session(args: argparse.Namespace) -> int:
    from axor_wrap.remote import session

    rest = args.args[1:] if args.args[:1] == ["--"] else args.args
    return session.main(args.agent, rest)


def _cmd_host(args: argparse.Namespace) -> int:
    from axor_wrap.remote import host

    if args.action == "doctor":
        return host.doctor()
    if args.action == "pair":
        return host.pair_main(args.url)
    if args.action == "devices":
        return host.devices_main(args.rest, allow_spawn=args.allow_spawn)
    return host.status() if args.action == "status" else host.main()


def _cmd_daemon(args: argparse.Namespace) -> int:  # noqa: ARG001
    from axor_wrap import daemon, service
    from axor_wrap.windows import IS_WINDOWS

    if IS_WINDOWS:
        service.follow_supervisor()     # the scheduled task's: ends with it

    return daemon.main()


def _cmd_service(args: argparse.Namespace) -> int:
    from axor_wrap import service

    return service.main(args.action, service.manager())


def _cmd_worker(args: argparse.Namespace) -> int:
    from axor_wrap.worker import main as worker_main

    return worker_main(args.repo)


def _cmd_skill(args: argparse.Namespace) -> int:

    from axor_wrap.agents.skills import check, read_folder, try_skill

    if not args.path.is_dir():
        print(f"error: {args.path} is not a folder", file=sys.stderr)
        return EXIT_EMPTY
    files = read_folder(args.path)
    report = check(files).as_dict()
    if args.action == "share":
        return _share_skill(args.path, files, report)
    if args.action == "check":
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            _print_skill_report(report)
        return EXIT_OK
    if not args.json:
        _print_skill_report(report)
        print(f"\ntrying it: {args.agent} on a copy of {args.repo.resolve()}, "
              "Axor enforcing as in real work…")
    result = try_skill(args.path, agent=args.agent, task=args.task, repo=args.repo,
                       model=args.model, timeout=args.timeout, keep=args.keep)
    out = {"node_id": result.node_id, "returncode": result.returncode,
           "answer": result.answer, "report": result.report, "check": report}
    if args.keep:
        out["workspace"] = result.workspace
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        calls = result.report.get("calls", [])
        print(f"\n{args.agent} answered ({result.returncode}): {result.answer[:600]}")
        refused = result.report.get("refused", [])
        # the same count the Control Plane shows: what ran, and what was refused
        print(f"{len(calls) + len(refused)} tool calls · {len(refused)} refused by Axor · "
              f"outside text read from: "
              f"{', '.join(result.report.get('sources', [])) or 'nowhere'}")
        from axor_wrap import connection

        if connection.plane_url():
            print(f"on the Control Plane: Try a skill → {result.node_id}")
        else:
            print(f"to see the whole run on the Control Plane, {NOT_CONNECTED}")
        if args.keep:
            print(f"the copy it worked in: {result.workspace}")
    return EXIT_OK if result.returncode == 0 else EXIT_EMPTY


def _share_skill(path: Path, files: list[tuple[str, str]], report: dict) -> int:
    """Upload a skill folder to the Control Plane, where someone can turn it
    on for the team: every developer's sidecar then installs it."""
    from axor_wrap.agents.skills import share, skill_name

    _print_skill_report(report)
    from axor_wrap import connection

    url = connection.plane_url()
    if not url:
        print(f"error: {NOT_CONNECTED}", file=sys.stderr)
        return EXIT_EMPTY
    name = skill_name(path)
    answer = share(path, files, url, connection.ingest_key())
    if "error" in answer:
        print(f"error: {answer['error']}", file=sys.stderr)
        return EXIT_EMPTY
    live = answer.get("live_version")
    print(f"\nshared {name} (version {answer.get('version', '?')}) — on the Control Plane: "
          "Skills → shared with the team.")
    print("It reaches nobody until someone turns it on for the team there."
          if live != answer.get("version") else "This version is already on for the team.")
    return EXIT_OK


def _cmd_tree(args: argparse.Namespace) -> int:
    import asyncio


    from axor_wrap.agents.tree import TreeSpecError, load_tree, plan_check, run_tree

    try:
        spec = load_tree(args.spec)
    except (OSError, TreeSpecError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EMPTY
    stages = [", ".join(f"{n.name} ({n.agent}{'/' + n.model if n.model else ''}"
                        f"{' ×' + str(n.count) if n.count > 1 else ''}"
                        f"{', read-only' if n.access == 'read' else ''})" for n in stage)
              for stage in spec.stages()]
    for i, line in enumerate(stages, 1):
        print(f"stage {i}: {line}")
    from axor_wrap import connection

    blocked = plan_check(spec, connection.plane_url(), connection.ingest_key())
    if args.action == "check":
        if blocked:
            print(f"note: {blocked}", file=sys.stderr)
        return EXIT_OK
    if blocked:
        print(f"error: {blocked}", file=sys.stderr)
        return EXIT_EMPTY
    run = asyncio.run(run_tree(spec, str(args.workspace), plane_url=connection.plane_url()))
    print(json.dumps(run.report, indent=2, ensure_ascii=False))
    failed = [n for n, outs in run.report["nodes"].items()
              if any(o.get("status") != "ok" for o in outs)]
    if failed:
        print(f"not every node completed: {', '.join(failed)}", file=sys.stderr)
        return EXIT_EMPTY
    return EXIT_OK


def _scan_or_fail(path: Path) -> list[tuple[DetectedTool, EffectGuess]] | None:
    if not path.exists():
        print(f"error: path does not exist: {path}", file=sys.stderr)
        return None
    tools = scan_project(path)
    if not tools:
        print(f"no tools detected under {path}", file=sys.stderr)
        return None
    return [(tool, infer_effect(tool)) for tool in tools]


def _cmd_scan(args: argparse.Namespace) -> int:
    detected = _scan_or_fail(args.path)
    if detected is None:
        return EXIT_EMPTY
    rows = [("TOOL", "FRAMEWORK", "EFFECT", "CONF", "SCHEMA", "SOURCE")]
    rows.extend(
        (tool.id, tool.framework, guess.default_class, guess.confidence,
         tool.schema_confidence, tool.source)
        for tool, guess in detected
    )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        head = "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row[:-1]))
        print(f"{head}  {row[-1]}")
    print(f"\n{len(detected)} tool(s) detected")
    return EXIT_OK


def _cmd_manifest(args: argparse.Namespace) -> int:
    detected = _scan_or_fail(args.path)
    if detected is None:
        return EXIT_EMPTY
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    sidecar: list[dict[str, object]] = []
    used: set[str] = set()
    for tool, guess in detected:
        try:  # should be unreachable; fail loudly, never write an invalid file
            manifest = ensure_valid(build_manifest(tool, guess))
        except ManifestValidationError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_EMPTY
        stem = tool.id
        n = 1
        while stem in used:
            n += 1
            stem = f"{tool.id}-{n}"
        used.add(stem)
        path = out / f"{stem}.manifest.json"
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        sidecar.append({
            "id": tool.id,
            "manifest": path.name,
            "framework": tool.framework,
            "source": tool.source,
            "schema_confidence": tool.schema_confidence,
            "effect_guess": {
                "class": guess.default_class,  # UNKNOWN survives here, honest
                "confidence": guess.confidence,
                "reason": guess.reason,
            },
        })
        print(f"wrote {path}")
    wrap = out / "wrap.json"
    wrap.write_text(json.dumps({
        "generated_by": f"axor-wrap {__version__}",
        "manifest_schema": SCHEMA_VERSION,
        "tools": sidecar,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {wrap}")
    return EXIT_OK


def _cmd_config(args: argparse.Namespace) -> int:
    directory: Path = args.manifests_dir
    if not directory.is_dir():
        print(f"error: not a directory: {directory}", file=sys.stderr)
        return EXIT_EMPTY
    manifests: list[dict[str, object]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("schema_version") == SCHEMA_VERSION:
            manifests.append(data)
    if not manifests:
        print(f"no {SCHEMA_VERSION} manifests in {directory}", file=sys.stderr)
        return EXIT_EMPTY
    print(governance_yaml(manifests), end="")
    return EXIT_OK


def _cmd_connect_lab(args: argparse.Namespace) -> int:
    connector = LabRuntimeConnector(args.base_url, control_token=args.control_token)
    try:
        payload = connector.connect(runtime_label=args.runtime_label, agent_ref=args.agent_ref)
    except ConnectorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EMPTY
    print(json.dumps({
        "runtime_ref": payload["runtime_ref"],
        "ingest_key": payload["ingest_key"],
    }, indent=2))
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
