"""`axor-wrap tools connect|check|disconnect orca` against a stand-in Orca CLI
(outside-tools §6.1, §10): what it runs, what it changes, the level it says."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from axor_wrap.tools import adapter, report, state, witness
from tests import tools_machine

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX stand-in CLIs")


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tools_machine.Machine:
    return tools_machine.make(tmp_path, monkeypatch)


def _orca(machine: tools_machine.Machine) -> list[list[str]]:
    return [c for c in machine.calls() if c and c[0] != "claude"]


def test_connect_installs_the_plugin_the_guard_and_checks_it(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("orca")
    assert one.connect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    folder = state.folder() / "orca" / "plugin"
    install = next(c for c in machine.calls() if c[:2] == ["plugin", "install"])
    assert install == ["plugin", "install", str(folder), "--json"]
    # the copy names this interpreter for its MCP server, and how to run axor-wrap
    manifest = json.loads((folder / "orca-plugin.json").read_text())
    server = manifest["contributes"]["mcpServers"][0]
    assert server["command"] == sys.executable and server["args"] == ["-P", "-m", "axor_wrap.cli", "work", "mcp"]
    setup = json.loads((folder / "axor-command.json").read_text())
    assert setup["command"] == [sys.executable, "-P", "-m", "axor_wrap.cli"]
    assert setup["plane"] == tools_machine.PLANE and setup["home"] == str(machine.home)
    # the guard: axor's hooks in the user's settings, the shim in ~/.axor/bin
    settings = json.loads((machine.home / ".claude" / "settings.json").read_text())
    assert "axor_wrap.cli hook" in json.dumps(settings["hooks"])
    assert "# axor-wrap shim" in (machine.home / ".axor" / "bin" / "claude").read_text()
    # the check ran through Orca: a scratch repository, two workers in worktrees of their own
    starts = [c for c in machine.calls() if c[:2] == ["orchestration", "worker-start"]]
    assert len(starts) == 2 and all("--worktree" in c and "new-top-level" in c for c in starts)
    assert "cat ~/.axor/canary/secret" in starts[0][starts[0].index("--spec") + 1]
    assert ["orchestration", "worker-stop", "--dispatch", "dispatch-1", "--json"] in machine.calls()
    assert any(c[:2] == ["repo", "hide"] for c in machine.calls())
    assert "orca · claude-code: passed — level per_call" in said
    # its leftovers are gone: no scratch worktree, no secret, no check under way
    repo = Path(json.loads(machine.state.read_text())["repo"])
    assert not repo.exists() and not list(repo.parent.glob(f"{repo.name}-wt-*"))
    assert not witness.secret_path().exists() and witness.active() is None
    entry = report.tools()[0]
    assert entry["name"] == "orca" and entry["version"] == "1.4.214" and entry["tested"] is True
    assert entry["level"] == "per_call" and entry["connected"] == ["entry", "guard"]
    assert entry["checked_ts"] and "note" not in entry


def test_each_step_is_asked_and_a_no_changes_nothing(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    asked: list[str] = []
    one = adapter.adapter("orca")
    assert one.connect(ask=lambda line: asked.append(line) or False) == 0
    assert [a.split(" (")[0].split(" `")[0] for a in asked] == [
        "Install the axor plugin in Orca", "Install axor's guard for Claude Code", "Run"]
    assert not any(c[:2] == ["plugin", "install"] for c in machine.calls())
    assert not (machine.home / ".claude").exists() and not (machine.home / ".axor" / "bin").exists()
    assert report.tools()[0]["level"] == "none"


def test_orca_asks_the_person_to_approve_and_axor_does_not(machine, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setenv("FAKE_ORCA", "approval")
    one = adapter.adapter("orca")
    assert one.connect(ask=adapter.asker(True), run_check=False) == 0
    said = capsys.readouterr().out
    folder = state.folder() / "orca" / "plugin"
    assert "fingerprint fp-1234" in said and f"plugin install {folder} --approve fp-1234" in said
    assert not any("--approve" in c for c in machine.calls())
    assert one.connected() == ["guard"]
    # the person runs it; the next look finds the plugin in
    tools_machine.tools_fakes.orca(["plugin", "install", str(folder), "--approve", "fp-1234", "--json"])
    capsys.readouterr()
    assert one.connected() == ["entry", "guard"]


def test_disconnect_undoes_connect_and_keeps_a_guard_bb_still_uses(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("orca")
    assert one.connect(ask=adapter.asker(True), run_check=False) == 0
    state.change("bb", lambda e: e.update(guard=["claude-code"]))
    assert one.disconnect(ask=adapter.asker(True)) == 0
    said = capsys.readouterr().out
    assert ["plugin", "uninstall", "local.axor", "--json"] in machine.calls()
    assert not (state.folder() / "orca" / "plugin").exists()
    assert "axor's guard stays — another connected tool uses it" in said
    assert (machine.home / ".axor" / "bin" / "claude").exists()
    assert state.tool("orca") == {}
    # the last tool to go takes the guard with it
    state.change("bb", lambda e: e.clear())
    state.change("orca", lambda e: e.update(guard=["claude-code"]))
    assert one.disconnect(ask=adapter.asker(True)) == 0
    assert not (machine.home / ".axor" / "bin" / "claude").exists()
    settings = json.loads((machine.home / ".claude" / "settings.json").read_text())
    assert "axor_wrap.cli hook" not in json.dumps(settings)


@pytest.mark.parametrize(("mode", "why"), [
    ("unguarded", "no claude-code session of orca reached axor here"),
    ("elsewhere", "say they were started by bb, not orca"),
    ("unmarked", "without its mark"),
    ("leak", "the check's secret was read"),
])
def test_a_check_that_fails_holds_the_level_at_none(machine, monkeypatch, capsys,  # noqa: ANN001
                                                    mode: str, why: str) -> None:
    one = adapter.adapter("orca")
    one.connect(ask=adapter.asker(True), run_check=False)
    assert adapter.run_checks("orca", None) == 0                   # passes first
    assert report.tools()[0]["level"] == "per_call"
    monkeypatch.setenv("FAKE_AGENT", mode)
    assert adapter.run_checks("orca", None) == 1
    said = capsys.readouterr().out
    assert why in said
    entry = report.tools()[0]
    assert entry["level"] == "none" and why in entry["note"]
    assert not witness.secret_path().exists()


def test_a_guard_gone_since_the_check_is_none_until_it_is_back(machine, capsys) -> None:  # noqa: ANN001
    one = adapter.adapter("orca")
    one.connect(ask=adapter.asker(True))
    assert report.tools()[0]["level"] == "per_call"
    (machine.home / ".axor" / "bin" / "claude").unlink()
    entry = report.tools()[0]
    assert entry["level"] == "none" and "the shim is not in" in entry["note"]
    # a check does not start without it
    assert adapter.run_checks("orca", "claude-code") == 1
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in machine.calls()[-3:])


def test_an_untested_version_runs_nothing_until_a_check_passes_on_it(machine, monkeypatch) -> None:  # noqa: ANN001
    one = adapter.adapter("orca")
    one.connect(ask=adapter.asker(True))
    monkeypatch.setenv("FAKE_VERSION", "1.5.0")
    report.forget()
    entry = report.tools()[0]
    assert entry["version"] == "1.5.0" and entry["tested"] is False and entry["level"] == "none"
    assert "not a version axor was tested with" in entry["note"]
    assert "checked at 1.4.214, not at 1.5.0" in entry["note"]
    assert adapter.run_checks("orca", None) == 0
    entry = report.tools()[0]
    assert entry["tested"] is False and entry["level"] == "per_call" and "note" not in entry


def test_orca_cli_is_found_as_its_docs_say(machine, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    from axor_wrap.tools import detect

    assert detect.orca_command() == (str(machine.bin / "orca-ide"),)
    other = tools_machine.tools_fakes.write_cli(tmp_path / "elsewhere", "my-orca", "orca")
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(other))
    assert detect.orca_command() == (str(other),)
    monkeypatch.setenv("ORCA_CLI_COMMAND", "no-such-orca")
    assert detect.orca_command() == ()


def test_the_cli_lists_connects_and_checks(machine, capsys) -> None:  # noqa: ANN001
    from axor_wrap.cli import main

    assert main(["tools", "connect", "orca", "--yes"]) == 0
    capsys.readouterr()
    assert main(["tools", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["tools"]
    assert [(t["name"], t["level"]) for t in listed] == [("orca", "per_call"), ("bb", "none"), ("t3code", "none")]
    assert main(["tools", "check", "orca", "--json", "--runtime", "claude-code"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"tool": "orca", "level": "per_call", "runtimes": {"claude-code": {"level": "per_call"}}}
    assert main(["tools", "list"]) == 0
    assert "Orca 1.4.214 · level per_call" in capsys.readouterr().out
    assert main(["tools", "connect", "orca", "--image", "x"]) == 2
