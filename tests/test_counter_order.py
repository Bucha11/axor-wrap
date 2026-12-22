"""Two commands a phone sends at once can reach the machine the other way
round. The earlier one was dropped as a replay, and the chat said "the machine
sent no history". It is taken, once; a replay is still refused."""
from __future__ import annotations

from pathlib import Path

import pytest

from axor_wrap.remote import registry
from axor_wrap.remote.devices import LATE_N, RECENT_N, Device, Devices


@pytest.fixture(autouse=True)
def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(registry.ENV_DIR, str(tmp_path / "host"))


def _device(last_n: int = 0) -> Devices:
    d = Devices()
    d.add(Device(id="dev1", label="phone", pub="p", rights="control", last_n=last_n))
    return d


T = 1_766_000_000_000_000      # a clock in microseconds, as the phone numbers them


def test_the_earlier_of_two_sent_at_once_is_taken_once() -> None:
    d = _device()
    assert d.accept_counter("dev1", T + 2)           # history arrived first
    assert d.accept_counter("dev1", T + 1)           # then sync, numbered before it
    assert not d.accept_counter("dev1", T + 1)       # the same frame again: a replay
    assert not d.accept_counter("dev1", T + 2)


def test_an_old_frame_is_refused() -> None:
    d = _device()
    assert d.accept_counter("dev1", T + LATE_N + 5)
    assert not d.accept_counter("dev1", T)           # over a minute older than the newest


def test_one_kept_no_longer_is_refused() -> None:
    d = _device()
    for k in range(RECENT_N + 3):
        assert d.accept_counter("dev1", T + 10 * k)
    assert not d.accept_counter("dev1", T + 5)       # below what is still remembered


def test_a_device_paired_before_takes_nothing_older_than_its_last() -> None:
    d = _device(last_n=T + 100)
    assert not d.accept_counter("dev1", T + 50)      # its earlier counters were not kept
    assert d.accept_counter("dev1", T + 200)
    assert d.accept_counter("dev1", T + 150)
