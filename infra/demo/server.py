"""Read-only public catalogue and Access-protected demo operations."""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import subprocess
from threading import BoundedSemaphore, Thread
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt

from bridge import Bridge, worker_listener


ROOT = Path(__file__).parent
SERVICES = json.loads((ROOT / "services.json").read_text())
LANES = {"lane-01", "lane-02"}
PRODUCTS = ["opensre", "nuphos-claude", "signoz-agent", "holmesgpt"]
HOSTS = json.loads(os.environ["DEMO_HOSTS"])
PUBLIC_HOST = os.environ.get("DEMO_PUBLIC_HOST")
ORIGINS = json.loads(os.environ["DEMO_LINKS"])
ISSUER = os.environ["ACCESS_ISSUER"]
AUDIENCES = json.loads(os.environ["ACCESS_AUDIENCES"])
CATALOGUE = Path(os.environ.get("DEMO_CATALOGUE", "/catalogue/cases.json"))
PUBLIC_RESULTS = Path("/public-results/product-results.json")
CATALOGUE_ONLY = os.environ.get("DEMO_CATALOGUE_ONLY") == "true"
CALLS = BoundedSemaphore(2)
BRIDGE = Bridge()
COMMANDS = BoundedSemaphore(4)
MAX_OUTPUT = 128 * 1024
ACCESS_KEYS = jwt.PyJWKClient(f"{ISSUER}/cdn-cgi/access/certs", timeout=2)
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirect)


def audit(actor, operation, lane, service, result, *, case_id=None, run_id=None):
    print(json.dumps({
        "event": "demo_api", "time": datetime.now(timezone.utc).isoformat(),
        "actor": actor, "operation": operation, "lane": lane,
        "service": service, "case_id": case_id, "run_id": run_id, "result": result,
    }), flush=True)


def public_results():
    with PUBLIC_RESULTS.open("rb") as source:
        document = source.read(MAX_OUTPUT + 1)
    if len(document) > MAX_OUTPUT:
        raise ValueError("Public product results exceed the publication limit")
    records = json.loads(document)
    if not isinstance(records, list):
        raise ValueError("Public product results must be a list")
    result = []
    for record in records:
        if (not isinstance(record, dict) or record.get("product_id") not in PRODUCTS
                or record.get("status") not in {"completed", "failed"}
                or not isinstance(record.get("summary"), str) or len(record["summary"]) > 1200
                or not isinstance(record.get("observed_at"), str) or len(record["observed_at"]) > 35):
            raise ValueError("Invalid published product result")
        result.append({key: record[key] for key in ("product_id", "status", "observed_at", "summary")})
    return {"results": result}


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
        if self.command != "HEAD":
            self.wfile.write(body)

    def identity(self):
        # The tunnel and origin each verify the per-host Access token.
        host = self.headers.get("Host", "")
        service = HOSTS.get(host)
        tokens = self.headers.get_all("Cf-Access-Jwt-Assertion", [])
        if not service or len(tokens) != 1 or len(tokens[0]) > 16000:
            raise PermissionError
        try:
            token = tokens[0]
            if jwt.get_unverified_header(token).get("alg") != "RS256":
                raise PermissionError
            claims = jwt.decode(
                token, ACCESS_KEYS.get_signing_key_from_jwt(token).key, algorithms=["RS256"],
                issuer=ISSUER, audience=AUDIENCES[host], options={"require": ["exp", "email"]},
            )
            email = claims["email"]
            if not re.fullmatch(r"[^@\s]+@corvoai\.io", email, re.IGNORECASE):
                raise PermissionError
        except (jwt.PyJWTError, KeyError, ValueError, TypeError, OSError) as error:
            raise PermissionError from error
        return service, email.lower()

    def worker_request(self, action, actor, lane, **arguments):
        if CATALOGUE_ONLY:
            return 503, {"error": "目前僅開放案例瀏覽，等待共用演練排程接線"}
        if not COMMANDS.acquire(blocking=False):
            return 429, {"error": "演練控制台忙碌"}
        try:
            return BRIDGE.request({"action": action, "actor": actor, "lane": lane, **arguments})
        finally:
            COMMANDS.release()

    def read_page(self, service, *, public=False):
        if self.path == "/api/config":
            self.reply(200, {
                "service": service, "operation": SERVICES.get(service), "links": ORIGINS,
                "products": PRODUCTS, "catalogueOnly": public or CATALOGUE_ONLY, "publicBrowse": public,
            })
        elif self.path == "/api/catalogue" and service == "demo":
            try:
                cases = json.loads(CATALOGUE.read_text())
            except (OSError, ValueError):
                self.reply(503, {"error": "案例目錄尚未掛載"})
            else:
                self.reply(200, cases)
        elif self.path == "/api/product-results" and service == "demo" and PUBLIC_HOST:
            try:
                results = public_results()
            except (OSError, ValueError, TypeError):
                self.reply(503, {"error": "公開產品結果暫時無法載入"})
            else:
                self.reply(200, results)
        elif self.path in STATIC:
            name, media = STATIC[self.path]
            self.reply(200, (ROOT / name).read_bytes(), media)
        else:
            self.reply(404, {"error": "找不到此頁面"})

    def do_HEAD(self):
        if PUBLIC_HOST and self.headers.get("Host") == PUBLIC_HOST:
            self.read_page("demo", public=True)
        else:
            self.reply(405, {"error": "此方法未開放"})

    def do_GET(self):
        if PUBLIC_HOST and self.headers.get("Host") == PUBLIC_HOST:
            self.read_page("demo", public=True)
            return
        if self.path == "/ready":
            self.reply(200, {"ready": True})
            return
        try:
            service, actor = self.identity()
        except PermissionError:
            self.reply(403, {"error": "需要 Cloudflare Access"})
            return
        parsed = urlsplit(self.path)
        telemetry_action = {"/api/run/state": "state", "/api/slo": "slo"}.get(parsed.path)
        if telemetry_action and service == "demo":
            lanes = parse_qs(parsed.query).get("lane", [])
            if len(lanes) != 1 or lanes[0] not in LANES:
                self.reply(400, {"error": "請選擇 lane"})
                return
            self.reply(*self.worker_request(telemetry_action, actor, lanes[0]))
            return
        self.read_page(service)

    def do_POST(self):
        if PUBLIC_HOST and self.headers.get("Host") == PUBLIC_HOST:
            self.reply(403, {"error": "請從員工操作入口登入"})
            return
        service = HOSTS.get(self.headers.get("Host"))
        action = {
            "/api/run/inject": "inject",
            "/api/run/restore": "restore",
            "/api/operate": "operate",
        }.get(self.path)
        actor = None
        try:
            service, actor = self.identity()
            if self.headers.get("Origin") != f"https://{self.headers['Host']}":
                raise PermissionError
        except PermissionError:
            if action:
                audit(actor, action, None, service, 403)
            self.reply(403, {"error": "需要同站的 Access 工作階段"})
            return
        if service == "demo" and action in {"inject", "restore"}:
            argument = "case_id" if action == "inject" else "run_id"
            pattern = r"[A-Za-z0-9_-]{1,80}" if action == "inject" else r"[a-f0-9]{32}"
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 1024:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or set(body) != {"lane", argument} or body["lane"] not in LANES or not re.fullmatch(pattern, body[argument]):
                    raise ValueError
            except (ValueError, TypeError, OSError):
                audit(actor, action, None, service, 400)
                self.reply(400, {"error": "演練操作參數錯誤"})
                return
            lane = body.pop("lane")
            status, response = self.worker_request(action, actor, lane, **body)
            audit(actor, action, lane, service, status, case_id=body.get("case_id"),
                  run_id=body.get("run_id", response.get("run_id")))
            self.reply(status, response)
            return
        if action != "operate" or service not in SERVICES:
            if action:
                audit(actor, action, None, service, 404)
            self.reply(404, {"error": "找不到此操作"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict) or set(body) != {"lane", "input"} or body["lane"] not in LANES:
                raise ValueError
        except (ValueError, TypeError, OSError):
            audit(actor, action, None, service, 400)
            self.reply(400, {"error": "請提供指定 lane 與 JSON 參數"})
            return
        lane = body["lane"]
        operation = SERVICES[service].get("method", SERVICES[service].get("path"))
        if not CALLS.acquire(blocking=False):
            audit(actor, operation, lane, service, 429)
            self.reply(429, {"error": "操作頁忙碌，請稍後重試"})
            return
        try:
            status, state = self.worker_request("state", actor, lane)
            if status != 200:
                audit(actor, operation, lane, service, status)
                self.reply(status, state)
                return
            if not state.get("supported"):
                audit(actor, operation, lane, service, 409)
                self.reply(409, {"error": "benchmark 使用中"})
                return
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


def stop_server(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_server)
    if not CATALOGUE_ONLY:
        Thread(target=worker_listener, args=(BRIDGE,), daemon=True).start()
    with ThreadingHTTPServer(("0.0.0.0", 8090), Handler) as server:
        server.serve_forever()
