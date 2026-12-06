"""Trusted product-container entry point and loopback endpoint relay."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from queue import Empty, Queue
import signal
import socket
import sys
from threading import Lock, Thread
import time
from uuid import uuid4

from .process import Output, child, write_input
from .versions import installed
from .wire import BODY_LIMIT, HEADERS, PATHS, REPLY_LIMIT, Wire, pack, unpack

SCRATCH = "/tmp/product"


class Relay:
    def __init__(self, wire, deadline):
        self.wire = wire
        self.deadline = deadline
        self.pending = {}
        self.lock = Lock()

    def request(self, endpoint, path, headers, body):
        ident = uuid4().hex
        queue = Queue(maxsize=1)
        with self.lock:
            self.pending[ident] = queue
        try:
            self.wire.send(kind="http", id=ident, endpoint=endpoint, path=path, headers=headers, body=pack(body))
            return queue.get(timeout=max(0, self.deadline - time.monotonic()))
        finally:
            with self.lock:
                del self.pending[ident]

    def receive(self, process):
        try:
            while True:
                frame = self.wire.read()
                if frame["kind"] == "http-result":
                    with self.lock:
                        queue = self.pending.get(frame["id"])
                        if queue is not None:
                            queue.put_nowait(frame)
                elif frame["kind"] == "stdin":
                    if frame["body"]:
                        write_input(process, unpack(frame["body"], 8192), self.deadline)
                    else:
                        process.stdin.close()
                else:
                    raise ValueError("Unknown coordinator transport frame")
        except (EOFError, OSError, ValueError, KeyError):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def listen(self, endpoint):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(12)

            def do_POST(self):
                if self.path not in PATHS[endpoint]:
                    self.send_error(403)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= BODY_LIMIT or "Transfer-Encoding" in self.headers:
                        raise ValueError("Invalid product request body")
                    body = self.rfile.read(length)
                    if len(body) != length:
                        raise ValueError("Incomplete product request body")
                    headers = {name.lower(): value for name, value in self.headers.items()
                               if name.lower() in HEADERS}
                    result = relay.request(endpoint, self.path, headers, body)
                    response = unpack(result["body"], REPLY_LIMIT)
                except (Empty, OSError, ValueError):
                    self.send_error(502)
                    return
                self.send_response(result["status"])
                for key, value in result["headers"].items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def serve(entry, identity, workdir, source, sink):
    wire = Wire(source, sink)
    wire.send(kind="identity", value=identity)
    config = wire.read()
    if config["kind"] != "start":
        raise ValueError("Missing product start frame")
    deadline = time.monotonic() + config["seconds"]
    relay = Relay(wire, deadline)
    urls = {}
    with ExitStack() as servers:
        for endpoint, port in config["ports"].items():
            server = servers.enter_context(relay.listen(endpoint))
            Thread(target=server.serve_forever, daemon=True).start()
            servers.callback(server.shutdown)
            urls[f"http://127.0.0.1:{port}"] = f"http://127.0.0.1:{server.server_port}"
        env = {key: urls.get(value, value) for key, value in config["env"].items()}
        with child([*entry, *config["arguments"]], workdir, env) as process:
            Thread(target=relay.receive, args=(process,), daemon=True).start()
            limit = REPLY_LIMIT if "trace" in config["ports"] else 256_000
            output = Output(process, deadline, max_output=limit)
            while data := output.chunk():
                wire.send(kind="stdout", body=pack(data))
            wire.send(kind="exit", status=process.wait(timeout=max(0, deadline - time.monotonic())))


def check_boundary():
    if ({name for _, name in socket.if_nameindex()} != {"lo"}
            or os.getuid() != 65532
            or not os.statvfs("/").f_flag & os.ST_RDONLY
            or os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token")):
        raise PermissionError("Product container isolation is missing")


def main():
    check_boundary()
    identity, entry = installed()
    os.mkdir(SCRATCH, mode=0o700)
    serve(entry, identity, SCRATCH, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
