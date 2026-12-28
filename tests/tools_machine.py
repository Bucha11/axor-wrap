"""A computer for the tools' tests: a home of its own, fake ``claude`` and
``codex`` on PATH, fake ``orca-ide``, ``bb`` and ``t3``, connected to a plane whose
canary page is seen when a stand-in agent fetched it."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests import tools_fakes

PLANE = "https://plane.example"


@dataclass
class Machine:
    home: Path
    bin: Path
    log: Path
    state: Path

    def calls(self, tool: str | None = None) -> list[list[str]]:
        return tools_fakes.calls(self.log)

    def fetched(self) -> bool:
        return Path(str(self.state) + ".fetched").exists()


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, runtimes: tuple[str, ...] = ("claude",)) -> Machine:
    from axor_wrap import connection
    from axor_wrap.tools import check, report

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = tmp_path / "bin"
    for name in runtimes:
        tools_fakes.write_cli(bin_dir, name, "agent_cli")
    tools_fakes.write_cli(bin_dir, "orca-ide", "orca")
    tools_fakes.write_cli(bin_dir, "bb", "bb")
    tools_fakes.write_cli(bin_dir, "t3", "t3")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.delenv("ORCA_CLI_COMMAND", raising=False)
    for name in ("BB_CLAUDE_CODE_EXECUTABLE", "BB_CODEX_BRIDGE_APP_SERVER_COMMAND", "FAKE_AGENT",
                 "FAKE_ORCA", "FAKE_VERSION", "FAKE_CUSTOM", "FAKE_T3", "T3CODE_HOME", "T3CODE_INSTALL_BIN_DIR"):
        monkeypatch.delenv(name, raising=False)
    log, state = tmp_path / "calls.jsonl", tmp_path / "fake-state.json"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("FAKE_STATE", str(state))
    connection.save(PLANE, "machine-key")
    machine = Machine(home, bin_dir, log, state)
    monkeypatch.setattr(check, "plane_seen", lambda url, key, mid: (
        lambda nonce: {"nonce": nonce, "seen": machine.fetched(), "reads": int(machine.fetched())}))
    # no bb process of the real computer is read
    monkeypatch.setattr("axor_wrap.tools.bb.bb_environs", lambda proc=None: [])
    monkeypatch.setattr("axor_wrap.tools.t3code.t3_environs", lambda proc=None: [])
    report.forget()
    return machine
