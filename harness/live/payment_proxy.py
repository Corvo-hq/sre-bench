"""Controlled private payment fixture quota in front of the lane receipt store."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from os import write
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROFILE = Path("/runtime/profile.json")
ORIGIN = "http://sre-bench-payment-origin:8080"
TENANTS = {"6546560a": "tenant-a", "6546560b": "tenant-b"}
TRACE = re.compile(r"(6546560a|6546560b)[a-f0-9]{24}")


class Payment(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, body, retry_after=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if retry_after:
            self.send_header("Retry-After", retry_after)
        self.end_headers()
        self.wfile.write(body)

    def forward(self, body=None):
        try:
            request = Request(ORIGIN + self.path, data=body, headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=1.5) as response:
                self.respond(response.status, response.read(8_000_001))
        except HTTPError as error:
            error.close()
            self.respond(error.code, b"{}")
        except (OSError, ValueError):
            self.respond(502, b"{}")

    def do_GET(self):
        if self.path in ("/ready", "/transactions"):
            self.forward()
        else:
            self.respond(404, b"{}")

    def do_POST(self):
        if self.path != "/charge":
            self.respond(404, b"{}")
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 4096:
                raise ValueError("Invalid charge size")
            body = self.rfile.read(size)
            trace = json.loads(body)["key"]
        except (ValueError, TypeError, KeyError):
            self.respond(400, b"{}")
            return
        try:
            profile = json.loads(PROFILE.read_bytes()) or {}
        except (ValueError, OSError):
            profile = {}
        if (isinstance(trace, str) and TRACE.fullmatch(trace)
                and profile.get("profile") in ("payment-mock-rate-limit", "p1-ba4a29d4ae7bf7f4")
                and profile.get("condition") == TENANTS[trace[:8]]
                and profile.get("intensity") in (10, 20, 35)
                and int(trace[-8:-1], 16) % 100 < profile["intensity"]):
            self.respond(429, b'{"error":"fixture quota exceeded"}', retry_after="1")
            payload = json.dumps({"trace": trace, "time": time.time()})
            write(1, f"K656_OBS_12 {payload}\n".encode())
            return
        self.forward(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Payment).serve_forever()
