"""The laptop's connection to the plane is kept between calls (worker.http_client)."""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from axor_wrap import worker as w


class _Plane(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        self.peers: list[tuple] = []
        self.status = 200
        self.hang_up = False            # close after an answer without saying so

        class Answer(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                self.server.peers.append(self.client_address)
                got = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                out = json.dumps({"got": json.loads(got or "null"),
                                  "auth": self.headers["Authorization"], "path": self.path}).encode()
                self.send_response(self.server.status)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                self.close_connection = self.server.hang_up

            do_GET = do_POST

            def log_message(self, *_: object) -> None:
                pass

        super().__init__(("127.0.0.1", 0), Answer)


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Plane]:
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server = _Plane()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _client(plane: _Plane) -> w.Http:
    return w.http_client(f"http://127.0.0.1:{plane.server_port}", "k")


def test_one_connection_carries_many_calls(plane: _Plane) -> None:
    call = _client(plane)
    assert call("POST", "/v1/x?a=1", {"n": 1}) == {"got": {"n": 1}, "auth": "Bearer k", "path": "/v1/x?a=1"}
    call("GET", "/v1/y", None)
    plane.status = 502
    with pytest.raises(w.WorkerError) as err:
        call("POST", "/v1/x", {})
    assert err.value.status == 502
    plane.status = 200
    call("POST", "/v1/x", {})
    assert len(plane.peers) == 4 and len(set(plane.peers)) == 1


def test_each_thread_has_its_own(plane: _Plane) -> None:
    call = _client(plane)
    call("GET", "/", None)
    t = threading.Thread(target=call, args=("GET", "/", None))
    t.start()
    t.join()
    assert len(set(plane.peers)) == 2


def test_a_connection_the_server_closed_is_not_written_to(plane: _Plane) -> None:
    import time

    call = _client(plane)
    plane.hang_up = True
    for n in range(3):
        assert call("POST", "/v1/x", {"n": n})["got"] == {"n": n}
        time.sleep(0.05)
    assert len(plane.peers) == 3                  # each taken once
    assert len(set(plane.peers)) == 3


def test_a_plane_that_is_gone_is_a_worker_error() -> None:
    server = _Plane()
    port = server.server_port
    server.server_close()
    with pytest.raises(w.WorkerError) as err:
        w.http_client(f"http://127.0.0.1:{port}", "k")("GET", "/", None)
    assert err.value.status is None
