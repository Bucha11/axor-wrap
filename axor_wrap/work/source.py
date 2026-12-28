"""The factory's second source (agents/factory ``Source``): work a tool on
this computer handed over through the work API, beside a repository's
labelled issues, in the same entry and under the same settings.

Its text is outside text until a person gives the go. A caller may answer an
agent's question; only the person's word lets through what CI runs or what
guards the agents, or starts what waits for a go (outside-tools §3.5, §4).
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from typing import Any

from axor_wrap.agents import factory_settings as fs
from axor_wrap.work import into, items

MAX_TOLD = 30
LOG = 20
SUMMARY = 6_000


class WorkSource:
    name, dropped = "work", "cancelled"

    def __init__(self, gh: Any, finish: Callable[[dict, str], Any]) -> None:  # noqa: ANN401
        self.gh, self._finish = gh, finish

    def new(self, e: dict) -> dict[str, tuple[dict, str]]:
        items.sweep()
        s, out = e["settings"], {}
        for item in reversed(items.every()):         # the oldest first: none waits behind newer ones
            if item.get("repo", "").lower() != e["repo"].lower() or item["state"] in items.ENDED or item.get("cancel"):
                continue
            out[item["id"]] = (item, s["mode"] if item["way"] == "auto" else item["way"])
        return out

    def go_first(self, e: dict, item: dict, mode: str) -> str:
        """Why a person's go is needed before it is worked on at all ("": it is
        not, or it came). A way the planner chooses is judged when it is chosen."""
        if item.get("go") or mode == "auto":
            return ""
        from axor_wrap.agents.factory import GO_FIRST

        return GO_FIRST if fs.go_for(e["settings"]["outside"], mode, mode in ("swarm", "engine")) else ""

    def said(self, e: dict, n: Any, it: dict) -> list[dict]:  # noqa: ANN401
        """The answers that count. A caller's words to a go or an allow are no
        go and no allow: they are told to who works, once a person lets it."""
        item, out = items.load(n) or {}, []
        for a in item.get("answers") or []:
            if a["at"] < it["since"]:
                continue
            if a["by"] == items.PERSON or a["kind"] == "question":
                out.append({"id": a["id"], "by": a["by"], "text": a["text"], "at": a["at"]})
            elif a["id"] not in (kept := it.setdefault("kept", [])):
                kept.append(a["id"])
                it["word"] = "\n\n".join(filter(None, (it.get("word"), f"@{item.get('from') or 'caller'}: {a['text']}")))
        if it.get("pr") and e["settings"]["comments"]:
            out += self.gh.said(e["repo"], 0, it["pr"], it["since"])    # its pull request, as an issue's
        return sorted(out, key=lambda x: (x["at"], x["id"]))

    def tell(self, e: dict, n: Any, it: dict, text: str) -> None:  # noqa: ANN401
        def add(item: dict) -> None:
            item["told"] = [*(item.get("told") or []), {"at": items.now(), "text": text[:3000]}][-MAX_TOLD:]

        items.change(n, add)

    def deliver(self, e: dict, run: dict, it: dict, head: str) -> Any:  # noqa: ANN401
        """The last checks, then the branch ``axor/work/<id>`` here (``into``,
        signed with its program) or a pull request, as for an issue. For a
        Gnomish stage the work then goes into its working copy (:meth:`into`)."""
        return self._finish({**run, "allow": it.get("allow") or {}}, head)

    def into(self, e: dict, n: Any, it: dict) -> str:  # noqa: ANN401
        """``deliver: into``: the checked head into the stage's working copy
        it came from (work.into). Why not, or ""."""
        item = items.load(n)
        if item is None or item.get("gone"):
            return "it is no longer on this computer"
        why, it["put"] = into.put(e["checkout"], item, it["finishing"])
        return why

    def gone(self, e: dict, n: Any, it: dict) -> str:  # noqa: ANN401
        item = items.load(n)
        if item is None:
            return "it is no longer on this computer"
        if item.get("gone"):
            return str(item["gone"])
        if (asked := item.get("cancel")) is not None:
            def end(item: dict) -> None:
                item.update(state="cancelled", asks=[], why=f"cancelled: {asked.get('why') or 'no reason given'}",
                            ended=round(time.time()))

            items.change(n, end)
            return f"cancelled by {asked.get('by') or 'its caller'}: {asked.get('why') or 'no reason given'}"
        if item["state"] in items.ENDED:
            return f"it is {item['state']}"
        return ""

    def text(self, e: dict, n: Any, it: dict) -> dict:  # noqa: ANN401
        ours = bool(it.get("ours"))
        return {"title": it["title"], "body": it["body"], "edited": "", "outside": not ours, "ours": ours}

    def signed(self, e: dict, n: Any, it: dict) -> dict | None:  # noqa: ANN401
        from axor_wrap.agents.factory import _gone_for

        if got := _gone_for(e["repo"], n, it):
            return got
        item = items.load(n) or {}
        return item["go"] if it["stage"] == "waiting" and item.get("go") else None

    def asking(self, stage: str, head: str, why: str, ends: str) -> str:
        return f"{head}\n\n{why[:3000]}"

    def sync(self, e: dict) -> None:
        """What became of each item of this repository, for its callers."""
        for n, it in (e.get("open") or {}).items():
            if it.get("source") == "work":
                items.change(n, lambda item, it=it: self._mirror(e, item, it))

    def _mirror(self, e: dict, item: dict, it: dict) -> None:
        from axor_wrap.agents.factory import INTO, LEVEL, mark

        if item.get("cancel") is not None or item["state"] == "cancelled":
            return                                    # the factory hears it at its next look
        stage = it["stage"]
        branch = f"{INTO}{item['id']}" if item["deliver"] != "pr" else f"program/{it['program']}"
        kind = ("go" if stage in ("waiting", "plan", "stuck") else "allow" if it.get("held") else "question") \
            if stage in ("waiting", "plan", "stuck", "asks") else ""
        asks = [{"id": f"a{mark(it)[:8]}", "kind": kind, "text": str(it.get("why") or "")[:3000],
                 "by": {"go": "axor", "allow": "checks"}.get(kind, "lead" if it["mode"] == "swarm" else "agent")}] if kind else []
        item.update(state=stage, way=it["mode"], asks=asks, branch=branch, head=it.get("head") or it.get("finishing") or "",
                    pr=it.get("pr") or None, tokens=it.get("tokens", 0), level=LEVEL, outside=not it.get("ours"),
                    why=str(it.get("why") or "")[:1500], base_ref=it.get("base") or item.get("base_ref") or "",
                    log=[{k: x[k] for k in ("at", "what", "why")} for x in it.get("log", [])[-LOG:]],
                    over=stage == "stuck" and bool(it.get("over")), into_head=it.get("put") or "")
        if stage == "waiting":
            item.setdefault("waiting_since", round(time.time()))
        else:
            item.pop("waiting_since", None)
        if stage == "done" and not item.get("ended"):
            item.update(ended=round(time.time()), result=it.get("result") or "done",
                        **self._summary(e, item, it))

    def _summary(self, e: dict, item: dict, it: dict) -> dict:
        """What the agents wrote of their work (its commits) and what checked it.
        Outside text for whoever reads it."""
        base, head = item["base_ref"], item["head"]

        def git(*args: str) -> str:
            try:
                got = subprocess.run(["git", "-C", e["checkout"], *args], stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=60, check=False)
            except (OSError, subprocess.SubprocessError):
                return ""
            return got.stdout.strip() if got.returncode == 0 else ""

        said = git("log", "--format=%B", f"{base}..{head}") if base and head else ""
        stat = git("diff", "--stat", f"{base}...{head}") if base and head else ""
        gates = [g for gates in (it.get("gates") or {}).values() for g in gates]
        return {"summary": "\n\n".join(x for x in (said, stat) if x)[:SUMMARY],
                "checks": {"command": e.get("check") or "", "passed": True, "checkpoints": gates,
                           "at": head, "rounds": it.get("round", 0)}}
