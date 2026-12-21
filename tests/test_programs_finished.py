"""A program whose work is all merged is not started again at a daemon start."""
from __future__ import annotations

import pytest

from axor_wrap.agents import programs_here as ph

NOW = 10_000.0
DONE = {"workstreams": [{"gates": ["api"]}, {"gates": ["ui"]}],
        "gates": {"api": {"reached": 5}, "ui": {"reached": 6}, "ship": {"reached": None}}}


class _P:
    def poll(self):
        return None


def _programs(tmp_path, monkeypatch, plane, started, **entry):
    monkeypatch.setenv("HOME", str(tmp_path))
    ph.keep({"program": "bot", "swarm": "bot", "checkout": str(tmp_path), "check": "true",
             "seq": 1, **entry})
    body = {"program": {"seq": 1}, "stopped_at": None, **plane}
    return ph.Programs(lambda m, p, b: body, spawn=lambda e: started.append(e) or _P(),
                       clock=lambda: NOW), body


def test_a_finished_program_is_not_started(tmp_path, monkeypatch):
    started = []
    programs, _ = _programs(tmp_path, monkeypatch, {**DONE, "reported_ago": 10}, started,
                            signed_at=NOW - 100)
    programs.step()
    assert started == []


@pytest.mark.parametrize("plane,entry", [
    ({**DONE, "reported_ago": 500}, {"signed_at": NOW - 100}),          # the version before
    ({**DONE, "reported_ago": None}, {"signed_at": NOW - 100}),         # no report
    ({**DONE, "reported_ago": 10}, {}),                                 # no signed_at
    ({"workstreams": [], "gates": {}, "reported_ago": 10}, {"signed_at": NOW - 100}),
    ({**DONE, "gates": {"api": {"reached": 5}, "ui": {"reached": None}}, "reported_ago": 10},
     {"signed_at": NOW - 100}),
    ({**DONE, "gates": {"api": {"reached": 5}}, "reported_ago": 10}, {"signed_at": NOW - 100}),
])
def test_unfinished_work_is_started_as_now(tmp_path, monkeypatch, plane, entry):
    started = []
    programs, _ = _programs(tmp_path, monkeypatch, plane, started, **entry)
    programs.step()
    assert len(started) == 1


def test_a_running_finished_program_goes_on(tmp_path, monkeypatch):
    started = []
    programs, body = _programs(tmp_path, monkeypatch, {"reported_ago": None}, started,
                               signed_at=NOW - 100)
    programs.step()
    body.update(DONE, reported_ago=10)
    programs.step()
    assert len(started) == 1 and "bot" in programs.running


def test_the_plane_shape_gates_as_a_list(tmp_path, monkeypatch):
    started = []
    plane = {"reported_ago": 10, "workstreams": [{"id": "api", "gates": ["api"]},
                                                  {"id": "ui", "gates": ["ui"]}],
             "gates": [{"id": "api", "after": [], "reached": "abc"},
                       {"id": "ui", "after": ["api"], "reached": "abc"},
                       {"id": "ship", "after": ["ui"], "reached": None}]}
    programs, _ = _programs(tmp_path, monkeypatch, plane, started, signed_at=1000.0)
    programs.step()
    assert started == []
