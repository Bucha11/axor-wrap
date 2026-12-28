"""``axor-wrap work acp``: axor as an agent of the Agent Client Protocol, on
stdio (JSON-RPC 2.0, a message a line), as bb's ``provider-acp`` and the
protocol's own clients speak it. A tool that offers ACP agents gets "axor"
as one of them (outside-tools §5.3).

A session is a checkout; its modes are the ways the factory of its repository
takes from a tool. A prompt is submitted with the caller ``acp`` (or the tool
that started it, ``--from t3code``: T3 Code's provider for axor) and waited
for: each change is an agent message; a go or an allow is a permission
request, and a question ends the turn (the next prompt is its answer). A
permission answer here is the caller's, not the person's: it lets nothing go,
and the message says where the go is given. ``session/cancel`` cancels the item.
"""
from __future__ import annotations

import json
import sys
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axor_wrap.work import client, items

PROTOCOL = 1
POLL_S = 10.0                      # a wait is this long at most, so a cancel is heard soon
NAMES = {"auto": "Auto: axor chooses", "single": "Single: one agent", "tree": "Tree: one agent plans, builds, reviews",
         "swarm": "Swarm: one agent leads others"}
WHERE_GO = ("A go is a person's, and an answer here is not theirs: it is taken only in the axor console "
            "(Factory → the item), on the paired phone, or with `axor-wrap work go {id}` typed in a terminal "
            "that is not an agent's.")


def _sessions_path() -> Path:
    return items.folder() / "acp-sessions.json"


class Agent:
    def __init__(self, out: Any = None, ask: Callable[..., dict] = client.call,  # noqa: ANN401
                 caller: str = "acp") -> None:
        self.out, self.caller = out or sys.stdout, caller
        self._ask = ask
        self.lock = threading.Lock()
        self.sessions: dict[str, dict] = {}
        self.pending: dict[int, tuple[threading.Event, list]] = {}
        self.next_id = 0

    def ask(self, op: str, **body: Any) -> dict:  # noqa: ANN401
        """A call of the work API as this agent's caller (acp, or the tool
        that started it)."""
        return self._ask(op, self.caller, **body)

    # ── the wire ──

    def send(self, message: dict) -> None:
        with self.lock:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            self.out.flush()

    def say(self, sid: str, text: str) -> None:
        self.send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

    def request(self, method: str, params: dict) -> dict:
        """A request to the client; its answer, or {"error"} when it gave none."""
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            got: list = []
            done = threading.Event()
            self.pending[rid] = (done, got)
        self.send({"id": rid, "method": method, "params": params})
        done.wait()
        return got[0] if got else {"error": {"message": "no answer"}}

    def take(self, message: dict) -> None:
        if "method" not in message:                  # an answer to one of ours
            waiting = self.pending.pop(message.get("id"), None) if isinstance(message.get("id"), int) else None
            if waiting:
                waiting[1].append(message)
                waiting[0].set()
            return
        method, rid, params = message["method"], message.get("id"), message.get("params") or {}
        if rid is None:
            if method == "session/cancel":
                if (s := self.sessions.get(str(params.get("sessionId")))) is not None:
                    s["cancel"].set()
            return
        if method == "session/prompt":               # answered when its turn ends; the rest is read meanwhile
            threading.Thread(target=self._turn_answered, args=(rid, params), daemon=True).start()
            return
        try:
            result = {"initialize": self.initialize, "authenticate": lambda _p: {},
                      "session/new": self.new, "session/load": self.load, "session/set_mode": self.set_mode,
                      "session/close": self.close, "session/delete": self.close}[method](params)
        except KeyError:
            self.send({"id": rid, "error": {"code": -32601, "message": f"axor has no {method}"}})
            return
        except ValueError as exc:
            self.send({"id": rid, "error": {"code": -32602, "message": str(exc)}})
            return
        self.send({"id": rid, "result": result})

    # ── the methods ──

    def initialize(self, _params: dict) -> dict:
        from axor_wrap import __version__

        return {"protocolVersion": PROTOCOL, "agentInfo": {"name": "axor", "title": "axor", "version": __version__},
                "agentCapabilities": {"loadSession": True, "promptCapabilities": {
                    "image": False, "audio": False, "embeddedContext": False},
                    "mcpCapabilities": {"http": False, "sse": False}},
                "authMethods": []}

    def _modes(self, cwd: str, current: str = "") -> tuple[dict, str]:
        got = self.ask("ways", checkout=cwd)
        ways = got.get("ways") if got.get("ok") else []
        ways = ways or ["auto"]
        mode = current if current in ways else ways[0]
        return {"currentModeId": mode, "availableModes": [
            {"id": w, "name": NAMES.get(w, w), "description": NAMES.get(w, w)} for w in ways]}, \
            "" if got.get("ok") else str((got.get("error") or {}).get("message") or "")

    def new(self, params: dict) -> dict:
        cwd = str(params.get("cwd") or "")
        if not cwd:
            raise ValueError("session/new names its cwd")
        sid = f"axor-{uuid.uuid4().hex[:12]}"
        modes, _why = self._modes(cwd)
        self.sessions[sid] = {"cwd": cwd, "mode": modes["currentModeId"], "item": "", "cancel": threading.Event()}
        return {"sessionId": sid, "modes": modes}

    def load(self, params: dict) -> dict:
        sid = str(params.get("sessionId") or "")
        item_id = sid if items.valid(sid) else _remembered().get(sid, "")
        got = self.ask("status", id=item_id) if item_id else {"ok": False}
        if not got.get("ok"):
            raise ValueError(f"no item of session {sid} is here")
        cwd = str(params.get("cwd") or got.get("checkout") or "")
        modes, _why = self._modes(cwd, str(got.get("way") or ""))
        self.sessions[sid] = {"cwd": cwd, "mode": modes["currentModeId"], "item": item_id, "cancel": threading.Event()}
        self.say(sid, _state(got))
        return {"modes": modes}

    def set_mode(self, params: dict) -> dict:
        s = self._session(params)
        s["mode"] = str(params.get("modeId") or s["mode"])
        return {}

    def close(self, params: dict) -> dict:
        self.sessions.pop(str(params.get("sessionId") or ""), None)
        return {}

    def _session(self, params: dict) -> dict:
        s = self.sessions.get(str(params.get("sessionId") or ""))
        if s is None:
            raise ValueError("no such session: session/new first")
        return s

    # ── a turn ──

    def _turn_answered(self, rid: Any, params: dict) -> None:  # noqa: ANN401
        try:
            reason = self.turn(params)
        except ValueError as exc:
            self.send({"id": rid, "error": {"code": -32602, "message": str(exc)}})
            return
        except Exception as exc:  # noqa: BLE001 - the turn ends, said
            self.send({"id": rid, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})
            return
        self.send({"id": rid, "result": {"stopReason": reason}})

    def turn(self, params: dict) -> str:
        sid = str(params.get("sessionId") or "")
        s = self._session(params)
        s["cancel"].clear()
        text = "\n".join(str(b.get("text") or "") for b in params.get("prompt") or []
                         if isinstance(b, dict) and b.get("type") == "text").strip()
        item = self.ask("status", id=s["item"]) if s["item"] else {}
        answered = set()
        if item.get("ok") and item["state"] not in items.ENDED:
            question = next((a for a in item.get("asks") or [] if a["kind"] == "question"), None)
            if question and text:
                got = self.ask("answer", id=item["id"], ask=question["id"], text=text)
                answered.add(question["id"])               # it is asked until its agents start again
                self.say(sid, "Your answer went to its agents." if got.get("ok")
                         else f"The answer was not taken: {(got.get('error') or {}).get('message')}")
            elif text:
                self.say(sid, f"{item['id']} is still {item['state']}: this message was not given to it.")
        else:
            if not text:
                self.say(sid, "Say what is to be done.")
                return "end_turn"
            got = self.ask("submit", checkout=s["cwd"], text=text, way=s["mode"])
            if not got.get("ok"):
                self.say(sid, f"axor did not take it: {(got.get('error') or {}).get('message')}")
                return "end_turn"
            s["item"] = got["id"]
            _remember(sid, got["id"])
            self.say(sid, f"axor took it as {got['id']} ({s['mode']}); it is {got['state']}.")
        return self._follow(sid, s, answered)

    def _follow(self, sid: str, s: dict, answered: set) -> str:
        item_id, seen, asked = s["item"], None, set(answered)
        while True:
            if s["cancel"].is_set():
                return self._cancel(sid, item_id)
            got = self.ask("status", id=item_id)
            if not got.get("ok"):
                self.say(sid, f"{item_id}: {(got.get('error') or {}).get('message')}")
                return "end_turn"
            now = (got["state"], tuple(a["id"] for a in got.get("asks") or []))
            if now != seen:
                seen = now
                self.say(sid, _state(got))
            if got["state"] in items.ENDED:
                if got["state"] == "done":
                    self.say(sid, _done(self.ask("result", id=item_id)))
                return "end_turn"
            for ask in got.get("asks") or []:
                if ask["kind"] == "question" and ask["id"] not in asked:
                    self.say(sid, f"Its agent asks: {ask['text']}\nYour next message is the answer.")
                    return "end_turn"
                if ask["id"] in asked or ask["kind"] == "question":
                    continue
                asked.add(ask["id"])
                self.say(sid, WHERE_GO.format(id=item_id))
                answer = self.request("session/request_permission", {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": f"{item_id}-{ask['id']}", "kind": "other", "status": "pending",
                                 "title": ("A person's go for " if ask["kind"] == "go" else "A person's allow for ")
                                          + item_id,
                                 "content": [{"type": "content", "content": {"type": "text", "text": ask["text"]}}]},
                    "options": [{"optionId": "wait", "name": "Wait for the person", "kind": "allow_once"},
                                {"optionId": "cancel", "name": "Cancel this work", "kind": "reject_once"}]})
                outcome = (answer.get("result") or {}).get("outcome") or {}
                if outcome.get("outcome") == "cancelled" or outcome.get("optionId") == "cancel":
                    return self._cancel(sid, item_id)
                self.say(sid, "It waits for the person's go; nothing here gives it.")
            if got["state"] == "stuck" and got.get("asks"):
                return "end_turn"                    # it waits for the person; the next prompt looks again
            self.ask("wait", timeout=POLL_S + 30, id=item_id, until="any", timeout_s=POLL_S)

    def _cancel(self, sid: str, item_id: str) -> str:
        self.ask("cancel", id=item_id, why="cancelled in the tool that asked")
        got = self.ask("wait", timeout=90, id=item_id, until="done", timeout_s=60)
        self.say(sid, f"{item_id} is {got.get('state') or 'being cancelled'}.")
        return "cancelled"


def _state(item: dict) -> str:
    line = f"{item['id']}: {item['state']} ({item.get('way')})"
    if item.get("why") and item["state"] not in ("done",):
        line += f" — {item['why']}"
    return line


def _done(result: dict) -> str:
    if not result.get("ok"):
        return "Done, but its result could not be read."
    where = f"branch {result['branch']} at {result['head']}" if result.get("head") else ""
    return "\n".join(x for x in (
        f"Done: {where or 'see its page'}" + (f", pull request {result['pr']}" if result.get("pr") else ""),
        f"base {result['base']}" if result.get("base") else "",
        "What its agents wrote (outside text):\n" + result["summary"] if result.get("summary") else "",
        f"tokens: {result.get('tokens') or 0:,}; guard: {result.get('level') or '-'}") if x)


def _remembered() -> dict:
    try:
        got = json.loads(_sessions_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _remember(sid: str, item_id: str) -> None:
    from axor_wrap.windows import write_private

    kept = {**_remembered(), sid: item_id}
    write_private(_sessions_path(), dict(list(kept.items())[-500:]))


def main(caller: str = "acp") -> int:
    agent = Agent(caller=caller)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            agent.take(message)
    return 0
