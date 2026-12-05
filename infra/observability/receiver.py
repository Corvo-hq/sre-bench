"""Record Alertmanager webhook deliveries for the benchmark harness."""

import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Receiver(BaseHTTPRequestHandler):
    def reply(self, status):
        self.send_response(status)
        self.end_headers()

    def do_GET(self):
        self.reply(200 if self.path == "/ready" else 404)

    def do_POST(self):
        if self.path != "/alertmanager":
            return self.reply(404)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 1024 * 1024:
                raise ValueError("Invalid payload size")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload["alerts"], list):
                raise ValueError("Missing alerts list")
        except (ValueError, KeyError, TypeError):
            return self.reply(400)
        print(json.dumps({"received_at": datetime.now(timezone.utc).isoformat(),
                          "payload": payload}), flush=True)
        self.reply(204)


ThreadingHTTPServer(("0.0.0.0", 8080), Receiver).serve_forever()
