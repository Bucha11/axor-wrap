"""Where this machine's Control Plane is — set once with ``axor-wrap connect``.

``axor-wrap connect https://plane.example --key ak_…`` checks the address and
the key against the plane and keeps them in ``~/.axor/connection.json``
(readable by this user only). Every axor command on the machine reads it from
there: the hook sidecar, ``skill share`` / ``skill try``, ``tree run``,
axor-eval's ``--plane``. Nothing has to be exported in a shell profile.

``AXOR_PLANE_URL`` and ``AXOR_INGEST_KEY`` still win when set, so a CI job or a
one-off run can point somewhere else without touching the saved connection.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from axor_wrap.windows import protect

ENV_URL = "AXOR_PLANE_URL"
ENV_KEY = "AXOR_INGEST_KEY"


ENV_FILE = "AXOR_CONNECTION_FILE"


def path() -> Path:
    # another file in its place: tests point it (and every process they start)
    # away from the machine's real connection
    if os.environ.get(ENV_FILE):
        return Path(os.environ[ENV_FILE])
    home = Path(os.environ.get("HOME") or Path.home())
    return home / ".axor" / "connection.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def plane_url() -> str | None:
    """The plane this machine reports to: the environment, else the saved one."""
    return os.environ.get(ENV_URL) or str(load().get("url") or "") or None


def ingest_key() -> str | None:
    """The key it reports with — from the same place the address came from, so
    an address from the environment never pairs with a saved key for another
    plane."""
    if os.environ.get(ENV_URL):
        return os.environ.get(ENV_KEY) or None
    return os.environ.get(ENV_KEY) or str(load().get("key") or "") or None


def saved_key(url: str) -> str | None:
    """The key saved for this same plane: reconnecting without --key (to pin
    the org root) keeps it."""
    old = load()
    return str(old.get("key") or "") or None if old.get("url") == url.rstrip("/") else None


def repo() -> str | None:
    """The repository `axor-wrap connect` was last run in: where a job from
    the plane runs when it names none."""
    return str(load().get("repo") or "") or None


def save(url: str, key: str | None, *, operator_keys: dict[str, str] | None = None,
         org_root: str | None = None,
         policy_namespace: str | None = None, repo: str | None = None) -> Path:
    """Keep the plane, its key and — when given — the operators' public keys
    (axor_wrap.agents.operator_keys), the pinned org root
    (axor_wrap.agents.signed) and the repository connect ran in. Reconnecting
    to the same plane without them keeps what was saved: a root is unpinned
    only by disconnecting."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    old = load()
    keep = old.get("org_root") if old.get("url") == url.rstrip("/") else None
    data: dict = {"url": url.rstrip("/"), "key": key or saved_key(url) or ""}
    ops = operator_keys or (old.get("operator_keys")
                            if old.get("url") == url.rstrip("/") else None)
    if ops:
        data["operator_keys"] = ops
    if org_root or keep:
        data["org_root"] = org_root or keep
    ns = policy_namespace or (old.get("policy_namespace")
                              if old.get("url") == url.rstrip("/") else None)
    if ns:
        data["policy_namespace"] = ns
    if old.get("file_names") is True and old.get("url") == url.rstrip("/"):
        data["file_names"] = True            # said to this plane, not to another
    if repo or old.get("repo"):
        data["repo"] = repo or old["repo"]
    return _write(p, data)


def file_names() -> bool:
    """Whether this plane may learn the names of the files that misled agents,
    or only how many there are: off until the person this machine is of turns
    it on (``axor-wrap connect --file-names on``)."""
    data = load()
    return data.get("file_names") is True and str(data.get("url") or "") == (plane_url() or "").rstrip("/")


def set_file_names(on: bool) -> None:
    _write(path(), {**{k: v for k, v in load().items() if k != "file_names"}, **({"file_names": True} if on else {})})


def _write(p: Path, data: dict) -> Path:
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    protect(tmp)        # Windows: the mode above means nothing there
    os.replace(tmp, p)
    return p


def clear() -> bool:
    try:
        path().unlink()
    except FileNotFoundError:
        return False
    return True


class ConnectError(Exception):
    """The plane could not be reached, or refused the key."""


def check(url: str, key: str | None, *, timeout: float = 10.0) -> None:
    """Ask the plane what a connected agent asks first (its coding policy).
    Raises ConnectError with a sentence a person can act on."""
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/coding/policy")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - the user's own plane
            resp.read(1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ConnectError("the plane refused this key — create a new one on its Connect page") from exc
        raise ConnectError(f"the plane answered {exc.code} — is {url} a Control Plane?") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ConnectError(f"cannot reach {url}: {getattr(exc, 'reason', exc)}") from exc


def fetch_operator_keys(url: str, key: str | None, *, timeout: float = 10.0) -> dict[str, str]:
    """The operators' public keys the plane lists (GET /v1/coding/operator-keys)
    — what its Connect page used to paste into ``--operator-key``. Trust on
    first use: the fingerprint connect prints can be compared with the one an
    admin shared. Raises ConnectError with the reason."""
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/coding/operator-keys")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - the user's own plane
            keys = json.loads(resp.read()).get("keys")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ConnectError("the plane does not show this key its operator keys "
                               "(it needs the read scope)") from exc
        raise ConnectError(f"the plane answered {exc.code} for its operator keys") from exc
    except (urllib.error.URLError, OSError, ValueError, AttributeError) as exc:
        raise ConnectError(f"cannot read the plane's operator keys: "
                           f"{getattr(exc, 'reason', exc)}") from exc
    if not isinstance(keys, dict):
        raise ConnectError("the plane's answer has no operator keys")
    out: dict[str, str] = {}
    for op, hexkey in keys.items():
        try:
            ok = bool(op) and len(bytes.fromhex(str(hexkey))) == 32
        except ValueError:
            ok = False
        if not ok:
            raise ConnectError(f"the plane lists a malformed operator key for {op!r}")
        out[str(op)] = str(hexkey).lower()
    return out


def is_runner(url: str, key: str | None, *, timeout: float = 10.0) -> bool:
    """Whether the plane says ``key`` is a team runner's (Settings → runners):
    the machine is the team's, not a person's, so nobody pairs a phone with it.
    False when it cannot tell."""
    if not key:
        return False
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/auth/status")
    req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - the user's own plane
            return json.loads(resp.read()).get("runner") is True
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        return False
