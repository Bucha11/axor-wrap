"""No test reads or writes the real machine's Control-Plane connection."""
from __future__ import annotations

import os

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axor_wrap import connection

    monkeypatch.setattr(connection, "path", lambda: tmp_path / ".axor" / "connection.json")
    # and in every process a test starts (a tree's agents, their hooks and
    # sidecars): a test run by an agent under Axor once had its fake agents
    # report to the developer's real plane, and push to their phone
    monkeypatch.setenv(connection.ENV_FILE, str(tmp_path / ".axor" / "connection.json"))
    monkeypatch.delenv(connection.ENV_URL, raising=False)
    monkeypatch.delenv(connection.ENV_KEY, raising=False)


@pytest.fixture(autouse=True)
def _isolated_org_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads or writes the real machine's org trust state, nor
    takes a pinned root from the environment."""
    import hashlib

    monkeypatch.delenv("AXOR_ORG_ROOT", raising=False)
    monkeypatch.setattr(
        "axor_wrap.agents.signed._state_path",
        lambda pinned: tmp_path / ".axor" / "org" /
        f"{hashlib.sha256(pinned.encode()).hexdigest()[:16]}.json")


@pytest.fixture
def org():
    """A small org with a pinned root (tests/org_kit.py)."""
    pytest.importorskip("cryptography")
    from tests.org_kit import OrgKit

    return OrgKit()


@pytest.fixture(autouse=True)
def _isolated_machine_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads or writes the real machine's kept id."""
    from axor_wrap import machine

    monkeypatch.setattr(machine, "path", lambda: tmp_path / ".axor" / "host" / "machine.json")


@pytest.fixture(autouse=True)
def _isolated_host_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test, nor a hook it runs in a subprocess, writes the real machine's
    session records (~/.axor/host): a run without a scratch HOME once left
    hundreds of test sessions in the laptop's list."""
    monkeypatch.setenv("AXOR_HOST_DIR", str(tmp_path / ".axor" / "host"))


@pytest.fixture(autouse=True)
def _isolated_axor_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test writes the real ~/.axor state a sidecar keeps (the reputation
    book, file provenance — plans S4, W2)."""
    monkeypatch.setenv("AXOR_STATE_DIR", str(tmp_path / ".axor"))


@pytest.fixture(autouse=True)
def _isolated_uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test writes a phone's attachments under the real ~/.axor/uploads."""
    monkeypatch.setattr("axor_wrap.remote.uploads.root", lambda: tmp_path / ".axor" / "uploads")


@pytest.fixture(autouse=True)
def _no_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paused call is refused at once in tests (test_session_controls waits)."""
    monkeypatch.setattr("axor_wrap.agents.sidecar.HOLD_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test talks to the real systemctl / launchctl: with nothing to answer,
    `axor-wrap connect` finds no service manager and installs none."""
    monkeypatch.setattr("axor_wrap.service._run", lambda argv: (127, "not in tests"))


@pytest.fixture(autouse=True)
def _no_fixed_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon's loopback API (axor_wrap.remote.local) listens on a port
    the system picks in tests, never on the real daemon's fixed ones."""
    monkeypatch.setattr("axor_wrap.remote.local.local_ports", lambda: (0,))


@pytest.fixture(autouse=True)
def _home_from_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows reads the home folder from USERPROFILE, never HOME: there, a
    test's HOME is made what ``~`` means too, as it is elsewhere."""
    import os

    if os.name != "nt":
        return
    real = os.path.expanduser

    def expanduser(path):  # noqa: ANN001, ANN202
        text, home = os.fspath(path), os.environ.get("HOME")
        if home and (text == "~" or text.startswith(("~/", "~\\"))):
            return home + text[1:]
        return real(path)

    monkeypatch.setattr(os.path, "expanduser", expanduser)


@pytest.fixture(autouse=True)
def _no_accounts_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat writes hooks into an account folder that has none: in
    tests it reports no accounts (tests/test_remote_accounts.py calls the
    real one, in a temporary home)."""
    monkeypatch.setattr("axor_wrap.remote.accounts.report", lambda: [])


@pytest.fixture(autouse=True)
def _no_trust_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """A spawn marks its folder trusted in the agent's config: in tests it
    writes nothing (tests/test_remote_accounts.py calls the real one, in a
    temporary home)."""
    monkeypatch.setattr("axor_wrap.remote.accounts.trust_folder", lambda *a: None)


@pytest.fixture
def stop_sidecar():  # noqa: ANN201
    """Ends the sidecar a test started at ``sock``: by its command line
    (pkill), or on Windows by the pid in its endpoint file."""
    import json
    import os
    import subprocess

    def stop(sock: str) -> None:
        if os.name != "nt":
            subprocess.run(["pkill", "-f", "--", f"--socket {sock}"], check=False)
            return
        try:
            pid = json.loads(Path(sock).read_text(encoding="utf-8"))["pid"]
        except (OSError, ValueError, KeyError):
            return
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)

    return stop


@pytest.fixture(autouse=True)
def _no_shim_on_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `connect` in a test installs the shim: it would write the
    real user PATH or rc files (test_connect_shim calls the real one)."""
    monkeypatch.setattr("axor_wrap.cli._install_shims", lambda agents: None)


@pytest.fixture(autouse=True)
def _tests_folders_are_not_temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test's folders live in the system's temporary one, which the
    daemon never serves (a job's scratch copy): point it elsewhere."""
    from axor_wrap import daemon

    monkeypatch.setattr(daemon, "_temp_root", lambda: str(tmp_path / "system-temp"))


@pytest.fixture(autouse=True)
def _no_provider_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider accounts the plane holds for this machine are a process's:
    each test starts with none (axor_wrap.remote.providers.PLANE)."""
    from axor_wrap.remote import providers

    monkeypatch.setattr(providers, "PLANE", providers.Accounts())


@pytest.fixture(autouse=True)
def _no_windows_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """In WSL no test finds the real Windows daemon's bridge folder
    (/mnt/c/Users/<user>/.axor/wsl-bridge): only a test's own."""
    monkeypatch.setattr("axor_wrap.remote.wsl_bridge.USERS_ROOT", tmp_path / "windows-users")


@pytest.fixture(autouse=True)
def _trust_node_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in agents tests run as tree nodes fire the hooks themselves:
    the operator's opt-in (plan R1) for them."""
    monkeypatch.setenv("AXOR_TRUST_NODE_COMMANDS", "1")


@pytest.fixture(autouse=True)
def _no_cli_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks an agent CLI installed on this machine what it supports
    (test_hooks_stay_on does, with its own stand-in)."""
    monkeypatch.setattr("axor_wrap.agents.hooks_on._asked", lambda argv, env: "")


# a swarm's program runs its checks in a sandbox and its agents in process
# groups: Linux and macOS (programs_here.entry refuses it on Windows, in words)
_NOT_ON_WINDOWS = (
    "test_program_gate.py", "test_program_gate_honest.py", "test_program_finish.py",
    "test_program_run.py", "test_program_train.py", "test_program_misled.py", "test_live.py", "test_lead_run.py",
    "test_lead_at_neighbour.py", "test_solo.py", "test_swarm_recovery.py", "test_programs_here.py",
    "test_a_restarted_host_kills_the_agents_it_left_behind",
    "test_a_term_ends_the_daemon_through_its_finally",
    "test_the_gate_refuses_a_head_that_drops_a_test_and_names_the_belief_gap",
    "test_a_route_s_own_pytest_command_runs_in_the_sandbox_and_its_report_is_read",
    "test_a_head_merged_before_a_crash_is_in_and_one_with_no_change_says_so",
    "test_a_check_that_prints_bytes_is_still_read",
    "test_worktrees_review_the_named_head_resume_stopped_work_and_bring_in_merged_work",
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if os.name != "nt":
        return
    for item in items:
        # by its name, or it runs a program with test_solo's fixture
        if any(name in item.nodeid for name in _NOT_ON_WINDOWS) or "solo" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.skip(reason="a swarm's program does not run on Windows"))
