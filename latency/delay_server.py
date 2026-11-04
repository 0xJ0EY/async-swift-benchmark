#!/usr/bin/env python3
"""An HTTP server that answers each request after the latency it asks for, `GET /user?ms=10`, standing in for a service
or a database, so how long a workload waits is known and the same for both variants.

It answers requests at the same time, each on a thread of its own, and counts how many are in flight at once:
`GET /stats` gives the most since `GET /reset`, which tells whether a variant overlaps its requests.

    python3 latency/delay_server.py --port 8765
"""

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.in_flight = 0
        self.peak = 0
        self.requests = 0

    def enter(self) -> None:
        with self.lock:
            self.in_flight += 1
            self.requests += 1
            self.peak = max(self.peak, self.in_flight)

    def leave(self) -> None:
        with self.lock:
            self.in_flight -= 1

    def reset(self) -> None:
        with self.lock:
            self.peak = self.in_flight
            self.requests = 0


STATE = State()


class Handler(BaseHTTPRequestHandler):
    # Keep-alive, so a client's connections are reused, as they would be with a real service
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        url = urlparse(self.path)

        if url.path == "/stats":
            with STATE.lock:
                return self._reply({"peak": STATE.peak, "requests": STATE.requests})
        if url.path == "/reset":
            STATE.reset()
            return self._reply({})

        latency_ms = float(parse_qs(url.query).get("ms", ["0"])[0])
        STATE.enter()
        try:
            time.sleep(latency_ms / 1000)
            self._reply({"path": url.path, "latency_ms": latency_ms})
        finally:
            STATE.leave()

    def _reply(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    print(f"listening on {args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
