"""An agent's leash: it ends with the host that started it.

The host starts each agent as ``python -m axor_wrap.swarm.leash <host pid>
-- <argv>``, leader of a process group of its own. The leash runs the agent
in that group and exits with its code. If the host dies (killed, crashed,
its machine's supervisor gone), nobody holds the agent's lease any more:
the leash ends the whole group — the agent and whatever it started — so no
agent works on unheard and unstoppable.

A SIGTERM sent to the group reaches the agent directly; the leash itself
waits for the agent to go, so a host that escalates to SIGKILL after a
grace period still finds the group there to kill.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys

POLL = 0.5          # seconds between looks at the host
GRACE = 5.0         # after a SIGTERM to the group, before SIGKILL


def _host_gone(host: int) -> bool:
    if os.getppid() != host:
        return True                  # re-parented: the host is gone
    try:
        os.kill(host, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _end_group(child: subprocess.Popen) -> None:
    try:
        os.killpg(0, signal.SIGCONT)            # a paused agent cannot exit
        os.killpg(0, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(GRACE)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(0, signal.SIGKILL)            # takes the leash too
    except ProcessLookupError:
        pass


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: python -m axor_wrap.swarm.leash <host pid> -- <command…>",
              file=sys.stderr)
        return 2
    host = int(argv[0])
    # the group's SIGTERM is for the agent: the leash stays to see it out
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(argv[2:], preexec_fn=lambda: signal.signal(  # noqa: S603, PLW1509
        signal.SIGTERM, signal.SIG_DFL))
    while True:
        try:
            return child.wait(POLL)
        except subprocess.TimeoutExpired:
            pass
        if _host_gone(host):
            _end_group(child)
            return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
