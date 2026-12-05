"""Relay bounded commands to the co-located harness worker over a port-forward."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Empty, Full, Queue
from secrets import compare_digest
from threading import Lock
from time import time
from uuid import uuid4

KEY = Path("/bridge/key")


class Bridge:
    def __init__(self):
        self.commands = Queue(maxsize=8)
        self.pending = {}
        self.lock = Lock()
        self.last_poll = 0

    def request(self, command):
        ident = uuid4().hex
        out = Queue(maxsize=1)
        with self.lock:
            if self.last_poll < time() - 6:
                return 503, {"error": "等待 harness worker 上線"}
            try:
                self.commands.put_nowait({**command, "id": ident, "expires": time() + 8})
            except Full:
                return 429, {"error": "演練控制台忙碌"}
            self.pending[ident] = out
        try:
            return out.get(timeout=9)
        except Empty:
            return 503, {"error": "worker 未確認，請先查詢 lane 狀態"}
        finally:
            with self.lock:
                self.pending.pop(ident, None)

    def receive(self):
        with self.lock:
            self.last_poll = time()
        while not self.commands.empty():
            try:
                command = self.commands.get_nowait()
            except Empty:
                break
            if command["expires"] > time():
                return command
        return None

    def reply(self, ident, status, body):
        with self.lock:
            result = self.pending.get(ident)
            if result and result.empty():
                result.put_nowait((status, body))


class WorkerHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def log_message(self, *_):
        pass

    def reply(self, status, body):
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        # Bind to loopback and require the exact address used by the port-forward
        # so a browser on the coordinator host cannot send a cross-origin command.
        try:
            key = KEY.read_text().strip()
        except OSError:
            self.reply(503, None)
            return
        if (self.headers.get("Host") != "127.0.0.1:18091" or len(key) != 64
                or not compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {key}".encode())
                or self.headers.get("Origin") or self.headers.get_content_type() != "application/json"):
            self.reply(403, None)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if self.path == "/poll" and data == {}:
                self.reply(200, self.server.bridge.receive())
            elif self.path == "/result" and data["status"] in {200, 202, 409, 422, 503}:
                self.server.bridge.reply(data["id"], data["status"], data["body"])
                self.reply(200, None)
            else:
                self.reply(404, None)
        except (KeyError, TypeError, ValueError):
            self.reply(400, None)


def worker_listener(bridge):
    # No Service, container port or NetworkPolicy allows this loopback listener.
    server = ThreadingHTTPServer(("127.0.0.1", 8091), WorkerHandler)
    server.bridge = bridge
    server.serve_forever()
