"""Bridge the pinned native observer to a product's private Unix relay."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
from socketserver import ThreadingUnixStreamServer
from threading import BoundedSemaphore, Thread
from urllib.parse import parse_qs, urlencode, urlsplit


MAX_BODY = 1024 * 1024


def holmes_health_request(name, path):
    """Translate only the pinned native toolsets' registration queries."""
    if name not in {"loki", "tempo"}:
        return path, None
    target = urlsplit(path)
    params = parse_qs(target.query, keep_blank_values=True)
    if (name == "loki" and target.path == "/loki/api/v1/query_range"
            and set(params) == {"query", "start", "end", "limit"}
            and params["query"] == ['{job="test_endpoint"}'] and params["limit"] == ["1"]
            and len(params["start"]) == len(params["end"]) == 1):
        params["query"] = ['{service_name="checkout"}']
        return (target.path + "?" + urlencode(params, doseq=True),
                {"status": "success", "data": {"resultType": "streams", "result": []}})
    if (name == "tempo" and target.path == "/api/search"
            and params == {"q": ['{ .service.name = "test-endpoint" }'], "limit": ["1"]}):
        return (target.path + "?" + urlencode({"q": '{ resource.service.name = "checkout" }', "limit": 1}),
                {"traces": []})
    return path, None


class PrivateOrigins:
    """Run bounded HTTP handlers on Unix sockets inside a single private directory."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve(strict=True)
        if not self.directory.is_dir() or self.directory.stat().st_mode & 0o077:
            raise PermissionError("Product origins require a private socket directory")

    @contextmanager
    def open(self, name, handler):
        if not re.fullmatch(r"[a-z]+", name):
            raise ValueError("Invalid product origin name")

        class Server(ThreadingUnixStreamServer):
            daemon_threads = True
            request_queue_size = 8
            slots = BoundedSemaphore(4)

            def process_request(self, request, address):
                if not self.slots.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, address)
                except BaseException:
                    self.slots.release()
                    raise

            def process_request_thread(self, request, address):
                try:
                    super().process_request_thread(request, address)
                finally:
                    self.slots.release()

        path = self.directory / f"{name}.sock"
        with Server(str(path), handler) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
            worker.start()
            try:
                yield
            finally:
                server.shutdown()
                worker.join()
                path.unlink(missing_ok=True)


class PrivateHandler(BaseHTTPRequestHandler):
    timeout = 4

    def log_message(self, *_):
        pass

    def address_string(self):
        return "local"

    def request_body(self, maximum=0):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
            raise ValueError("Unsupported request framing")
        length = int(lengths[0]) if lengths else 0
        if not 0 <= length <= maximum:
            raise ValueError("Invalid request size")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("Incomplete request")
        return body

    def respond(self, status, content, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def reject_method(self):
        self.respond(405, b'{"error":"read-only endpoint"}')

    do_POST = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_CONNECT = do_OPTIONS = do_TRACE = reject_method


@contextmanager
def observation_origin(origins, name, *, port, check):
    """Forward only to the coordinator's preselected loopback port-forward."""
    if name not in {"grafana", "prometheus", "loki", "tempo"} or not 0 < port <= 65535:
        raise ValueError("Invalid native observation origin")

    class Handler(PrivateHandler):
        def do_GET(self):
            connection = None
            try:
                check()
                if len(self.path) > 4096 or not self.path.startswith("/") or self.path.startswith("//"):
                    raise ValueError("Invalid observation path")
                body = self.request_body(4096 if self.command == "POST" else 0)
                headers = {"Accept": "application/json"}
                if self.command == "POST":
                    headers["Content-Type"] = self.headers.get_content_type()
                path, health_reply = holmes_health_request(name, self.path) if self.command == "GET" else (self.path, None)
                connection = HTTPConnection("127.0.0.1", port, timeout=9)
                connection.request(self.command, path, body or None, headers)
                with connection.getresponse() as response:
                    content = response.read(MAX_BODY + 1)
                    if response.status >= 300 or len(content) > MAX_BODY:
                        self.respond(response.status if 400 <= response.status < 500 else 502,
                                     b'{"error":"native observation unavailable"}')
                        return
                check()
                if health_reply is not None:
                    content = json.dumps(health_reply).encode()
                self.respond(200, content)
            except (OSError, RuntimeError, TimeoutError):
                self.respond(403, b'{"error":"observation capability unavailable"}')
            except (ValueError, HTTPException):
                self.respond(502, b'{"error":"native observation unavailable"}')
            finally:
                if connection is not None:
                    connection.close()

        do_POST = do_GET

    with origins.open(name, Handler):
        yield
