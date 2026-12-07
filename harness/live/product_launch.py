"""Native product alert transports. CLI execution stays in the product sandbox."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from socket import AF_UNIX, SOCK_STREAM, socket
from socketserver import ThreadingUnixStreamServer
from threading import Thread
import time
from urllib.parse import urlsplit

from harness.product_alerts import ALERT_NAME


class UnixHTTP(HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        connection = socket(AF_UNIX, SOCK_STREAM)
        try:
            connection.settimeout(self.timeout)
            connection.connect(self.path)
        except BaseException:
            connection.close()
            raise
        self.sock = connection


def nuphos_launch(sockets, trigger_id, webhook_secret, collect, *, clock=time.time):
    """Deliver once to the native trigger, then await the fresh thread's output."""
    sockets = Path(sockets)
    if not sockets.is_absolute() or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", trigger_id):
        raise ValueError("Invalid scoped Nuphos endpoint")
    if not webhook_secret or any(char in webhook_secret for char in "\r\n"):
        raise ValueError("Invalid Nuphos webhook capability")

    def launch(payload, rca_deadline, pr_deadline, check):
        check()
        remaining = rca_deadline - clock()
        if remaining <= 0:
            raise TimeoutError("Nuphos trigger has expired")
        client = UnixHTTP(str(sockets / "alerts.sock"), min(remaining, 10))
        try:
            client.request("POST", f"/webhooks/{trigger_id}", json.dumps(payload).encode(),
                           {"Content-Type": "application/json", "X-Webhook-Secret": webhook_secret})
            response = client.getresponse()
            if not 200 <= response.status < 300:
                raise RuntimeError("Nuphos native webhook did not accept the alert")
        finally:
            client.close()
        check()
        return collect(rca_deadline, pr_deadline, check)

    return launch


@contextmanager
def holmes_alertmanager(alerts, check, socket_path=None):
    """Single-investigation read-only Alertmanager origin."""
    if len(alerts) != 1:
        raise ValueError("Holmes requires exactly one alert")
    body = json.dumps(alerts).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def address_string(self):
            return "local"

        def setup(self):
            super().setup()
            self.connection.settimeout(4)

        def do_GET(self):
            if urlsplit(self.path).path != "/api/v2/alerts":
                self.send_error(404)
                return
            try:
                check()
            except (OSError, RuntimeError):
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    address = ("127.0.0.1", 0) if socket_path is None else str(socket_path)
    server_type = ThreadingHTTPServer if socket_path is None else ThreadingUnixStreamServer
    with server_type(address, Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}" if socket_path is None else None
        finally:
            server.shutdown()
            worker.join()
            if socket_path is not None:
                socket_path.unlink(missing_ok=True)


def opensre_launch(isolated_cli, executable="opensre"):
    def launch(prompt, rca_deadline, pr_deadline, check):
        return isolated_cli((executable, "--json", "ask", "--ephemeral", "--allowed-tool",
                             "mcp__sandbox__propose_patch", "-"),
                            prompt, rca_deadline, pr_deadline, check)
    return launch


def claude_launch(isolated_cli, mcp_config, allowed_tools):
    def launch(prompt, rca_deadline, pr_deadline, check):
        return isolated_cli(("claude", "-p", "--output-format", "json", "--permission-mode", "default",
                             "--strict-mcp-config", "--mcp-config", mcp_config, "--tools", "",
                             "--disallowedTools", "WebSearch WebFetch Bash Edit Write NotebookEdit",
                             "--allowedTools", allowed_tools),
                            prompt, rca_deadline, pr_deadline, check)
    return launch


def holmes_command(executable, config, origin, lane):
    return (executable, "investigate", "alertmanager", "--alertmanager-url", origin, "--alertmanager-alertname",
            ALERT_NAME, "--alertmanager-label", f"srebench_lane={lane}", "-n", "1", "--config", config)


def holmes_launch(isolated_cli, config, forward):
    """Expose only the run's Alertmanager origin through the isolation boundary."""
    def launch(alerts, rca_deadline, pr_deadline, check):
        check()
        lane = alerts[0]["labels"]["srebench_lane"]
        with holmes_alertmanager(alerts, check) as origin, forward(origin) as isolated_origin:
            return isolated_cli(holmes_command("holmes", config, isolated_origin, lane),
                                None, rca_deadline, pr_deadline, check)
    return launch
