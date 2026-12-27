"""What the sidecar believes of the Control Plane once its org root is pinned.

With no org root pinned on this machine (the open posture) the sidecar takes
the plane's word, as before. With one (``axor-wrap connect --org-root <fp>``
or ``AXOR_ORG_ROOT``: the fingerprint of the org's genesis, compared with axor
Keys or the printed kit — never taken from the plane), the plane is a
messenger (plan O1):

* **what narrows is taken unsigned** — a skill turned off, the team's brake, a
  pause or stop. A compromised plane can at worst withhold one;
* **what widens needs a chain to the root and fresh word from the org** — the
  team's rules and skills come only from a ``coding_policy`` signed under a
  valid certificate chain, applied when the org's freshness is young, names a
  CRL this machine holds, and the namespace's heads name exactly that
  document. Once applied it stands while freshness is stale; a new version
  waits;
* **operators are certificates** — the keys a command, a note or an "allow
  once" is checked against are the leaves of operator certificates whose chain
  holds now; a new one is accepted only with fresh word from the org;
* **what goes into the agent's context unsigned is outside text**.

The machine's memory (:class:`OrgTrust`) only moves forward: the root versions
and when it first saw each, the CRL it holds, the highest ``seq`` per document
and the highest ``crl_seq`` it was told of. A plane serving older documents
meets refusal, never trust.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ENV_ROOT = "AXOR_ORG_ROOT"
log = logging.getLogger("axor.wrap.agents.signed")


def org_root() -> str:
    """The pinned genesis fingerprint: the environment, else the saved
    connection; "" when none (the open posture)."""
    raw = (os.environ.get(ENV_ROOT) or "").strip()
    if raw:
        # set but not a fingerprint: pinned to nothing that holds — never open
        return normalize_root(raw) or raw
    from axor_wrap import connection

    return str(connection.load().get("org_root") or "")


def policy_namespace() -> str:
    """Where this machine takes its team's coding policy from: the saved
    connection's choice, else the org's."""
    from axor_wrap import connection

    return str(connection.load().get("policy_namespace") or "org")


def _canonical(value: Any) -> bytes:  # noqa: ANN401
    from axor_core.kernel.jcs import canonicalize

    return canonicalize(value)


def verify(keys: dict[str, str], statement: Any) -> dict | None:  # noqa: ANN401
    """The signed payload of ``{"payload", "operator", "sig"}`` when an
    operator in ``keys`` signed exactly it; else None."""
    if not keys or not isinstance(statement, dict):
        return None
    payload, operator, sig = (statement.get("payload"), statement.get("operator"),
                              statement.get("sig"))
    pubkey = keys.get(str(operator)) if operator else None
    if not isinstance(payload, dict) or not pubkey or not isinstance(sig, str):
        return None
    from axor_wrap.plane.session import _verify_ed25519

    try:
        message = _canonical(payload)
    except Exception:  # noqa: BLE001 - a payload JCS refuses is not signed
        return None
    return payload if _verify_ed25519(pubkey, message, sig) else None


def bundle_digest(files: list[dict]) -> str:
    """What a team skill's files hash to — the value a signed policy names.
    The backend computes the same (axor_backend.routers.coding_api)."""
    rows = sorted(({"path": str(f.get("path", "")), "content": str(f.get("content", ""))}
                   for f in files if isinstance(f, dict)), key=lambda f: f["path"])
    return hashlib.sha256(_canonical({"files": rows})).hexdigest()


def _both_off(a: Any, b: dict) -> dict:  # noqa: ANN401
    """What either turned off stays off."""
    a = a if isinstance(a, dict) else {}
    return {k: sorted({*(x for x in a.get(k) or [] if isinstance(x, str)),
                       *(x for x in b.get(k) or [] if isinstance(x, str))})
            for k in ("off", "regions_off")}


def signed_note(keys: dict[str, str], note: dict, node_id: str) -> bool:
    """Whether an operator signed exactly this note, to this session."""
    payload = verify(keys, note.get("signed"))
    return bool(payload) and payload.get("kind") == "note" \
        and payload.get("node_id") == node_id and payload.get("text") == note.get("text")


def allow_once(keys: dict[str, str], statement: Any, node_id: str,  # noqa: ANN401
               *, signed_posture: bool) -> dict | None:
    """The developer's "allow once" for one refused call of this session:
    ``{kind: allow_once, node_id, ask_id, tool, args_hash, rule, expires_ts}``.
    It widens, so in the signed posture only as an operator signed it; in the
    open posture the plane's word, like the rest of the policy. None when it is
    not one, not for this session, or not signed where a signature is needed."""
    if signed_posture:
        payload = verify(keys, statement)
    else:
        payload = statement.get("payload") if isinstance(statement, dict) else None
    if not isinstance(payload, dict) or payload.get("kind") != "allow_once" \
            or payload.get("node_id") != node_id or not isinstance(payload.get("ask_id"), int) \
            or not all(isinstance(payload.get(k), str) and payload[k]
                       for k in ("tool", "args_hash", "expires_ts")):
        return None
    return payload


# ── the org's word, as this machine holds it ─────────────────────────────────

MAX_VERSIONS = 64        # root versions and vetoes kept: more is a plane stuffing


def normalize_root(value: str) -> str:
    """``sha256:<64 hex>`` from what a person typed (spaces, case, with or
    without the prefix); "" when it is not one."""
    hexpart = "".join(str(value).split()).lower().removeprefix("sha256:")
    try:
        ok = len(bytes.fromhex(hexpart)) == 32
    except ValueError:
        ok = False
    return f"sha256:{hexpart}" if ok else ""


def _state_path(pinned: str) -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    return home / ".axor" / "org" / f"{hashlib.sha256(pinned.encode()).hexdigest()[:16]}.json"


def _fo_verify(pub_hex: str, payload: bytes, sig_hex: str) -> bool:
    from axor_wrap.plane.session import _verify_ed25519

    return _verify_ed25519(pub_hex, payload, sig_hex)


def _is_doc(value: Any) -> bool:  # noqa: ANN401
    return isinstance(value, dict) and isinstance(value.get("body"), dict) \
        and isinstance(value.get("sigs"), list)


def _is_chain(value: Any) -> bool:  # noqa: ANN401
    return isinstance(value, list) and bool(value) and all(_is_doc(c) for c in value)


def _digest(body: Any) -> str | None:  # noqa: ANN401
    from axor_core.kernel import org as ko

    try:
        return ko.digest(body)
    except Exception:  # noqa: BLE001 - a body JCS refuses is no document
        return None


def _int(value: Any, default: int = 0) -> int | None:  # noqa: ANN401
    """An integer field, or None when it is not one (bools are not)."""
    if value is None:
        return default
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _within(name: str, owner: str) -> bool:
    return bool(owner) and (name == owner or name.startswith(owner + "/"))


def _empty() -> dict:
    # heads: {freshness namespace: {doc_id: seq}} — one namespace's word never
    # moves another's
    return {"versions": [], "first_seen": {}, "crl": None, "heads": {}, "crl_seq": 0,
            "freshness": {}, "operators": {}, "applied": None}


LOCK_WAIT_S = 60.0


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """One reader-merger-writer of a state file at a time, across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            until = time.monotonic() + LOCK_WAIT_S
            while True:                  # LK_LOCK looks once a second and gives up after ten
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(0.01)
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
    finally:
        os.close(fd)


def narrowed(trust: OrgTrust, raw: Any, envelope: Any, swarm: str, namespace: str, now: int, *,  # noqa: ANN401
             as_signed: bool = False) -> Any:  # noqa: ANN401
    """What is in force with a signed command on it, or why the command does
    not hold: it is the swarm's own namespace's or the org's brake, and one of
    a constrained signer commands only what its scope selects."""
    from axor_core.kernel import org as ko
    from axor_core.kernel import swarm as sw

    got = trust.verified(envelope, now, as_signed=as_signed)
    if isinstance(got, str):
        return got
    body = got[1]
    if body.get("kind") != "command":
        return "not a command"
    ns = str(body.get("namespace", ""))
    if not (_within(ns, namespace) or _within(ns, "org")):
        return "outside the swarm's namespace"
    scope = body.get("scope") or {}
    selector = body.get("selector")
    if isinstance(scope, dict) and isinstance(selector, dict):
        if scope.get("swarm", swarm) != swarm:
            return "its signer is bound to another swarm"
        for k, v in scope.items():
            if k in sw.SELECTOR_KEYS and selector.get(k) != v:
                return f"outside its signer's {k}"
        if set(scope) & sw.SELECTOR_KEYS and body.get("action") == "halt_merge_train":
            return ("the merge train is the whole swarm's: "
                    "a signer bound to a selector cannot halt it")
    out = sw.apply_command(raw, body)
    return out.reason if isinstance(out, ko.Refusal) else out


class OrgTrust:
    """One pinned root and what this machine has seen under it, kept on disk
    so that a restart, a second process or a fresh session never goes back.

    The plane brings a bundle with its coding policy::

        {"root": [root versions and vetoes],
         "crl": doc, "crl_chain": [certs],
         "freshness": [{"statement": doc, "chain": [certs]}],
         "certs": [[certs, root-most first], ...]}

    every document ``{"body", "sigs"}`` (axor_core.kernel.org). Nothing the
    plane sends can make this raise: an item that does not hold is skipped.
    A state file that cannot be read leaves the machine trusting nobody
    (``broken``) — never starting over, never overwriting it.

    ``policy_namespace`` is where this machine takes its team's coding
    policy from — this machine's own config, never the plane's: by default
    the org's (signed by an org_admin); ``operator/<id>`` for one operator's.
    """

    def __init__(self, pinned: str, path: Path | None = None,
                 policy_namespace: str = "org") -> None:
        self.pinned = pinned
        self.path = path or _state_path(pinned)
        self.policy_namespace = policy_namespace or "org"
        self.state: dict = _empty()
        self.broken = False
        self.broken = not self._read_into(self.state)
        # node id -> rank of the highest signer that paused or stopped it
        self._held_by: dict[str, int] = {}
        self._held_version: dict[str, int] = {}

    # ── persistence: merged forward, never back ──────────────────────────────

    def _read_into(self, state: dict) -> bool:
        """Merge the file into ``state``; False when it exists and is not a
        state this code wrote."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            data = json.loads(raw)
        except ValueError:
            return False
        return isinstance(data, dict) and self._merge(state, data)

    @staticmethod
    def _merge(s: dict, other: dict) -> bool:
        """Fold ``other`` into ``s``, forward only. False when ``other`` has a
        field of the wrong shape (it is then not merged further)."""
        shapes = {"versions": list, "first_seen": dict, "heads": dict, "freshness": dict,
                  "operators": dict}
        if any(other.get(k) is not None and not isinstance(other[k], kind)
               for k, kind in shapes.items()):
            return False
        try:
            known = {_digest(v["body"]) for v in s["versions"]}
            for v in other.get("versions") or []:
                d = _digest(v["body"]) if _is_doc(v) else None
                if d is not None and d not in known and len(s["versions"]) < MAX_VERSIONS:
                    s["versions"].append(v)
                    known.add(d)
            for d, ts in dict(other.get("first_seen") or {}).items():
                if _int(ts, -1) is not None and ts >= 0:
                    s["first_seen"][d] = min(ts, s["first_seen"].get(d, ts))
            theirs = other.get("crl")
            if _is_doc(theirs) and _int(theirs["body"].get("seq")) is not None and (
                    s["crl"] is None or theirs["body"].get("seq", 0)
                    > s["crl"]["body"].get("seq", 0)):
                s["crl"] = theirs     # it was accepted by crl_valid where it was stored
            for ns, heads in dict(other.get("heads") or {}).items():
                mine = s["heads"].setdefault(str(ns), {})
                for doc_id, seq in dict(heads).items():
                    if _int(seq) is not None:
                        mine[doc_id] = max(seq, mine.get(doc_id, seq))
            if _int(other.get("crl_seq")) is not None:
                s["crl_seq"] = max(s["crl_seq"], other.get("crl_seq") or 0)
            for ns, f in dict(other.get("freshness") or {}).items():
                mine = s["freshness"].get(ns)
                if isinstance(f, dict) and _is_doc(f.get("statement")) and \
                        _int(f["statement"]["body"].get("issued_at")) is not None and (
                        mine is None or f["statement"]["body"].get("issued_at", 0)
                        > mine["statement"]["body"].get("issued_at", 0)):
                    s["freshness"][ns] = f
            for serial, op in dict(other.get("operators") or {}).items():
                if isinstance(op, dict) and _is_chain(op.get("chain")):
                    s["operators"].setdefault(serial, op)
            a, b = s.get("applied"), other.get("applied")
            if isinstance(b, dict) and _is_doc(b.get("doc")) and _is_chain(b.get("chain")) \
                    and _int(b["doc"]["body"].get("seq")) is not None:
                if a is None or (
                        b["doc"]["body"].get("doc_id") == a["doc"]["body"].get("doc_id")
                        and b["doc"]["body"].get("seq", 0) > a["doc"]["body"].get("seq", 0)):
                    s["applied"] = b
        except (TypeError, ValueError, AttributeError, KeyError):
            return False
        return True

    def save(self) -> None:
        """Merge with what is on disk and write it, under the lock. A broken
        state is never overwritten."""
        if self.broken:
            return
        from axor_wrap.windows import write_private

        with _locked(self.path):
            on_disk = _empty()
            if not self._read_into(on_disk):
                self.broken = True
                return
            self._merge(self.state, on_disk)  # another process may have moved it on
            write_private(self.path, self.state)

    # ── the root and the CRL ─────────────────────────────────────────────────

    def spec(self, swarm: str, documents: Any, *, owner: str = "",  # noqa: ANN401
             now: int | None = None) -> dict:
        """The body of the swarm's spec among ``documents`` (the plane's), when
        an operator of this org signed it for this swarm: ``owner``'s when
        given, else the one this machine first saw, and never an older version
        than it saw. Raises ValueError saying why not. Whoever takes a spec
        from the plane takes it here."""
        from axor_core.kernel import org as ko

        from axor_wrap.agents.swarm_run import state_dir
        from axor_wrap.windows import write_private

        now = int(time.time()) if now is None else now
        env = documents.get("spec") if isinstance(documents, dict) else None
        if not env:
            raise ValueError(f"swarm {swarm} has no spec in force")
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            raise ValueError(f"no org root: {root.reason}")
        try:
            body = env["doc"]["body"]
            got = ko.chain_valid(root, env["chain"], env["doc"], now, self.state["crl"], _fo_verify)
            ns, seq = str(body["namespace"]), body["seq"]
        except (TypeError, KeyError, AttributeError, ValueError):
            raise ValueError(f"swarm {swarm}'s spec is not a signed document") from None
        if isinstance(got, ko.Refusal):
            raise ValueError(f"swarm {swarm}'s spec does not hold: {got.reason}")
        if body.get("kind") != "spec" or body.get("swarm") != swarm or \
                not isinstance(seq, int) or isinstance(seq, bool) or \
                ns != f"{got.namespace}/swarm/{swarm}":
            raise ValueError(f"the document is not swarm {swarm}'s spec")
        path = state_dir(swarm) / "spec-seen.json"
        try:
            seen = json.loads(path.read_text(encoding="utf-8"))
            was, last = str(seen["namespace"]), int(seen["seq"])
        except FileNotFoundError:
            was, last = "", 0
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError(f"{path} cannot be read: which version holds is not known") from None
        wanted = f"operator/{owner}/swarm/{swarm}" if owner else was
        if wanted and ns != wanted:
            raise ValueError(f"swarm {swarm}'s spec is {got.signer}'s, not its owner's")
        if ns == was and seq < last:
            raise ValueError(f"swarm {swarm}'s spec {seq} is older than {last}, seen here before")
        if (ns, seq) != (was, last):
            write_private(path, {"namespace": ns, "seq": seq})
        return body

    def org(self, body: dict, now: int | None = None) -> Any:  # noqa: ANN401
        """What this machine holds of the org, as the operator whose spec
        ``body`` is (:meth:`spec`): its swarms know each other by it. None: no root."""
        from axor_core.federation.org_peer import OrgContext
        from axor_core.kernel import org as ko

        from axor_wrap import keys

        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return None
        return OrgContext(root, str(body["namespace"]).partition("/swarm/")[0], _fo_verify, self.state["crl"],
                          tuple((p["doc"], p["chain"]) for p in keys.promotions()))

    def verified(self, envelope: Any, now: int, *, as_signed: bool = False) -> Any:  # noqa: ANN401
        """``(doc, body, root, authority)`` of a signed ``{doc, chain}`` under
        the org root, or why it does not hold."""
        from axor_core.kernel import org as ko

        try:
            doc, chain = envelope["doc"], envelope["chain"]
            body = doc["body"]
        except (TypeError, KeyError):
            return "not a signed document"
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return f"no root: {root.reason}"
        got = ko.chain_valid(root, chain, doc, now, self.state["crl"], _fo_verify,
                             as_signed=as_signed)
        return got.reason if isinstance(got, ko.Refusal) else (doc, body, root, got)

    def in_force(self, swarm: str, documents: dict, body: dict, *, now: int) -> Any:  # noqa: ANN401
        """The spec ``body`` (what :meth:`spec` returned) as the commands since
        and the org ceiling leave it (``kernel.swarm.Effective``), each held to
        its signature here: a host and a gateway keep to them as the signer
        does. Raises ValueError when the ceiling its admin signed cannot be
        read: it may be lower than what runs."""
        from axor_core.kernel import org as ko
        from axor_core.kernel import swarm as sw

        spec = sw.parse_signed_spec(body)
        if isinstance(spec, ko.Refusal):
            raise ValueError(f"swarm {swarm}'s spec does not hold: {spec.reason}")
        eff = sw.effective(spec)
        for env in documents.get("commands") or []:
            # as signed: the signer keeps one it took past its date too
            got = narrowed(self, eff, env, swarm, str(body["namespace"]), now, as_signed=True)
            if not isinstance(got, str):
                eff = got
        ceiling = documents.get("ceiling")
        got = self.verified(ceiling, now, as_signed=True) if ceiling else ""
        if isinstance(got, str) or got[3].role != "org_admin" or got[1].get("kind") != "org_ceiling":
            return eff                       # none, or nobody's word
        cap = sw.parse_ceiling(got[1].get("ceiling"))
        if isinstance(cap, ko.Refusal):
            raise ValueError(f"the org ceiling does not hold: {cap.reason}")
        return sw.cap(eff, cap)

    def root(self, now: int | None = None):  # noqa: ANN201 - RootState | Refusal
        from axor_core.kernel import org as ko

        if self.broken:
            return ko.Refusal("this machine's org state cannot be read: trusting nobody")
        now = int(time.time()) if now is None else now
        genesis = [v for v in self.state["versions"] if ko.fingerprint(v) == self.pinned]
        rest = [v for v in self.state["versions"] if ko.fingerprint(v) != self.pinned]
        try:
            return ko.root_state(genesis[:1] + rest, self.pinned, now, _fo_verify,
                                 self.state["first_seen"])
        except Exception:  # noqa: BLE001 - a malformed version is no root
            return ko.Refusal("the org root versions this machine holds do not hold")

    def _org_freshness(self) -> tuple[dict | None, list]:
        f = self.state["freshness"].get("org")
        return (f["statement"], f["chain"]) if f else (None, [])

    def revocation_fresh(self, now: int):  # noqa: ANN201 - Refusal | None
        from axor_core.kernel import org as ko

        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return root
        statement, chain = self._org_freshness()
        try:
            return ko.revocation_fresh(root, statement, chain, self.state["crl"], now,
                                       _fo_verify)
        except Exception:  # noqa: BLE001 - what does not hold refuses
            return ko.Refusal("the org's freshness does not hold")

    # ── what the plane brings ────────────────────────────────────────────────

    def ingest(self, bundle: Any, now: int | None = None) -> None:  # noqa: ANN401
        """Take what the plane carried, forward only, and save."""
        from axor_core.kernel import org as ko

        now = int(time.time()) if now is None else now
        if not isinstance(bundle, dict) or self.broken:
            return
        s = self.state
        versions = bundle.get("root")
        if isinstance(versions, list):
            self._admit_versions([v for v in versions if _is_doc(v)])
        for v in s["versions"]:
            d = _digest(v["body"])
            if d is not None:
                s["first_seen"].setdefault(d, now)
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            log.warning("org root: %s", root.reason)
            self.save()
            return
        crl, crl_chain = bundle.get("crl"), bundle.get("crl_chain") or []
        if _is_doc(crl) and (crl_chain == [] or _is_chain(crl_chain)):
            try:
                if ko.crl_valid(crl, s["crl"], root, crl_chain, now, _fo_verify):
                    s["crl"] = crl
            except Exception:  # noqa: BLE001 - a CRL that does not hold is not taken
                pass
        for item in bundle.get("freshness") if isinstance(bundle.get("freshness"), list) else []:
            if isinstance(item, dict):
                try:
                    self._take_freshness(root, item.get("statement"), item.get("chain"), now)
                except Exception:  # noqa: BLE001 - one bad statement is skipped
                    log.warning("a freshness statement from the plane does not hold")
        for chain in bundle.get("certs") if isinstance(bundle.get("certs"), list) else []:
            if _is_chain(chain):
                try:
                    self._take_operator(root, chain, now)
                except Exception:  # noqa: BLE001 - one bad chain is skipped
                    log.warning("a certificate chain from the plane does not hold")
        self.save()

    def _admit_versions(self, offered: list[dict]) -> None:
        """Keep only root documents a held version signed: the genesis that
        is pinned; a version whose parent is held, signed by that parent's
        threshold or its recovery threshold; a veto signed by a held
        version's threshold. Repeated until nothing new is admitted, so a
        chain v2→v3 in one bundle gets in. Unsigned junk never reaches the
        state, so it cannot crowd out a real rotation or recovery."""

        held = {_digest(v["body"]): v for v in self.state["versions"]}
        grew = True
        while grew:
            grew = False
            for doc in offered:
                d = _digest(doc["body"])
                if d is None or d in held:
                    continue
                try:
                    why = self._admissible(doc, held.values())
                    # a recovery always gets in (the old root's keys must not
                    # crowd it out); two rotations of one parent already
                    # contest the root, so more are not kept
                    if why == "rotation" and sum(
                            1 for v in held.values()
                            if v["body"].get("parent") == doc["body"].get("parent")) >= 2:
                        continue
                    if why and why != "recovery" and len(held) >= MAX_VERSIONS:
                        continue
                    if why:
                        held[d] = doc
                        self.state["versions"].append(doc)
                        grew = True
                except Exception:  # noqa: BLE001 - what does not hold is not kept
                    continue

    def _admissible(self, doc: dict, held) -> str:  # noqa: ANN001
        """What signed it: "genesis", "recovery", "rotation", "veto", or ""."""
        from axor_core.kernel import org as ko

        b = doc["body"]
        if ko.fingerprint(doc) == self.pinned:
            return "genesis"
        if b.get("kind") == "org_root":
            for p in held:
                pb = p["body"]
                if not (pb.get("kind") == "org_root" and _digest(pb) == b.get("parent")
                        and b.get("version") == pb.get("version", 0) + 1
                        and pb.get("org") == b.get("org")):
                    continue
                if ko.threshold_met(doc, pb["recovery"]["keys"],
                                    int(pb["recovery"]["threshold"]), _fo_verify):
                    return "recovery"
                if ko.threshold_met(doc, pb["keys"], int(pb["threshold"]), _fo_verify):
                    return "rotation"
        elif b.get("kind") == "root_veto":
            if any(p["body"].get("kind") == "org_root" and p["body"].get("org") == b.get("org")
                   and ko.threshold_met(doc, p["body"]["keys"], int(p["body"]["threshold"]),
                                        _fo_verify) for p in held):
                return "veto"
        return ""

    def _take_freshness(self, root, statement: Any, chain: Any, now: int) -> None:  # noqa: ANN001, ANN401
        from axor_core.kernel import org as ko

        if not _is_doc(statement) or not _is_chain(chain):
            return
        got = ko.chain_valid(root, chain, statement, now, self.state["crl"], _fo_verify)
        f = statement["body"]
        if isinstance(got, ko.Refusal) or got.role != "service:freshness" \
                or f.get("kind") != "freshness":
            return
        ns = str(f.get("namespace"))
        issued, crl_seq = _int(f.get("issued_at"), -1), _int(f.get("crl_seq"))
        heads = f.get("heads") if isinstance(f.get("heads"), dict) else {}
        named = {}
        for d, h in heads.items():
            if not (isinstance(h, list) and len(h) == 2 and _int(h[0]) is not None):
                return                     # a malformed head: the statement is not taken
            named[str(d)] = h[0]
        if issued is None or crl_seq is None:
            return
        mine = self.state["freshness"].get(ns)
        if mine is not None and issued <= mine["statement"]["body"].get("issued_at", 0):
            return
        held = self.state["heads"].setdefault(ns, {})
        backwards = [d for d, seq in named.items() if seq < held.get(d, 0)]
        if backwards or (ns == "org" and crl_seq < self.state["crl_seq"]):
            # never back: and evidence against its signer
            log.warning("freshness from %s goes back (%s): refused", got.signer,
                        ", ".join(backwards) or "crl_seq")
            return
        for d, seq in named.items():
            held[d] = max(seq, held.get(d, 0))
        if ns == "org":
            self.state["crl_seq"] = max(self.state["crl_seq"], crl_seq)
        self.state["freshness"][ns] = {"statement": statement, "chain": chain}

    def _take_operator(self, root, chain: list, now: int) -> None:  # noqa: ANN001
        from axor_core.kernel import org as ko

        got = ko.cert_valid(root, chain, now, self.state["crl"], _fo_verify)
        if isinstance(got, ko.Refusal) or got.role != "operator":
            return
        known = self.state["operators"].get(got.serial)
        same = known is not None and _digest(known["chain"][-1]["body"]) == \
            _digest(chain[-1]["body"])
        if same:
            return
        if self.revocation_fresh(now) is not None:
            return          # a new certificate widens: it waits for fresh word
        self.state["operators"][got.serial] = {"chain": chain}

    # ── what this machine trusts now ─────────────────────────────────────────

    def operator_keys(self, now: int | None = None) -> dict[str, str]:
        """``{operator cert serial: public key hex}`` for every operator
        certificate accepted here whose chain holds now."""
        from axor_core.kernel import org as ko

        now = int(time.time()) if now is None else now
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return {}
        out = {}
        for serial, op in self.state["operators"].items():
            try:
                got = ko.cert_valid(root, op["chain"], now, self.state["crl"], _fo_verify)
            except Exception:  # noqa: BLE001 - what does not hold is not trusted
                continue
            if isinstance(got, ko.Authority):
                out[serial] = str(op["chain"][-1]["body"]["subject"]["pubkey"])
        return out

    def coding_policy(self, envelope: Any, now: int) -> dict | None:  # noqa: ANN401
        """The signed coding policy's body to apply, or None. Only one from
        this machine's ``policy_namespace``. A document is applied when it may
        widen (fresh org word, heads naming it); the one applied before keeps
        standing while the plane presents a document for it — stale freshness
        delays changes, it never stops running work — as long as its chain
        holds as of when it was signed and it is in date."""
        try:
            return self._coding_policy(envelope, now)
        except Exception:  # noqa: BLE001 - what does not hold widens nothing
            log.warning("the signed coding policy from the plane does not hold")
            return None

    def _coding_policy(self, envelope: Any, now: int) -> dict | None:  # noqa: ANN401
        from axor_core.kernel import org as ko

        if not (isinstance(envelope, dict) and _is_doc(envelope.get("doc"))
                and _is_chain(envelope.get("chain"))):
            return None         # nothing signed presented: nothing widens (that narrows)
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return None
        crl = self.state["crl"]
        candidates = [(envelope["doc"], envelope["chain"], True)]
        applied = self.state.get("applied")
        if isinstance(applied, dict):
            candidates.append((applied["doc"], applied["chain"], False))
        for doc, chain, new in candidates:
            body = doc["body"]
            ns, seq = str(body.get("namespace", "")), _int(body.get("seq"), -1)
            if body.get("kind") != "coding_policy" or seq is None \
                    or not _within(ns, self.policy_namespace):
                continue
            got = ko.chain_valid(root, chain, doc, now, crl, _fo_verify)
            if isinstance(got, ko.Refusal):
                continue
            fresh_ns, fresh, fchain = self._namespace_freshness(ns)
            current = self.state["heads"].get(fresh_ns or "", {}).get(str(body.get("doc_id")), 0)
            if seq < current:
                continue          # a newer one is current
            same = isinstance(applied, dict) and \
                _digest(applied["doc"]["body"]) == _digest(body)
            if new and not same:
                org_f, org_chain = self._org_freshness()
                if ko.may_widen(root, doc, fresh, fchain, org_f, org_chain, crl, now,
                                _fo_verify) is not None:
                    continue
                self.state["applied"] = {"doc": doc, "chain": chain}
                self.save()
            return dict(body)
        return None

    def verify_command(self, envelope: Any, node_id: str, version: int,  # noqa: ANN401
                       delta: dict, namespaces: tuple[str, ...],
                       now: int | None = None, *, replay: bool = False,
                       labels: dict | None = None) -> str | None:
        """None when ``envelope`` — ``{"doc", "chain"}`` — is a command this
        machine takes for exactly this node, version and delta; else why not.

        Signed under a chain to the pinned root (checked at use: every
        certificate in date now, none revoked), for one of ``namespaces``.
        A delta that only narrows may be signed by any role whose certificate
        may command (an operator, the org's admin, an ops delegate within its
        selector); anything else only by an operator, and only while the org's
        word on revocations is fresh — a resume widens — and a resume only by
        a signer at least as high as the one who paused or stopped the node.

        ``replay``: an entry of a snapshot after a restart or reconnect. A
        narrowing one holds as signed (past its not_after, its signer since
        retired): a stop must survive a restart. ``labels``: what this machine
        knows of the node (its id, its spawn labels) — a signer's selector,
        swarm or program constraint must match them, never the signer's own
        word for its target."""
        try:
            return self._verify_command(envelope, node_id, version, delta, namespaces,
                                        int(time.time()) if now is None else now,
                                        replay, labels or {"node_id": node_id})
        except Exception:  # noqa: BLE001 - what does not hold is refused
            return "the command does not hold"

    def _verify_command(self, envelope: Any, node_id: str, version: int,  # noqa: ANN401
                        delta: dict, namespaces: tuple[str, ...], now: int,
                        replay: bool, labels: dict) -> str | None:
        from axor_core.kernel import org as ko

        if not (isinstance(envelope, dict) and _is_doc(envelope.get("doc"))
                and _is_chain(envelope.get("chain"))):
            return "the command is not signed under the org root"
        root = self.root(now)
        if isinstance(root, ko.Refusal):
            return root.reason
        doc = envelope["doc"]
        body = doc["body"]
        if body.get("kind") != "command" or body.get("node_id") != node_id \
                or body.get("version") != version or body.get("delta") != delta:
            return "the command is not for this node, version and delta"
        if not any(_within(str(body.get("namespace", "")), ns) for ns in namespaces):
            return "the command is from outside this machine's namespaces"
        narrowing, other = command_actions(delta)
        action = body.get("action")
        from axor_core.kernel.org import NARROWING_ACTIONS

        if other and action in NARROWING_ACTIONS:
            return "the command says it narrows and does not"
        got = ko.chain_valid(root, envelope["chain"], doc, now, self.state["crl"], _fo_verify,
                             as_signed=replay and not other)
        if isinstance(got, ko.Refusal):
            return got.reason
        unmatched = _constraint_unmatched(got.constraints, labels)
        if unmatched:
            return f"the signer is constrained to {unmatched}, which this node is not"
        rank = _RANK.get(got.role, 0)
        if other:
            if got.role != "operator":
                return f"a {got.role} only narrows"
            fresh = self.revocation_fresh(now)
            if fresh is not None:
                return fresh.reason
            if ("resume" in other or "unstop" in other) and \
                    rank < self._held_by.get(node_id, 0):
                return "the node was held by a higher signer than this one"
        # who holds the node, in version order: a stale command (one the
        # session will not apply) moves nothing
        if version > self._held_version.get(node_id, 0):
            self._held_version[node_id] = version
            if narrowing & {"pause", "stop"}:
                self._held_by[node_id] = max(rank, self._held_by.get(node_id, 0))
            elif "resume" in other:
                self._held_by.pop(node_id, None)
        return None

    def _namespace_freshness(self, namespace: str) -> tuple[str | None, dict | None, list]:
        """The freshness of the most specific namespace that covers this one."""
        best = None
        for ns, f in self.state["freshness"].items():
            if _within(namespace, ns) and (best is None or len(ns) > len(best[0])):
                best = (ns, f)
        return (best[0], best[1]["statement"], best[1]["chain"]) if best else (None, None, [])


# who outranks whom for lifting a hold: the org's admin over an operator or a
# program owner, over an ops delegate (plan O3: a resume needs the pause's
# signer or above)
_RANK = {"service:ops_delegate": 1, "operator": 2, "program_owner": 2, "org_admin": 3}


def _constraint_unmatched(constraints: dict, labels: dict) -> str:
    """The first of a signer's constraints this node does not meet, or "".
    ``selector`` is ``k=v,k=v`` over the node's labels; any other constraint
    (``swarm``, ``program``, ``repo``…) must equal the label of that name.
    A node with no such label does not match: constrained means bounded."""
    for key, want in constraints.items():
        if key == "namespace":
            continue
        if key == "selector":
            for part in str(want).split(","):
                k, _, v = part.partition("=")
                if not k.strip() or k.strip() not in labels \
                        or str(labels[k.strip()]) != v.strip():
                    return f"{key} {want}"
        elif key not in labels or str(labels[key]) != str(want):
            return f"{key} {want}"
    return ""


def command_actions(delta: dict) -> tuple[set[str], set[str]]:
    """``(narrowing, other)``: what a command's delta does, read by this
    machine from the delta itself — never the signer's word for it (plan O3).
    Narrowing: a stop, a pause, a call cap, a level floor (the session's
    lattice refuses a cap raised or a floor lowered). Everything else — a
    resume, an injection, an excision, a replan, an experiment — is not."""
    narrowing, other = set(), set()
    for key, value in delta.items():
        if key == "stopped":
            (narrowing if value is True else other).add("stop" if value is True else "unstop")
        elif key == "paused":
            (narrowing if value is True else other).add("pause" if value is True else "resume")
        elif key == "budget_cap_calls":
            narrowing.add("throttle")
        elif key == "level_floor":
            narrowing.add("floor")
        else:
            other.add(str(key))
    return narrowing, other


def command_namespaces() -> tuple[str, ...]:
    """Whose commands this machine takes: the org's (an admin's brake), and
    its owner's — the namespace it takes its coding policy from, when that
    is an operator's. This machine's config, never the plane's."""
    ns = policy_namespace()
    return ("org",) if ns == "org" else ("org", ns)


def trusted_policy(trust: OrgTrust, policy: dict | None,
                   now: int | None = None) -> tuple[dict | None, bool]:
    """``(policy to apply, whether its widening part was signed)``. What
    narrows passes through; rules and team skills come only from a signed
    coding policy the org root vouches for (:meth:`OrgTrust.coding_policy`).
    Whatever the plane sent, this never raises: on any failure, only what
    narrows."""
    if not isinstance(policy, dict):
        return policy, False
    now = int(time.time()) if now is None else now
    out: dict = {k: policy[k] for k in ("skills_off", "brake") if k in policy}
    # providers turned off narrow: taken as the plane says; one turned back on
    # widens, so what the signed policy turned off stays off until it is signed
    if isinstance(policy.get("providers"), dict):
        out["providers"] = policy["providers"]
    # the repositories it lists narrow too: kept beside what was signed, and
    # where both name some only those both name (rules.team_repos) — an
    # unsigned empty list widens nothing
    plane_rules = policy.get("rules") if isinstance(policy.get("rules"), dict) else {}
    if isinstance(plane_rules.get("repos"), list) and plane_rules["repos"]:
        out["repos"] = [str(x) for x in plane_rules["repos"] if isinstance(x, str)]
    try:
        trust.ingest(policy.get("org"), now)
        doc = trust.coding_policy(policy.get("signed"), now)
        if doc is not None:
            widened = dict(out)
            if isinstance(doc.get("rules"), dict):
                widened["rules"] = doc["rules"]
            widened["skills_team"] = [s for s in doc.get("skills_team") or []
                                      if isinstance(s, dict)]
            if isinstance(doc.get("providers"), dict):
                widened["providers"] = _both_off(out.get("providers"), doc["providers"])
            return widened, True
    except Exception:  # noqa: BLE001 - the plane's input never fails a call open
        log.exception("the org's word from the plane could not be taken: nothing widens")
    # nothing signed: no rule relaxed, no team skill installed — and any
    # installed one removed
    out["skills_team"] = []
    return out, False


def root_fingerprint_words(fp: str) -> str:
    """The pinned fingerprint, grouped to compare by eye with axor Keys."""
    hexpart = fp.split(":", 1)[-1]
    return " ".join(hexpart[i:i + 4] for i in range(0, min(len(hexpart), 32), 4))
