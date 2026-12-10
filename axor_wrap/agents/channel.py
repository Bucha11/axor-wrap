"""Who is on the other end of the sidecar's socket (axor-core plan G6).

A tree node's identity used to be what its hook said: ``AXOR_NODE_ID`` in the
hook's environment. The agent's own shell has that environment too, so a model
in one node could speak to the sidecar as another — report calls it never ran,
or lift a pause the tree put on it.

The channel is authenticated by something the model cannot read or set: the
operating system's account of which process connected (``SO_PEERCRED`` on
Linux, ``LOCAL_PEERPID`` on macOS). The orchestrator starts each node's CLI
held, registers its pid with the sidecar under the tree run's key (HMAC, the
key registered before any node of the run spoke), and only then lets it run.
A hook event is that node's when the connecting process descends from that
pid — whatever the event says about itself.

What this does not do: tell a node's hook apart from the node's own shell.
Both descend from the node's CLI. A node can still add facts about ITSELF
(a call it did not make); acceptance never reads them (plan E3 — the parent
runs the eval itself).
"""
from __future__ import annotations

import hashlib
import hmac
import socket
import struct
import subprocess
import sys

MAX_DEPTH = 64

# Started in place of the agent CLI: waits for one byte on stdin (the
# orchestrator's go, sent once the pid is registered), then becomes the CLI.
# exec keeps the pid, so the pid registered is the CLI's own.
SHIM = (
    "import os, sys\n"
    "sys.stdin.buffer.read(1)\n"
    "fd = os.open(os.devnull, os.O_RDONLY)\n"
    "os.dup2(fd, 0)\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


def supported() -> bool:
    return sys.platform.startswith("linux") or sys.platform == "darwin"


def peer_pid(sock: socket.socket | None) -> int | None:
    """The pid of the process on the other end of a unix socket, or None."""
    if sock is None:
        return None
    try:
        if sys.platform.startswith("linux"):
            raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                  struct.calcsize("3i"))
            pid, _uid, _gid = struct.unpack("3i", raw)
            return pid or None
        if sys.platform == "darwin":
            # SOL_LOCAL = 0, LOCAL_PEERPID = 2
            raw = sock.getsockopt(0, 2, struct.calcsize("i"))
            return struct.unpack("i", raw)[0] or None
    except OSError:
        return None
    return None


def parent_pid(pid: int) -> int | None:
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
        except OSError:
            return None
        # the command name is in parentheses and may contain anything
        fields = stat[stat.rfind(")") + 2:].split()
        try:
            return int(fields[1])
        except (IndexError, ValueError):
            return None
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=2)
        return int(out.stdout.strip()) if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def ancestry(pid: int | None) -> list[int]:
    """``pid`` and its ancestors, nearest first (init excluded)."""
    out: list[int] = []
    while pid and pid > 1 and len(out) < MAX_DEPTH and pid not in out:
        out.append(pid)
        pid = parent_pid(pid)
    return out


def _body(tree_run: str, node_id: str, pid: int, swarm: str) -> bytes:
    return f"axor-node\n{tree_run}\n{node_id}\n{pid}\n{swarm}".encode()


def sign_node(key: bytes, tree_run: str, node_id: str, pid: int, swarm: str) -> str:
    return hmac.new(key, _body(tree_run, node_id, pid, swarm), hashlib.sha256).hexdigest()


def verify_node(key: bytes, tree_run: str, node_id: str, pid: int, swarm: str,
                mac: str) -> bool:
    return hmac.compare_digest(sign_node(key, tree_run, node_id, pid, swarm), mac or "")


def sign_hold(key: bytes, tree_run: str, node_ids: list[str], state: str) -> str:
    body = "axor-hold\n" + tree_run + "\n" + state + "\n" + "\n".join(sorted(node_ids))
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def verify_hold(key: bytes, tree_run: str, node_ids: list[str], state: str,
                mac: str) -> bool:
    return hmac.compare_digest(sign_hold(key, tree_run, node_ids, state), mac or "")


__all__ = ["SHIM", "supported", "peer_pid", "parent_pid", "ancestry", "sign_node",
           "verify_node", "sign_hold", "verify_hold"]
