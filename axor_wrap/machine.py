"""This machine's id on the Control Plane — one, kept, whoever asks for it.

The daemon, the host, ``host pair``, the console's local pairing API and the
heartbeat all report as ``machine_id()``. It is kept in
``~/.axor/host/machine.json`` (or ``$AXOR_HOST_DIR/machine.json``), so it
survives restarts and does not move.

What it is, the first time it is asked for:

* a person's laptop: the id it always had, ``h-`` + the host name's hash —
  nothing that reported before this file existed moves;
* a team runner set up by ``axor-wrap connect`` (``assign``): the host name
  *and* the runner key's id, hashed — so two runners on one host, or a runner
  and a person's laptop agent there, are different machines (the plane gives a
  machine id to one owner, and one runner key, only);
* a runner connected before this file existed has reported under the host
  name's id: the daemon finds no file and keeps that id, as a laptop does.
  Only ``connect`` writes a runner's own id, and only when the connection is
  new (another plane, another key): connecting the same runner again keeps it.

The file names the host it was written on: a home folder that moved to
another machine (or WSL beside Windows, which shares its host name) does not
carry the id with it — the id is worked out again there, the same way.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path

from axor_wrap.windows import host_name, protect

ENV_DIR = "AXOR_HOST_DIR"


def path() -> Path:
    base = os.environ.get(ENV_DIR) or Path.home() / ".axor" / "host"
    return Path(base) / "machine.json"


def key_id(key: str | None) -> str:
    """The id part of a plane key (``ak_1234abcd`` of ``ak_1234abcd.<secret>``):
    never the secret. A key with no id part is hashed."""
    key = (key or "").strip()
    head, dot, _ = key.partition(".")
    if dot and head:
        return head
    return "k-" + hashlib.sha256(key.encode()).hexdigest()[:16] if key else ""


def legacy_id(host: str | None = None) -> str:
    """The id a machine had before it was kept: its host name, hashed."""
    return "h-" + hashlib.sha256((host or host_name()).encode()).hexdigest()[:16]


def runner_id(runner_key_id: str, host: str | None = None) -> str:
    """A team runner's id: its host name and its key's id, hashed."""
    seed = f"{host or host_name()}|runner|{runner_key_id}"
    return "h-" + hashlib.sha256(seed.encode()).hexdigest()[:16]


def load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(record: dict) -> None:
    """Written whole or not at all; a home that cannot be written keeps the
    id worked out each time (the same one)."""
    p = path()
    with contextlib.suppress(OSError):
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        protect(tmp)
        os.replace(tmp, p)


def _fresh(host: str, runner: str) -> dict:
    """The record for ``host``: a runner's own id when ``runner`` (a key id)
    is given, else the host name's."""
    mid = runner_id(runner, host) if runner else legacy_id(host)
    return {"machine_id": mid, "host": host, **({"runner": runner} if runner else {})}


def machine_id() -> str:
    """This machine's id, kept: written the first time (the host name's id),
    read from then on."""
    host = host_name()
    record = load()
    mid = record.get("machine_id")
    if isinstance(mid, str) and mid and record.get("host") == host:
        return mid
    # none yet, or written on another host: a runner's own stays its own
    runner = record.get("runner") if isinstance(record.get("runner"), str) else ""
    record = _fresh(host, runner)
    _save(record)
    return record["machine_id"]


def assign(key: str | None, *, runner: bool, same_connection: bool) -> str:
    """``axor-wrap connect``: the id this machine reports as from now on.
    ``same_connection``: it is connecting again to the plane, with the key,
    it already had — what it reported as stays (a runner connected before
    the id was kept keeps the host name's). Otherwise a team runner gets an
    id of its own (``runner_id``) and a laptop the host name's."""
    if same_connection:
        return machine_id()
    host = host_name()
    record = _fresh(host, key_id(key) if runner else "")
    _save(record)
    return record["machine_id"]


def repo_machine_id(root: Path) -> str:
    """A worker started by hand in one repository (``axor-wrap worker``): this
    repository on this machine. A laptop's is what it always was (the host
    name and the folder); a runner's folds in its own id."""
    record = load()
    runner = record.get("runner") if record.get("host") == host_name() else ""
    seed = f"{host_name()}:{root.resolve()}" if not runner else \
        f"{machine_id()}:{root.resolve()}"
    return "m-" + hashlib.sha256(seed.encode()).hexdigest()[:16]
