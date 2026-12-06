"""Private carrier fixture with a region-specific response latency tail."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from os import close, write
from pathlib import Path
import re
from socket import SOL_SOCKET, SO_LINGER
from struct import pack
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROFILE = Path("/runtime/profile.json")
ORIGIN = "http://sre-bench-quote-origin:8080"
REGIONS = {"6546560a": "region-a", "6546560b": "region-b"}
TRACE = re.compile(r"00-(6546560[ab])[a-f0-9]{24}-[a-f0-9]{16}-[a-f0-9]{2}")
TTL = 40
CACHE = {}
CACHE_LOCK = Lock()
ORIGIN_SLOT = Lock()
ORIGIN_SERVICE_SECONDS = 0.035
MAX_ORIGIN_WAIT = 0.8
RETRYABLE_ERROR_SECONDS = 0.65


class CarrierServer(ThreadingHTTPServer):
    request_queue_size = 64


def current():
    try:
        return json.loads(PROFILE.read_bytes()) or {}
    except (ValueError, OSError):
        return {}


def record_event(marker, **fields):
    # Threaded handlers must write the marker, payload and newline together.
    payload = json.dumps({"time": time.time(), **fields})
    write(1, f"{marker} {payload}\n".encode())


class Carrier(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def forward(self, body=None):
        try:
            headers = {"Content-Type": "application/json"}
            if trace := self.headers.get("traceparent"):
                headers["traceparent"] = trace
            request = Request(ORIGIN + self.path, data=body, headers=headers)
            with urlopen(request, timeout=1.2) as response:
                data = response.read(4097)
                code = response.status if len(data) <= 4096 else 502
        except HTTPError as error:
            error.close()
            code, data = error.code, b""
        except OSError:
            code, data = 502, b""
        return code, data

    def cached_quote(self, body, bucket, region, settings):
        now = time.monotonic()
        aligned = settings.get("profile") in ("quote-aligned-expiry", "p1-174204d051643d4f") and (
            settings.get("condition") == region and settings.get("intensity") in (10, 20, 40)
        )
        ttl = settings["intensity"] if aligned else TTL
        offset = 0 if aligned else bucket * TTL / 16
        deadline = ((now - offset) // ttl + 1) * ttl + offset
        key = (region, bucket, body)
        with CACHE_LOCK:
            if len(CACHE) >= 128 and key not in CACHE:
                return 503, b""
            cached = CACHE.get(key)
        if cached and cached[0] == deadline:
            return 200, cached[1]
        if not ORIGIN_SLOT.acquire(timeout=MAX_ORIGIN_WAIT):
            return 503, b""
        waited = time.monotonic() - now
        try:
            with CACHE_LOCK:
                cached = CACHE.get(key)
            if cached and cached[0] == deadline:
                return 200, cached[1]
            started = time.monotonic()
            code, data = self.forward(body)
            time.sleep(max(0, ORIGIN_SERVICE_SECONDS - (time.monotonic() - started)))
            if code == 200:
                with CACHE_LOCK:
                    CACHE[key] = (deadline, data)
            if aligned and waited >= 0.15:
                record_event("K656_OBS_18", seconds=waited, region=region)
            return code, data
        finally:
            ORIGIN_SLOT.release()

    def respond(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ready":
            self.respond(*self.forward())
        else:
            self.respond(404, b"")

    def do_POST(self):
        if self.path != "/getquote":
            self.respond(404, b"")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError("Invalid quote size")
            body = self.rfile.read(size)
        except ValueError:
            self.respond(400, b"")
            return
        trace = self.headers.get("traceparent", "")
        match = TRACE.fullmatch(trace)
        started = time.monotonic()
        settings = current()
        if (match and settings.get("profile") in ("quote-hop-resets", "p1-851f8e1a9396971e")
                and settings.get("condition") == {"6546560a": "route-a", "6546560b": "route-b"}[match[1]]
                and settings.get("intensity") in (5, 10, 20)
                and int(trace[10:18], 16) % 100 < settings["intensity"]):
            self.connection.setsockopt(SOL_SOCKET, SO_LINGER, pack("ii", 1, 0))
            self.close_connection = True
            close(self.connection.detach())
            record_event("K656_OBS_16", trace=trace[3:35])
            return
        trace_id = trace[3:35]
        if (match and settings.get("profile") in ("quote-retry-cascade", "p1-12d1a0ba4effe36f")
                and settings.get("condition") == REGIONS[match[1]]
                and settings.get("intensity") in (10, 20, 35)
                and int(trace_id[-8:], 16) % 100 < settings["intensity"]):
            # Keep the checkout slot occupied across successive traffic bursts during the retry.
            time.sleep(RETRYABLE_ERROR_SECONDS)
            record_event("K656_OBS_17", trace=trace_id)
            self.respond(503, b"temporarily unavailable")
            return
        if match and trace_id[8:12] == "6535":
            code, data = self.cached_quote(body, int(trace_id[12], 16), REGIONS[match[1]], settings)
        else:
            code, data = self.forward(body)
        if (code == 200 and match and settings.get("profile") in ("carrier-mock-tail", "p1-4a289ecb92b44885")
                and settings.get("condition") == REGIONS[match[1]] and settings.get("intensity") in (
                    250, 400, 650
                ) and int(trace[26:32], 16) % 4 == 0):
            time.sleep(settings["intensity"] / 1000)
            elapsed = time.monotonic() - started
            if elapsed >= 0.25:
                record_event("K656_OBS_15", seconds=elapsed, region=REGIONS[match[1]])
        self.respond(code, data)


if __name__ == "__main__":
    CarrierServer(("0.0.0.0", 8080), Carrier).serve_forever()
