"""A small org for tests (plan O1): a pinned genesis, the owner's org_admin
and operator certificates, the org's and the operator's freshness, and the
bundle the plane carries with its coding policy."""
from __future__ import annotations

import time

from axor_core.federation import org as fo
from axor_core.kernel import org as ko
from axor_core.kernel.jcs import canonicalize
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ORG = "acme"
DAY = 86_400


class OrgKit:
    def __init__(self) -> None:
        now = int(time.time())
        self.root_sk, self.root_pk = fo.new_key()
        self.rec_sk, rec_pk = fo.new_key()
        self.genesis = fo.sign(fo.genesis_body(ORG, [self.root_pk], [rec_pk],
                                               created=now - DAY), self.root_sk)
        self.pinned = ko.fingerprint(self.genesis)
        self.admin_sk, admin_pk = fo.new_key()
        self.admin = self.cert("admin-1", "ada", admin_pk, "org_admin", ("root", "root"),
                               self.root_sk)
        self.op_sk, self.op_pk = fo.new_key()
        self.op = self.cert("op-1", "ada", self.op_pk, "operator", ("ada", "admin-1"),
                            self.admin_sk)
        self.ofresh_sk, ofresh_pk = fo.new_key()
        self.ofresh = self.cert("fr-org", "ada-laptop", ofresh_pk, "service",
                                ("ada", "admin-1"), self.admin_sk, service_kind="freshness")
        self.fresh_sk, fresh_pk = fo.new_key()
        self.fresh = self.cert("fr-1", "ada-laptop", fresh_pk, "service", ("ada", "op-1"),
                               self.op_sk, service_kind="freshness")
        self.keys = {"op-1": self.op_pk}
        self.crl_doc: dict | None = None
        self._seq = 0
        self._tick = 0          # each bundle's word is newer than the last

    def cert(self, serial, subject, pk, role, issuer, key, *, service_kind=None,
             not_after=None):
        now = int(time.time())
        return fo.sign(fo.cert_body(
            ORG, serial, subject, pk, role, issuer_id=issuer[0], issuer_serial=issuer[1],
            not_before=now - DAY, not_after=not_after or now + 90 * DAY,
            service_kind=service_kind, root_version=1 if issuer[1] == "root" else None), key)

    # ── documents ────────────────────────────────────────────────────────────

    def policy(self, body: dict, seq: int | None = None, *, by: str = "admin") -> dict:
        """A coding policy as the plane carries it: the org's (its admin
        signed it, namespace org/…) or, ``by="op"``, the operator's own."""
        now = int(time.time())
        if seq is None:
            self._seq += 1
            seq = self._seq
        ns, key, chain = (("org/coding", self.admin_sk, [self.admin]) if by == "admin" else
                          ("operator/ada/coding", self.op_sk, [self.admin, self.op]))
        doc = fo.sign({"kind": "coding_policy", "org": ORG, "doc_id": f"coding_policy/{by}",
                       "seq": seq, "issued_at": now - 60, "not_after": now + 30 * DAY,
                       "namespace": ns, **body}, key)
        return {"doc": doc, "chain": chain}

    def revoke(self, serial: str, reason: str = "compromised") -> None:
        seq = (self.crl_doc["body"]["seq"] if self.crl_doc else 0) + 1
        entries = list(self.crl_doc["body"]["entries"]) if self.crl_doc else []
        entries.append({"serial": serial, "reason": reason, "since": int(time.time()) - 3600})
        self.crl_doc = fo.sign({"kind": "crl", "org": ORG, "seq": seq, "entries": entries},
                               self.root_sk)

    def bundle(self, *policies: dict, age: int = 30, crl_seq: int | None = None) -> dict:
        """What the plane carries: the root, the CRL, fresh word from the org
        and from the operator (heads naming ``policies``), the operator's
        chain."""
        self._tick += 1
        now = int(time.time()) + self._tick
        held = self.crl_doc["body"]["seq"] if self.crl_doc else 0
        def heads(prefix: str) -> dict:
            return {p["doc"]["body"]["doc_id"]: [p["doc"]["body"]["seq"],
                                                 ko.digest(p["doc"]["body"])]
                    for p in policies if p["doc"]["body"]["namespace"].startswith(prefix)}

        org_f = fo.sign({"kind": "freshness", "org": ORG, "namespace": "org", "root_version": 1,
                         "crl_seq": held if crl_seq is None else crl_seq,
                         "heads": heads("org/"),
                         "issued_at": now - age}, self.ofresh_sk)
        ns_f = fo.sign({"kind": "freshness", "org": ORG, "namespace": "operator/ada",
                        "root_version": 1, "crl_seq": held, "heads": heads("operator/ada/"),
                        "issued_at": now - age}, self.fresh_sk)
        return {"root": [self.genesis], "crl": self.crl_doc, "crl_chain": [],
                "freshness": [{"statement": org_f, "chain": [self.admin, self.ofresh]},
                              {"statement": ns_f, "chain": [self.admin, self.op, self.fresh]}],
                "certs": [[self.admin, self.op]]}

    def plane_policy(self, body: dict, **narrow) -> dict:
        """A whole coding-policy answer: what narrows unsigned, the signed
        document, and the bundle naming it."""
        env = self.policy(body)
        return {**narrow, "signed": env, "org": self.bundle(env)}

    def command(self, node_id: str, version: int, delta: dict, action: str = "pause", *,
                by: str = "op", not_after: int = 300, chain=None, key=None) -> dict:
        """A command as the plane carries it (plan O3): signed by the
        operator (namespace operator/ada) or, ``by="admin"``, the org brake."""
        now = int(time.time())
        ns, k, c = (("org/brake", self.admin_sk, [self.admin]) if by == "admin" else
                    ("operator/ada/machines", self.op_sk, [self.admin, self.op]))
        doc = fo.sign({"kind": "command", "org": ORG, "doc_id": f"command/{node_id}/{version}",
                       "seq": version, "issued_at": now - 5, "not_after": now + not_after,
                       "namespace": ns, "node_id": node_id, "version": version,
                       "delta": delta, "action": action}, key or k)
        return {"doc": doc, "chain": chain or c}

    def sign_legacy(self, payload: dict) -> dict:
        """A note / allow-once in today's envelope, by the operator cert's key
        (named by its serial) — until O3 makes them chain-signed documents."""
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(self.op_sk))
        return {"payload": payload, "operator": "op-1",
                "sig": key.sign(canonicalize(payload)).hex()}

    def trust(self, policy_namespace: str = "org"):
        from axor_wrap.agents.signed import OrgTrust

        return OrgTrust(self.pinned, policy_namespace=policy_namespace)

    def enrol(self) -> str:
        """This machine has fetched once: it knows the operator. The pinned
        fingerprint, for Sidecar(org_root=…). Once: a machine enrols once."""
        if not getattr(self, "_enrolled", False):
            self.trust().ingest(self.bundle())
            self._enrolled = True
        return self.pinned
