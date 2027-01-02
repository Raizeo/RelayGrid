"""Local delivery destination for scripts/compose_smoke.sh.

POST /hook records the JSON body it receives; GET /received returns every
body recorded so far. It runs inside the smoke-test Compose project only.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_received: list[object] = []
_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.path != "/hook":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            self.send_error(400)
            return
        with _lock:
            _received.append(body)
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        if self.path != "/received":
            self.send_error(404)
            return
        with _lock:
            data = json.dumps(_received).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        print(
            f"sink: {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}",
            flush=True,
        )


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
