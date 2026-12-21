"""One machine id, kept: a team runner and a person's laptop on the same host
are two machines; an install that reported before keeps its id."""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

from axor_wrap import cli, connection, machine
from axor_wrap import worker as w
from axor_wrap.remote import host

RUNNER_KEY = "ak_1234abcd.s3cr3t-runner"
OTHER_RUNNER_KEY = "ak_9876fedc.s3cr3t-other"
LAPTOP_KEY = "ak_00aa11bb.s3cr3t-person"
REAL_PATH = machine.path          # before the suite points it at a test's folder


@pytest.fixture(autouse=True)
def _one_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import windows

    monkeypatch.setattr(socket, "gethostname", lambda: "build-box")
    monkeypatch.setattr(windows, "in_wsl", lambda: False)


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    """Another person's (or another runner's) home on the same host."""
    kept = tmp_path / name / ".axor" / "host" / "machine.json"
    monkeypatch.setattr(machine, "path", lambda: kept)
    monkeypatch.setattr(connection, "path", lambda: tmp_path / name / ".axor" / "connection.json")
    return kept


def _connect(monkeypatch: pytest.MonkeyPatch, key: str, *, runner: bool) -> None:
    monkeypatch.setattr(connection, "check", lambda url, key: None)
    monkeypatch.setattr(connection, "fetch_operator_keys", lambda url, key: {})
    monkeypatch.setattr(connection, "is_runner", lambda url, key: runner)
    monkeypatch.setattr(cli, "_install_hooks", lambda: None)
    monkeypatch.setattr(cli, "_offer_pairing", lambda: None)
    assert cli.main(["connect", "https://plane.test", "--key", key, "--no-service"]) == 0


def test_a_laptop_and_runners_on_one_host_are_different_machines(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home(tmp_path, monkeypatch, "ada")
    _connect(monkeypatch, LAPTOP_KEY, runner=False)
    laptop = host.machine_id()
    # a person's laptop keeps the id it always had: the host name's
    assert laptop == machine.legacy_id("build-box")

    _home(tmp_path, monkeypatch, "runner-1")
    _connect(monkeypatch, RUNNER_KEY, runner=True)
    runner = host.machine_id()

    _home(tmp_path, monkeypatch, "runner-2")
    _connect(monkeypatch, OTHER_RUNNER_KEY, runner=True)
    other = host.machine_id()

    assert len({laptop, runner, other}) == 3
    assert all(m.startswith("h-") for m in (laptop, runner, other))
    # the runner's id holds its key's id, never its secret
    assert "s3cr3t" not in (tmp_path / "runner-1" / ".axor" / "host" / "machine.json").read_text()


def test_an_install_that_reported_before_keeps_its_id(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner connected before the id was kept reported under the host
    name's: the daemon keeps it, and connecting it again (same plane, same
    key) does not move it."""
    kept = _home(tmp_path, monkeypatch, "runner")
    connection.save("https://plane.test", RUNNER_KEY)          # connected before
    assert not kept.exists()
    before = machine.legacy_id("build-box")
    assert host.machine_id() == before and kept.exists()       # the daemon starts
    _connect(monkeypatch, RUNNER_KEY, runner=True)
    assert host.machine_id() == before
    # a new key is another runner: an id of its own
    _connect(monkeypatch, OTHER_RUNNER_KEY, runner=True)
    assert host.machine_id() not in (before, "")


def test_the_id_survives_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = _home(tmp_path, monkeypatch, "runner")
    _connect(monkeypatch, RUNNER_KEY, runner=True)
    first = machine.machine_id()
    assert first != machine.legacy_id("build-box")
    # a restart: nothing in memory, only the file
    assert machine.machine_id() == machine.machine_id() == first
    assert machine.load()["machine_id"] == first and kept.exists()


def test_the_id_lives_in_the_host_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine, "path", REAL_PATH)
    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path / "elsewhere"))
    assert machine.path() == tmp_path / "elsewhere" / "machine.json"
    machine.assign(RUNNER_KEY, runner=True, same_connection=False)
    assert (tmp_path / "elsewhere" / "machine.json").exists()


def test_every_part_reports_as_the_one_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The host, the daemon's worker and a worker started by hand in a folder
    all come from axor_wrap.machine."""
    _home(tmp_path, monkeypatch, "runner")
    _connect(monkeypatch, RUNNER_KEY, runner=True)
    mid = machine.machine_id()
    assert host.machine_id is machine.machine_id
    assert host.Host(lambda *a: {}, backends=[]).machine == mid
    from axor_wrap import daemon

    assert daemon.machine_worker(lambda *a: {}, "u", "k", mid).machine == mid
    # by hand in one repository: a runner's differs from a laptop's there
    runner_repo = w.machine_id(tmp_path)
    _home(tmp_path, monkeypatch, "ada")
    laptop_repo = w.machine_id(tmp_path)
    assert runner_repo != laptop_repo and laptop_repo.startswith("m-")
