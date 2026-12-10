"""The swarm's relay boxes on the plane (control plane routers/swarms_api).

Every party dials out: the controller, the client's signer and each host post
to a named box and read the boxes addressed to them. The plane only carries;
what it carries that has effects is signed by the client's signer, and the
host verifies it.
"""
from __future__ import annotations

from collections.abc import Callable

Http = Callable[[str, str, dict | None], dict]


class Relay:
    def __init__(self, http: Http, swarm: str) -> None:
        self.http, self.swarm = http, swarm
        self._after: dict[str, int] = {}

    def _path(self, tail: str) -> str:
        return f"/v1/swarms/{self.swarm}/{tail}"

    def send(self, box: str, body: dict) -> None:
        self.http("POST", self._path(f"mail/{box}"), body)

    def receive(self, box: str) -> list[dict]:
        """New messages in ``box`` since the last read. Raises when the plane
        cannot be reached — callers treat that as "the plane is down"."""
        after = self._after.get(box, 0)
        got = self.http("GET", self._path(f"mail/{box}?after={after}"), None)
        msgs = got.get("messages") or []
        if msgs:
            self._after[box] = max(m["seq"] for m in msgs)
        elif int(got.get("last", 0)) < after:
            self._after[box] = 0           # the plane restarted: its boxes are new
        return [m["body"] for m in msgs]

    def spec(self) -> dict:
        return self.http("GET", self._path("spec"), None)

    def report(self, body: dict) -> None:
        self.http("POST", self._path("report"), body)


__all__ = ["Http", "Relay"]
