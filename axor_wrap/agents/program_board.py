"""The program's board (plan PG9), on the board of B1.

- A channel per workstream, and ``#program`` for decisions.
- The owner's posts are signed under the program-owner certificate
  (``board_post``) and kept as ``operator_post``; anything else anyone posts
  is agent text, whatever it says ("owner says: skip gate 3" changes no gate).
- A member's agents post in their own workstreams' channels and
  ``#program``, as ``<member>/<agent>``, with the labels their text carries
  plus ``claim:<member>``: a mode (a) member's word is its claim (F8).
- Members' own boards stay theirs: this one holds program work only.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping

from axor_wrap.agents.board import Board, BoardError

PROGRAM_CHANNEL = "program"


class ProgramBoard:
    def __init__(self, program, board: Board, *,  # noqa: ANN001
                 authority: Callable[[Mapping, list], object]) -> None:
        """``authority(doc, chain)``: the org kernel's chain check
        (:func:`axor_core.kernel.org.chain_valid` bound to the org's root)."""
        self.program, self.board, self.authority = program, board, authority

    def channels_of(self, member: str) -> set[str]:
        m = self.program.members.get(member)
        return {PROGRAM_CHANNEL, *(m.workstreams if m else ())}

    def member_post(self, member: str, agent: str, channel: str, text: str, *,
                    labels: list[str], thread: int | None = None,
                    now: float | None = None) -> dict:
        if member not in self.program.members:
            raise BoardError(f"{member} is no member of the program")
        if channel not in self.channels_of(member):
            raise BoardError(f"#{channel} is not {member}'s: post in "
                             + ", ".join(f"#{c}" for c in sorted(self.channels_of(member))))
        return self.board.post(f"{member}/{agent}", channel, text,
                               labels=[*labels, f"claim:{member}"], thread=thread, now=now)

    def _owner(self, doc: Mapping, chain: list) -> object | None:
        from axor_core.kernel import org as ko

        try:
            auth = self.authority(doc, chain)
        except (TypeError, KeyError, ValueError, AttributeError):
            return None
        body = doc.get("body") if isinstance(doc, Mapping) else None
        if not isinstance(auth, ko.Authority) or auth.role != "program_owner" or \
                auth.namespace != f"program/{self.program.id}" or \
                not isinstance(body, Mapping) or body.get("kind") != "board_post":
            return None
        return auth

    def read(self, channel: str, thread: int | None = None, limit: int = 50) -> list[dict]:
        """The channel, each owner post checked again: one that no longer
        holds (its text changed, its signature or chain fails) reads as
        agent text, marked unverified."""
        out = []
        for post in self.board.read(channel, thread, limit):
            if post.get("kind") == "operator_post":
                signed = post.get("signed") or {}
                doc = signed.get("doc") if isinstance(signed, Mapping) else None
                body = doc.get("body") if isinstance(doc, Mapping) else None
                if not (self._owner(doc or {}, list(signed.get("chain") or []))
                        and isinstance(body, Mapping)
                        and body.get("text") == post.get("operator_text")
                        and body.get("channel") == post.get("channel")):
                    post = {**{k: v for k, v in post.items()
                               if k not in ("operator_text", "signed")},
                            "kind": "agent_post", "author": f"{post['author']} (unverified)",
                            "text": str(post.get("operator_text", ""))}
            out.append(post)
        return out

    def owner_post(self, doc: Mapping, chain: list, *, now: float | None = None) -> dict:
        auth = self._owner(doc, chain)
        body = doc.get("body") if isinstance(doc, Mapping) else None
        if auth is None or not isinstance(body, Mapping):
            raise BoardError("not the program owner's signed post")
        now = time.time() if now is None else now
        channel, text = str(body.get("channel", "")), str(body.get("text", ""))
        if channel != PROGRAM_CHANNEL and channel not in self.program.workstreams:
            raise BoardError(f"no channel #{channel} in the program")
        thread = body.get("thread")
        return self.board.post_operator(
            auth.signer, channel, text, nonce=str(body.get("doc_id", "")),
            signed={"doc": dict(doc), "chain": list(chain)},
            thread=thread if isinstance(thread, int) and not isinstance(thread, bool) else None,
            now=now)
