"""Native product alert transports. CLI execution stays in the product sandbox."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from socket import AF_UNIX, SOCK_STREAM, socket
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
def holmes_alertmanager(alerts, check):
    """Single-investigation read-only origin for the isolated Holmes transport."""
    if len(alerts) != 1:
        raise ValueError("Holmes requires exactly one alert")
    body = json.dumps(alerts).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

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

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def opensre_launch(isolated_cli):
    def launch(prompt, rca_deadline, pr_deadline, check):
        return isolated_cli(("opensre", "--json", "ask", "--allowed-tool", "mcp__sandbox__propose_patch", "-"),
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


def holmes_launch(isolated_cli, config, forward):
    """Expose only the run's Alertmanager origin through the isolation boundary."""
    def launch(alerts, rca_deadline, pr_deadline, check):
        check()
        lane = alerts[0]["labels"]["srebench_lane"]
        with holmes_alertmanager(alerts, check) as origin, forward(origin) as isolated_origin:
            return isolated_cli(("holmes", "investigate", "alertmanager",
                                 "--alertmanager-url", isolated_origin, "--alertmanager-alertname", ALERT_NAME,
                                 "--alertmanager-label", f"srebench_lane={lane}", "-n", "1", "--config", config),
                                None, rca_deadline, pr_deadline, check)
    return launch
