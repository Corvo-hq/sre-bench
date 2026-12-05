"""Private payment and carrier APIs for synthetic orders."""

import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = os.environ["MOCK_MODE"]
DB = "/data/payment.sqlite3"


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, value, content_type="application/json"):
        body = json.dumps(value).encode() if content_type == "application/json" else str(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ready":
            self.respond(200, {"ready": True})
        elif self.path == "/transactions" and MODE == "payment":
            with sqlite3.connect(DB) as conn:
                receipts = conn.execute(
                    "SELECT trace_id, transaction_id, created FROM payments ORDER BY created"
                ).fetchall()
            self.respond(200, receipts)
        else:
            self.respond(404, {"error": "Unknown path"})

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 4096:
                raise ValueError("Invalid body size")
            payload = json.loads(self.rfile.read(size))
            if self.path == "/getquote" and MODE == "carrier":
                count = payload["numberOfItems"]
                if type(count) is not int or count < 0:
                    raise ValueError("Invalid item count")
                self.respond(200, f"{8 + 2 * count}.00", "text/plain")
            elif self.path == "/charge" and MODE == "payment":
                trace_id, transaction_id = payload["key"], payload["transactionId"]
                if not all(isinstance(value, str) and 1 <= len(value) <= 64
                           for value in (trace_id, transaction_id)):
                    raise ValueError("Invalid receipt")
                with sqlite3.connect(DB) as conn:
                    conn.execute(
                        "INSERT INTO payments VALUES (?, ?, ?) ON CONFLICT(trace_id) DO NOTHING",
                        (trace_id, transaction_id, time.time()),
                    )
                    saved = conn.execute(
                        "SELECT transaction_id FROM payments WHERE trace_id = ?", (trace_id,)
                    ).fetchone()[0]
                self.respond(200, {"transactionId": saved})
            else:
                self.respond(404, {"error": "Unknown path"})
        except (KeyError, TypeError, ValueError):
            self.respond(400, {"error": "Invalid request"})


if __name__ == "__main__":
    if MODE == "payment":
        with sqlite3.connect(DB) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS payments (trace_id TEXT PRIMARY KEY, "
                "transaction_id TEXT UNIQUE NOT NULL, created REAL NOT NULL)"
            )
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
