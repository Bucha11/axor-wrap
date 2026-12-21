"""Secrets a team runner is issued for one job, and nothing else of anyone's.

A team runner (the plane's Settings → runners) has a GitHub token of its own:
a fine-grained one, for the team's repositories only. An admin types it once,
in the console; the browser seals it to THIS machine's key (its host key,
``~/.axor/host/key.json`` — the one its heartbeat reports as ``seal_key``)
and the plane keeps only that ciphertext, in its credentials vault. It cannot
open it. When the runner claims a job, the plane hands the sealed value back
with the job; the runner opens it here, in memory, and the job's agents get
it as ``GH_TOKEN`` (``gh`` and the agent CLI read it from there). It is never
written to disk, never printed, and gone from the environment when the job
ends (axor_wrap.remote.accounts.job_environ).

Sealing (``axor-runner-secret-v1``), the same primitives as remote-session
E2E (axor_wrap.remote.e2e): an ephemeral P-256 key, ECDH with the runner's
key, HKDF-SHA256 (salt ``axor-runner-secret-v1``, info
``axor-runner-secret-v1|<machine id>|<name>``) to an AES-256-GCM key; the
same string is the AAD, so a value sealed for one machine or one name opens
for no other. The wire value is standard base64 of
``ephemeral public key (65) | nonce (12) | ciphertext and tag``.

A job on a team runner starts from a clean environment (:func:`clean_base`):
what a process needs to run — PATH, the home, the locale, the temp folder,
proxies and CA bundles, the system's own variables on Windows — and the
connection to the plane, plus what the job sets (its mark, the account its
folder has, the issued secrets). Nothing else of whoever installed the runner
reaches the job: not an ``ANTHROPIC_API_KEY`` in their shell, not their
``AXOR_ALLOW_RULES``, not a cloud key.

The runner's own key to the plane is not the job's. A plane that issues one
sends, with the claimed job, ``job_key``: an ingest-only key bound to that
job, revoked when the job ends. The job's agents — and their hooks, and the
one-shot sidecar a hook may start — get it as ``AXOR_INGEST_KEY`` (the hooks
read the environment's key before ``~/.axor/connection.json``), named in
``AXOR_ISSUED`` like any issued secret: redacted from what leaves, and kept
from the workspace sidecar's environment (it outlives the job; the job's
sessions there report on the key their hook events carry —
axor_wrap.agents.events). The worker itself goes on with the runner's key. An
older plane sends none: the job then runs as before, with the runner's key,
and the worker says so. What a process of the same user can still read —
``~/.axor/connection.json`` and ``~/.axor/host/key.json`` on disk, another
process's environment under ``/proc`` — is a file permission cannot keep from
it: the ``secrets`` rule refuses the agent's reads of them
(axor_wrap.agents.rules), which is a guard on its calls, not a wall.

What leaves the machine is redacted at value level (:func:`redact`): every
value issued to the job — named in ``AXOR_ISSUED`` — wherever it appears in a
job's progress, result or error, a hook's event and what the plane client
sends; and anything shaped like a GitHub token, for text read where the value
is not at hand (the sidecar never holds it: it outlives the job).
"""
from __future__ import annotations

import base64
import binascii
import os
import re
from typing import Any

VERSION = "axor-runner-secret-v1"
# the secrets a runner may be issued, by the variable its jobs get
NAMES = ("GH_TOKEN",)
# the names of the variables issued to this job: their values are redacted
ENV_ISSUED = "AXOR_ISSUED"
# the job's own key to the plane, when the plane issued one (``job_key``)
ENV_KEY = "AXOR_INGEST_KEY"
# set in a team runner's job: the hooks read no repository's own allow there
ENV_RUNNER = "AXOR_RUNNER"
REDACTED = "[redacted]"
_PUB_LEN, _NONCE_LEN, _TAG_LEN = 65, 12, 16
# a value shorter than this is not redacted by value (it would hit everything)
MIN_VALUE = 8
# GitHub's token formats: fine-grained, classic, OAuth, app, refresh
GITHUB_TOKEN = re.compile(r"github_pat_[A-Za-z0-9_]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}")

# what a job on a team runner keeps of the runner's own environment
_BASE = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
    "no_proxy", "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    # a container's own say that it is one: Claude Code runs as root only with it
    # (a runner in Docker usually is root) — no secret, and without it every job
    # on such a runner fails at once
    "IS_SANDBOX",
    # Windows
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "COMPUTERNAME",
    "USERNAME", "USERDOMAIN", "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "PSMODULEPATH",
    # the connection to the plane and the daemon's own places
    "AXOR_PLANE_URL", "AXOR_INGEST_KEY", "AXOR_CONNECTION_FILE", "AXOR_HOST_DIR",
    "AXOR_HOST_CONFIG", "AXOR_PROJECTS_DIR", "AXOR_PTY_DIR", "AXOR_SUPERVISOR_PID",
    "AXOR_ORG_ROOT", "AXOR_OPERATOR_KEYS",
    "AXOR_FAIL_CLOSED",
})


def seal_fingerprint(seal_key: str) -> str:
    """The runner's seal key as people compare it — the same the plane's
    Settings → runners shows: SHA-256 of the raw public point (65 bytes,
    uncompressed), its first 10 bytes in hex, groups of four."""
    if not seal_key:
        return ""
    import hashlib

    raw = base64.urlsafe_b64decode(seal_key + "=" * (-len(seal_key) % 4))
    digest = hashlib.sha256(raw).hexdigest()[:20]
    return " ".join(digest[i:i + 4] for i in range(0, len(digest), 4))


def own_seal_fingerprint() -> str:
    """This machine's seal key fingerprint; "" when it holds none."""
    try:
        from axor_wrap.remote.devices import HostKey

        return seal_fingerprint(HostKey().public_b64())
    except (ImportError, RuntimeError, OSError, ValueError):
        return ""


class IssuedError(ValueError):
    """A sealed secret that does not open on this machine; the error is the sentence."""


def base_var(name: str) -> bool:
    """Whether a job on a team runner keeps this variable of the runner's."""
    return name in _BASE or name.upper() in _BASE or name.startswith("LC_")


def clean_base(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if base_var(k)}


def aad(machine_id: str, name: str) -> bytes:
    return f"{VERSION}|{machine_id}|{name}".encode()


def _key(secret: bytes, machine_id: str, name: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=VERSION.encode(),
                info=aad(machine_id, name)).derive(secret)


def seal(runner_pub_b64: str, machine_id: str, name: str, value: str, *,
         ephemeral: Any = None, nonce: bytes | None = None) -> str:  # noqa: ANN401
    """What the browser does (frontend/src/runnerSeal.ts): for tests and vectors."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from axor_wrap.remote import e2e

    eph = ephemeral or e2e.new_private()
    nonce = os.urandom(_NONCE_LEN) if nonce is None else nonce
    key = _key(e2e.shared_secret(eph, runner_pub_b64), machine_id, name)
    ct = AESGCM(key).encrypt(nonce, value.encode(), aad(machine_id, name))
    return base64.b64encode(e2e.public_raw(eph) + nonce + ct).decode()


def open_sealed(private: Any, machine_id: str, name: str, sealed: str) -> str:  # noqa: ANN401
    """The value, opened with this machine's private key."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from axor_wrap.remote import e2e

    try:
        raw = base64.b64decode(sealed, validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise IssuedError(f"the plane sent {name} in a form this runner cannot read") from exc
    if len(raw) < _PUB_LEN + _NONCE_LEN + _TAG_LEN + 1:
        raise IssuedError(f"the plane sent {name} in a form this runner cannot read")
    pub, nonce, ct = raw[:_PUB_LEN], raw[_PUB_LEN:_PUB_LEN + _NONCE_LEN], raw[_PUB_LEN + _NONCE_LEN:]
    try:
        key = _key(e2e.shared_secret(private, e2e.b64e(pub)), machine_id, name)
        value = AESGCM(key).decrypt(nonce, ct, aad(machine_id, name)).decode()
    except (InvalidTag, e2e.E2EError, UnicodeDecodeError) as exc:
        raise IssuedError(
            f"{name} was sealed to another key than this runner's — set it again in "
            "Settings → runners, then run the job again") from exc
    return value


def open_all(private: Any, machine_id: str, sealed: Any) -> dict[str, str]:  # noqa: ANN401
    """The job's secrets, by variable, from what the plane sent with it; the
    names this runner knows only."""
    if not isinstance(sealed, dict):
        return {}
    return {name: open_sealed(private, machine_id, name, str(sealed[name]))
            for name in NAMES if sealed.get(name)}


def values(env: dict[str, str] | None = None) -> list[str]:
    """The values issued to the job this process runs for, longest first."""
    env = os.environ if env is None else env
    names = [n.strip() for n in env.get(ENV_ISSUED, "").split(",") if n.strip()]
    return sorted({env[n] for n in names if len(env.get(n, "")) >= MIN_VALUE},
                  key=len, reverse=True)


def redact_text(text: str, vals: list[str] | None = None) -> str:
    for v in values() if vals is None else vals:
        if v in text:
            text = text.replace(v, REDACTED)
    return GITHUB_TOKEN.sub(REDACTED, text)


def redact(obj: Any, vals: list[str] | None = None) -> Any:  # noqa: ANN401 - JSON
    """``obj`` with every issued value (and GitHub-token-shaped string) replaced,
    in every string, key or value, however deep."""
    vals = values() if vals is None else vals
    if isinstance(obj, str):
        return redact_text(obj, vals)
    if isinstance(obj, dict):
        return {redact(k, vals) if isinstance(k, str) else k: redact(v, vals)
                for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact(x, vals) for x in obj]
    return obj


def without(env: dict[str, str]) -> dict[str, str]:
    """``env`` without what was issued to a job: for a process that outlives
    it (the workspace sidecar)."""
    names = {n.strip() for n in env.get(ENV_ISSUED, "").split(",") if n.strip()}
    return {k: v for k, v in env.items() if k not in names | {ENV_ISSUED}}
