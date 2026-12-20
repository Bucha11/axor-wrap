"""`axor-wrap connect`: the machine's Control Plane, saved once, read by every command."""
from __future__ import annotations

import http.server
import json
import os
import stat
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from axor_wrap import connection
from axor_wrap.cli import main


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AXOR_PLANE_URL", raising=False)
    monkeypatch.delenv("AXOR_INGEST_KEY", raising=False)
    return tmp_path


@pytest.fixture
def plane() -> Iterator[str]:
    """A plane that accepts the key `good` and refuses any other."""

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            ok = self.path == "/v1/coding/policy" and self.headers.get("Authorization") == "Bearer good"
            self.send_response(200 if ok else 401)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_saved_once_read_everywhere(home: Path) -> None:
    assert connection.plane_url() is None
    p = connection.save("https://plane.example/", "ak_1")
    if os.name != "nt":            # Windows: an ACL instead (test_windows.py)
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert connection.plane_url() == "https://plane.example"
    assert connection.ingest_key() == "ak_1"


def test_the_environment_wins_and_never_pairs_with_another_planes_key(monkeypatch: pytest.MonkeyPatch) -> None:
    connection.save("https://plane.example", "ak_saved")
    monkeypatch.setenv("AXOR_PLANE_URL", "https://other.example")
    assert connection.plane_url() == "https://other.example"
    assert connection.ingest_key() is None


def test_connect_checks_the_key_before_saving(plane: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["connect", plane, "--key", "bad"]) != 0
    assert "refused this key" in capsys.readouterr().err
    assert connection.plane_url() is None
    assert main(["connect", plane, "--key", "good"]) == 0
    assert connection.plane_url() == plane and connection.ingest_key() == "good"
    assert main(["connect"]) == 0
    assert f"connected to {plane}" in capsys.readouterr().out
    assert main(["disconnect"]) == 0
    assert connection.plane_url() is None


def test_an_unreachable_plane_is_said_so(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["connect", "http://127.0.0.1:9", "--key", "x"]) != 0
    assert "cannot reach" in capsys.readouterr().err


def test_the_sidecar_reports_to_the_saved_plane(home: Path) -> None:
    from axor_wrap.agents.sidecar import Sidecar

    connection.save("https://plane.example", "ak_1")
    assert Sidecar(str(home), enforce=True, link_factory=lambda n: None).plane_url == "https://plane.example"


def test_a_link_takes_the_saved_key_only_for_its_own_plane() -> None:
    from axor_wrap.plane.link import _saved_key

    connection.save("https://plane.example", "ak_1")
    assert _saved_key("https://plane.example/") == "ak_1"
    assert _saved_key("https://elsewhere.example") is None


def test_sharing_a_skill_unconnected_says_how_to_connect(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    skill = home / "s"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\nhi\n")
    assert main(["skill", "share", str(skill)]) != 0
    assert "axor-wrap connect" in capsys.readouterr().err


def test_a_revoked_key_is_said_by_connect_and_at_session_start(
        plane: str, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from axor_wrap.agents.events import parse_event, render_decision
    from axor_wrap.agents.sidecar import Sidecar

    connection.save(plane, "revoked")       # the plane accepts only "good"
    assert main(["connect"]) != 0
    assert "refused this key" in capsys.readouterr().out
    car = Sidecar(str(home), enforce=True)
    car._open_link = lambda node_id, key="": None   # no telemetry in this test
    ev = parse_event("claude-code", {"hook_event_name": "SessionStart", "session_id": "s1",
                                     "cwd": str(home)})
    out, code = render_decision(ev, car.handle(ev))
    assert code == 0 and "refuses this machine's key" in json.loads(out)["systemMessage"]
    connection.save(plane, "good")
    out, _ = render_decision(ev, car.handle(ev))
    assert "systemMessage" not in (json.loads(out) if out else {})


@pytest.fixture
def keyed_plane() -> Iterator[tuple[str, dict]]:
    """A plane that accepts the key `good` and lists its operators' keys —
    `state["keys_status"]` changes how it answers for them; `state["paths"]`
    is every path asked."""
    state: dict = {"keys_status": 200, "paths": [],
                   "keys": {"you@x": "AB" * 32, "op_ui": "00" * 32}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state["paths"].append(self.path)
            status, body = 404, {}
            if self.headers.get("Authorization") != "Bearer good":
                status = 401
            elif self.path == "/v1/coding/policy":
                status = 200
            elif self.path == "/v1/coding/operator-keys":
                status, body = state["keys_status"], {"keys": state["keys"]}
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def test_connect_with_one_key_pins_the_planes_operator_keys(
        keyed_plane: tuple[str, dict], capsys: pytest.CaptureFixture[str]) -> None:
    from axor_wrap.agents.signed import fingerprint

    url, state = keyed_plane
    assert main(["connect", url, "--key", "good"]) == 0
    pinned = {"you@x": "ab" * 32, "op_ui": "00" * 32}
    assert connection.load()["operator_keys"] == pinned
    out = capsys.readouterr().out
    assert f"signed posture: 2 operator key(s), fingerprint {fingerprint(pinned)}" in out


def test_operator_keys_given_are_pinned_without_asking_the_plane(
        keyed_plane: tuple[str, dict], capsys: pytest.CaptureFixture[str]) -> None:
    url, state = keyed_plane
    assert main(["connect", url, "--key", "good", "--operator-key", "mine=" + "11" * 32]) == 0
    assert connection.load()["operator_keys"] == {"mine": "11" * 32}
    assert "/v1/coding/operator-keys" not in state["paths"]
    assert "signed posture: 1 operator key(s)" in capsys.readouterr().out


@pytest.mark.parametrize(("status", "keys", "why"), [
    (403, {"op": "00" * 32}, "does not show this key its operator keys"),
    (200, {}, "the plane lists none"),
])
def test_no_operator_keys_from_the_plane_is_the_open_posture_and_why(
        keyed_plane: tuple[str, dict], capsys: pytest.CaptureFixture[str],
        status: int, keys: dict, why: str) -> None:
    url, state = keyed_plane
    state["keys_status"], state["keys"] = status, keys
    assert main(["connect", url, "--key", "good"]) == 0
    assert "operator_keys" not in connection.load()
    out = capsys.readouterr().out
    assert "open posture" in out and why in out


def test_reconnecting_without_key_keeps_the_key_and_the_pins(
        keyed_plane: tuple[str, dict], capsys: pytest.CaptureFixture[str]) -> None:
    url, state = keyed_plane
    assert main(["connect", url, "--key", "good"]) == 0
    pinned = connection.load()["operator_keys"]
    state["keys"] = {"someone_else": "22" * 32}     # not taken without --key
    state["paths"].clear()
    capsys.readouterr()
    assert main(["connect", url]) == 0
    assert "/v1/coding/operator-keys" not in state["paths"]
    saved = connection.load()
    assert saved["key"] == "good" and saved["operator_keys"] == pinned
    assert "signed posture: 2 operator key(s)" in capsys.readouterr().out


def test_reconnecting_without_key_pins_when_nothing_is_pinned_yet(
        keyed_plane: tuple[str, dict], capsys: pytest.CaptureFixture[str]) -> None:
    url, state = keyed_plane
    state["keys"] = {}
    assert main(["connect", url, "--key", "good"]) == 0
    assert "operator_keys" not in connection.load()
    state["keys"] = {"op_ui": "00" * 32}       # an operator key made since
    capsys.readouterr()
    assert main(["connect", url]) == 0
    saved = connection.load()
    assert saved["key"] == "good" and saved["operator_keys"] == {"op_ui": "00" * 32}
    assert "signed posture: 1 operator key(s)" in capsys.readouterr().out


def test_connect_without_a_terminal_says_where_to_pair_later(
        plane: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """install.sh in CI, or with no one at the keyboard: nothing waits."""
    pytest.importorskip("cryptography")
    from axor_wrap.remote import host

    monkeypatch.setattr(host, "pair_main", lambda *a, **k: pytest.fail("no one can answer"))
    assert main(["connect", plane, "--key", "good"]) == 0
    out = capsys.readouterr().out
    assert "pair your phone later to drive this laptop's agents from it: " \
           "Sessions → Pair a phone" in out
    assert "scan with your phone" not in out


def test_connect_in_a_terminal_shows_the_pairing_qr(
        plane: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("cryptography")
    pytest.importorskip("qrcode")
    import functools
    import sys

    from axor_wrap.remote import pairing

    asked: list[tuple[str, str]] = []

    def fake_plane(method: str, path: str, body: dict | None = None) -> dict:
        asked.append((method, path.split("?")[0]))
        return {"requests": []} if "/pairings" in path else {}

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("axor_wrap.worker.http_client", lambda url, key: fake_plane)
    # no phone answers, and the window is over at once
    monkeypatch.setattr(pairing, "pair", functools.partial(pairing.pair, window=0))
    assert main(["connect", plane, "--key", "good"]) == 0
    out = capsys.readouterr().out
    assert "scan with your phone to drive this laptop's agents from it " \
           "(or later: Sessions → Pair a phone)" in out
    assert f"{plane}/#/sessions/pair?m=h-" in out
    assert "█" in out or "▀" in out                       # the QR itself
    assert ("POST", "/v1/machines/heartbeat") in asked      # the machine is the account's first
    assert "pair it later: Sessions → Pair a phone" in out


def test_a_team_runner_offers_no_phone_to_pair(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A runner key (the plane's Settings → runners) makes the machine the
    team's: the plane pairs no person's phone with it, so connect offers none."""
    pytest.importorskip("cryptography")
    import sys

    from axor_wrap.remote import host

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("Authorization") != "Bearer runner-key":
                self.send_response(401)
                body: dict = {}
            else:
                self.send_response(200)
                body = {"runner": True} if self.path == "/v1/auth/status" else {}
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}"
        assert connection.is_runner(url, "runner-key") is True
        assert connection.is_runner(url, "someone-else") is False
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
        monkeypatch.setattr(host, "pair_main", lambda *a, **k: pytest.fail("a runner pairs no phone"))
        assert main(["connect", url, "--key", "runner-key"]) == 0
        out = capsys.readouterr().out
        assert "a team runner — it takes the jobs the team queues from the console" in out
        assert "scan with your phone" not in out and "pair your phone later" not in out
    finally:
        srv.shutdown()


def test_a_runners_command_pairs_the_phone_and_never_sends_the_code(
        home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("cryptography")
    from axor_wrap.remote.devices import Devices

    v = json.loads((Path(__file__).parent / "fixtures" / "invite-v1.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("AXOR_HOST_DIR", str(home / "host"))
    seen: list[str] = []
    answers = {"/v1/coding/policy": {}, "/v1/auth/status": {"runner": True},
               "/v1/runners/invite": {"box": v["box"]}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(f"{self.path} {self.headers.get('Authorization')}")
            self.send_response(200 if self.path in answers else 404)
            self.end_headers()
            self.wfile.write(json.dumps(answers.get(self.path, {})).encode())

        def log_message(self, *a: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    try:
        assert main(["connect", url, "--key", f"good+{v['code'][:-1]}"]) != 0      # cut short
        assert not seen and connection.plane_url() is None
        assert main(["connect", url, "--key", f"good+{v['code']}"]) == 0
    finally:
        srv.shutdown()
    assert connection.ingest_key() == "good"
    assert list(Devices().load()) == [v["devices"][0]["id"]]
    assert "chats with" in capsys.readouterr().out
    assert any("/v1/runners/invite Bearer good" in s for s in seen)
    assert not any(v["code"][:8] in s for s in seen)
