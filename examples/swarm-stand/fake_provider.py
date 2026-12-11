"""A fake Messages API for the stand: answers every POST /v1/messages with a
fixed usage, so the hosts' meters have something real to price. It checks
the key, so an agent that skips its host's meter is refused.

    python fake_provider.py --port 8420 --key sk-stand --input 10000 --output 1000
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8420)
    ap.add_argument("--key", required=True)
    ap.add_argument("--input", type=int, default=10_000)
    ap.add_argument("--output", type=int, default=1_000)
    args = ap.parse_args()
    calls = {"n": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:
            pass

        def _send(self, status: int, doc: dict) -> None:
            out = json.dumps(doc).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self) -> None:
            self._send(200, {"calls": calls["n"]})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
            if self.headers.get("x-api-key") != args.key:
                self._send(401, {"type": "error", "error": {"type": "authentication_error"}})
                return
            calls["n"] += 1
            self._send(200, {"type": "message", "model": body.get("model", ""),
                             "content": [{"type": "text", "text": "ok"}],
                             "stop_reason": "end_turn",
                             "usage": {"input_tokens": args.input, "output_tokens": args.output}})

    ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()


if __name__ == "__main__":
    main()
