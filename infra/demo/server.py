"""Private origins for the Access-protected demo, with fixed API destinations."""

import base64
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import subprocess
from threading import BoundedSemaphore, Thread
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bridge import Bridge, worker_listener


ROOT = Path(__file__).parent
SERVICES = json.loads((ROOT / "services.json").read_text())
LANES = {"lane-01", "lane-02"}
PRODUCTS = ["opensre", "nuphos-claude", "signoz-agent", "holmesgpt"]
HOSTS = json.loads(os.environ["DEMO_HOSTS"])
ORIGINS = json.loads(os.environ["DEMO_LINKS"])
ISSUER = os.environ["ACCESS_ISSUER"]
AUDIENCES = json.loads(os.environ["ACCESS_AUDIENCES"])
CATALOGUE = Path(os.environ.get("DEMO_CATALOGUE", "/catalogue/cases.json"))
CALLS = BoundedSemaphore(2)
BRIDGE = Bridge()
COMMANDS = BoundedSemaphore(4)
MAX_OUTPUT = 128 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirect)


def audit(actor, operation, lane, service, result):
    print(json.dumps({
        "event": "demo_api", "time": datetime.now(timezone.utc).isoformat(),
        "actor": actor, "operation": operation, "lane": lane,
        "service": service, "result": result,
    }), flush=True)


def api_operation(service, lane, user_input):
    spec = SERVICES[service]
    if spec.get("requiresLease"):
        raise PermissionError("此操作等待 harness 租約接線")
    if not isinstance(user_input, dict) or user_input.keys() - spec["input"].keys():
        raise ValueError("輸入欄位與操作範本不符")
    arguments = {**user_input, **spec.get("fixed", {})}
    target = f"{service}.sre-bench-{lane}.svc.cluster.local:{spec['port']}"
    if "path" in spec:
        method = spec.get("http", "GET")
        if service == "quote":
            count = arguments.get("numberOfItems")
            if type(count) is not int or not 0 <= count <= 20:
                raise ValueError("件數須介於 0 和 20")
        request = Request(
            f"http://{target}{spec['path']}",
            data=json.dumps(arguments).encode() if method == "POST" else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with HTTP.open(request, timeout=4) as response:
            output = response.read(MAX_OUTPUT + 1)
            media = response.headers.get_content_type()
        if len(output) > MAX_OUTPUT:
            raise OSError("Upstream response too large")
        return json.loads(output) if media == "application/json" else output.decode("utf-8", "replace")

    result = subprocess.run(
        ["/usr/local/bin/grpcurl", "-plaintext", "-max-time", "4", "-max-msg-sz", str(MAX_OUTPUT),
         "-import-path", str(ROOT), "-proto", "demo.proto", "-d", "@", target, spec["method"]],
        input=json.dumps(arguments).encode(), capture_output=True, timeout=5, check=False,
    )
    if result.returncode:
        raise OSError("gRPC call failed")
    return json.loads(result.stdout or b"{}")


def slo_snapshot(lane):
    metric = f'srebench_lane="{lane}"'
    checkout = f'srebench_checkout_requests_total{{{metric}}}'
    failed = f'srebench_checkout_requests_total{{{metric},outcome="error"}}'
    latency = f'srebench_checkout_duration_seconds_bucket{{{metric},outcome="success"}}'
    ledger = f'srebench_ledger_delay_seconds_bucket{{{metric}}}'
    expressions = {
        "success": f"(1 - (sum(increase({failed}[5m])) or vector(0)) / sum(increase({checkout}[5m]))) * 100",
        "checkout": f"histogram_quantile(0.95, sum by (le) (rate({latency}[5m]))) * 1000",
        "ledger": f"histogram_quantile(0.95, sum by (le) (rate({ledger}[5m])))",
    }
    snapshot = {}
    for name, expression in expressions.items():
        query = urlencode({"query": expression})
        with HTTP.open(f"http://prometheus.sre-bench-observability.svc.cluster.local:9090/api/v1/query?{query}", timeout=2) as response:
            results = json.loads(response.read(MAX_OUTPUT))["data"]["result"]
        value = float(results[0]["value"][1]) if results else math.nan
        snapshot[name] = value if math.isfinite(value) else None
    return {**snapshot, "time": datetime.now(timezone.utc).isoformat()}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *_):
        pass

    def reply(self, status, content, media="application/json"):
        body = json.dumps(content, ensure_ascii=False).encode() if media == "application/json" else content
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def identity(self):
        # NetworkPolicy gives only cloudflared access to this port. Its per-host
        # Access config verifies the signature and audience before forwarding.
        host = self.headers.get("Host", "")
        service = HOSTS.get(host)
        tokens = self.headers.get_all("Cf-Access-Jwt-Assertion", [])
        if not service or len(tokens) != 1 or len(tokens[0]) > 16000:
            raise PermissionError
        try:
            _, payload, _ = tokens[0].split(".")
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            email = claims["email"]
            if (claims["iss"] != ISSUER or not isinstance(claims["aud"], list)
                    or AUDIENCES[service] not in claims["aud"]
                    or claims["exp"] <= datetime.now(timezone.utc).timestamp()
                    or not re.fullmatch(r"[^@\s]+@corvoai\.io", email, re.IGNORECASE)):
                raise PermissionError
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            raise PermissionError from error
        return service, email

    def coordinator(self, action, actor, lane, **arguments):
        if not COMMANDS.acquire(blocking=False):
            self.reply(429, {"error": "演練控制台忙碌"})
            return
        try:
            status, body = BRIDGE.request({"action": action, "actor": actor, "lane": lane, **arguments})
        finally:
            COMMANDS.release()
        self.reply(status, body)

    def do_GET(self):
        if self.path == "/ready":
            self.reply(200, {"ready": True})
            return
        try:
            service, actor = self.identity()
        except PermissionError:
            self.reply(403, {"error": "需要 Cloudflare Access"})
            return
        if self.path == "/api/config":
            self.reply(200, {
                "service": service, "operation": SERVICES.get(service), "links": ORIGINS,
                "products": PRODUCTS,
            })
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/api/run/state" and service == "demo":
            lanes = parse_qs(parsed.query).get("lane", [])
            if len(lanes) != 1 or lanes[0] not in LANES:
                self.reply(400, {"error": "請選擇 lane"})
                return
            self.coordinator("state", actor, lanes[0])
            return
        if parsed.path == "/api/slo" and service == "demo":
            lanes = parse_qs(parsed.query).get("lane", [])
            if len(lanes) != 1 or lanes[0] not in LANES:
                self.reply(400, {"error": "請選擇 lane"})
                return
            lane = lanes[0]
            if not CALLS.acquire(blocking=False):
                self.reply(429, {"error": "觀測查詢忙碌"})
                return
            try:
                snapshot = slo_snapshot(lane)
            except (OSError, KeyError, ValueError):
                self.reply(502, {"error": "目前無法讀取 Prometheus"})
            else:
                self.reply(200, snapshot)
            finally:
                CALLS.release()
            return
        if self.path == "/api/catalogue" and service == "demo":
            try:
                cases = json.loads(CATALOGUE.read_text())
            except (OSError, ValueError):
                self.reply(503, {"error": "案例目錄尚未掛載"})
            else:
                self.reply(200, cases)
            return
        static = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if self.path in static:
            name, media = static[self.path]
            self.reply(200, (ROOT / name).read_bytes(), media)
        else:
            self.reply(404, {"error": "找不到此頁面"})

    def do_POST(self):
        try:
            service, actor = self.identity()
            if self.headers.get("Origin") != f"https://{self.headers['Host']}":
                raise PermissionError
        except PermissionError:
            self.reply(403, {"error": "需要同站的 Access 工作階段"})
            return
        if service == "demo" and self.path in {"/api/run/inject", "/api/run/restore"}:
            action = self.path.rsplit("/", 1)[-1]
            argument = "case_id" if action == "inject" else "run_id"
            pattern = r"[A-Za-z0-9_-]{1,80}" if action == "inject" else r"[a-f0-9]{32}"
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 1024:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if set(body) != {"lane", argument} or body["lane"] not in LANES or not re.fullmatch(pattern, body[argument]):
                    raise ValueError
            except (ValueError, TypeError, OSError):
                self.reply(400, {"error": "演練操作參數錯誤"})
                return
            self.coordinator(action, actor, body.pop("lane"), **body)
            return
        if self.path != "/api/operate" or service not in SERVICES:
            self.reply(404, {"error": "找不到此操作"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if set(body) != {"lane", "input"} or body["lane"] not in LANES:
                raise ValueError
        except (ValueError, TypeError, OSError):
            self.reply(400, {"error": "請提供指定 lane 與 JSON 參數"})
            return
        lane = body["lane"]
        operation = SERVICES[service].get("method", SERVICES[service].get("path"))
        if not CALLS.acquire(blocking=False):
            self.reply(429, {"error": "操作頁忙碌，請稍後重試"})
            return
        try:
            value = api_operation(service, lane, body["input"])
        except PermissionError as error:
            audit(actor, operation, lane, service, "lease_required")
            self.reply(503, {"error": str(error)})
        except ValueError:
            audit(actor, operation, lane, service, "invalid_input")
            self.reply(400, {"error": "輸入參數無效"})
        except (OSError, subprocess.TimeoutExpired):
            audit(actor, operation, lane, service, "upstream_error")
            self.reply(502, {"error": "Lane API 無法完成要求"})
        else:
            audit(actor, operation, lane, service, "ok")
            self.reply(200, {"lane": lane, "operation": operation, "response": value})
        finally:
            CALLS.release()


if __name__ == "__main__":
    Thread(target=worker_listener, args=(BRIDGE,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8090), Handler).serve_forever()
