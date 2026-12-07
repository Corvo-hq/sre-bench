"""Loopback HTTP endpoints with independent, short-lived run capabilities."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from secrets import token_urlsafe
from socketserver import ThreadingUnixStreamServer
from threading import Event, Lock, Thread

from . import webhook
from .adapters import AgentRequest
from .evidence import KINDS, encode
from .gateway import BudgetLimit, ProductBudgetLimit, ProductBudgetUnavailable, SONNET, UpstreamFailure
from .product_model_policy import ProductModelPolicy, ProviderToolDisallowed
from .runner import Stopped

BODY_LIMIT = 1_000_000


@dataclass(frozen=True)
class Grant:
    run_id: str
    purpose: str
    check: object
    target: object
    revoked: Event
    writes: object
    model_policy: ProductModelPolicy | None = None


class RunService:
    def __init__(self, gateway, journal, kill, lanes, webhook_token: str,
                 broker_factory=None, model=SONNET, *, product_alerts=None, product_alert_tokens=None):
        if len(webhook_token) < 32:
            raise ValueError("A high-entropy webhook token is required")
        self.gateway = gateway
        self.journal = journal
        self.kill = kill
        self.lanes = lanes
        self.broker_factory = broker_factory
        self.model = model
        self.webhook_digest = self._digest(webhook_token)
        self.product_alerts = product_alerts
        tokens = product_alert_tokens or {}
        if product_alerts is not None and (
            set(tokens) != {"alertmanager", "signoz"}
            or any(len(token) < 32 for token in tokens.values())
            or len({webhook_token, *tokens.values()}) != 3
        ):
            raise ValueError("Separate high-entropy native alert capabilities are required")
        self.product_alert_digests = {source: self._digest(token) for source, token in tokens.items()}
        self.grants = {}
        self.lock = Lock()
        self.base_url = None

    @staticmethod
    def _digest(token):
        return sha256(token.encode()).digest()

    def _grant(self, run_id, purpose, check, target, revoked, writes, *, model_policy=None):
        token = token_urlsafe(32)
        self.grants[self._digest(token)] = Grant(run_id, purpose, check, target, revoked, writes, model_policy)
        return token

    def open(self, run, event, tools, deadline, check, *, model_policy: ProductModelPolicy | None = None):
        if not self.base_url:
            raise RuntimeError("Run service is not listening")
        self.gateway.budget.preflight()
        revoked = Event()
        writes = Lock()

        def active():
            if revoked.is_set():
                raise PermissionError("Run capability is revoked")
            check()

        broker = self.broker_factory(run, active) if run.track == "native" and self.broker_factory else None
        with self.lock:
            model_token = self._grant(run.id, "model", active, deadline, revoked, writes,
                                      model_policy=model_policy)
            evidence_token = self._grant(run.id, "evidence", active, tools, revoked, writes) if tools else None
            broker_token = self._grant(run.id, "broker", active, broker, revoked, writes) if broker else None
        return AgentRequest(
            run.id, run.case.id, run.track, event, deadline, self.base_url, model_token,
            self.base_url + "/mcp" if tools else None, evidence_token,
            self.base_url + "/actions" if broker else None, broker_token,
        )

    def open_product(self, run_id, deadline, check, *, sandbox, model_policy):
        """Grant a native product separate inference and checkout capabilities."""
        if not self.base_url or not isinstance(model_policy, ProductModelPolicy):
            raise RuntimeError("The product service and a fixed model policy are required")
        self.gateway.budget.preflight(run_id, product_id=model_policy.product_id, stage="product_preflight")
        revoked = Event()
        writes = Lock()

        def active():
            if revoked.is_set():
                raise PermissionError("Run capability is revoked")
            check()

        with self.lock:
            model = self._grant(run_id, "model", active, deadline, revoked, writes,
                                model_policy=model_policy)
            candidate = self._grant(run_id, "sandbox", active, sandbox, revoked, writes)
        return model, candidate

    def close(self, run_id):
        writers = set()
        with self.lock:
            for digest in [key for key, grant in self.grants.items() if grant.run_id == run_id]:
                grant = self.grants.pop(digest)
                grant.revoked.set()
                if grant.purpose in {"broker", "sandbox"}:
                    writers.add(grant.writes)
        for writer in writers:
            with writer:
                pass

    def dispatch(self, path, token, payload, *, headers=None, purpose=None):
        digest = self._digest(token)
        if path == "/webhooks/alertmanager":
            if digest != self.webhook_digest:
                raise PermissionError("Invalid webhook capability")
            return {"accepted": webhook.ingest(self.journal, payload, self.lanes)}
        if path.startswith("/webhooks/products/"):
            source = path.removeprefix("/webhooks/products/")
            expected = self.product_alert_digests.get(source)
            if self.product_alerts is None or expected is None or not compare_digest(digest, expected):
                raise PermissionError("Invalid native alert capability")
            return {"accepted": self.product_alerts.ingest(source, payload)}
        self.kill.check()
        with self.lock:
            grant = self.grants.get(digest)
        if grant is None or (purpose is not None and grant.purpose != purpose):
            raise PermissionError("Invalid run capability")
        grant.check()
        if grant.purpose == "model":
            return self._model(grant, path, payload, headers)
        if path == "/actions" and grant.purpose == "broker":
            with grant.writes:
                grant.check()
                return grant.target.execute(payload)
        if path == "/mcp" and grant.purpose == "sandbox":
            with grant.writes:
                grant.check()
                result = grant.target.dispatch(payload)
                grant.check()
                return result
        if path == "/mcp" and grant.purpose == "evidence":
            result = self._mcp(grant.target, payload)
            grant.check()
            return result
        raise PermissionError("Capability does not authorize this endpoint")

    def _model(self, grant, path, payload, headers):
        policy = grant.model_policy
        try:
            if policy is not None:
                path = policy.route(path, headers)
            elif path not in {"/v1/messages", "/v1/messages/count_tokens"}:
                raise PermissionError("Capability does not authorize this endpoint")
            count_only = path == "/v1/messages/count_tokens"
            result = self.gateway.request(grant.run_id, self.model, payload, grant.target, grant.check,
                                          count_only, model_policy=policy)
        except ProviderToolDisallowed as error:
            self.journal.append(grant.run_id, "model_policy_rejected", product_id=policy.product_id,
                                rule=error.rule)
            raise
        return {"input_tokens": result} if count_only else result

    @staticmethod
    def _mcp(tools, payload):
        ident = payload.get("id")
        if payload.get("jsonrpc") != "2.0":
            raise ValueError("Invalid MCP request")
        method = payload["method"]
        if method == "notifications/initialized":
            return None
        if method == "initialize":
            version = payload.get("params", {}).get("protocolVersion")
            result = {"protocolVersion": version if version in {"2024-11-05", "2025-03-26"} else "2025-03-26",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "sre-bench-evidence", "version": "0.1.0"}}
        elif method == "tools/list":
            schema = {"type": "object", "additionalProperties": False, "required": ["start", "end"],
                      "properties": {"start": {"type": "number"}, "end": {"type": "number"},
                                     "service": {"type": "string"}, "limit": {"type": "integer"}}}
            result = {"tools": [{"name": kind, "description": f"Read {kind} from the run snapshot.",
                                 "inputSchema": schema, "annotations": {"readOnlyHint": True}}
                                for kind in sorted(KINDS)]}
        elif method == "tools/call":
            params = payload["params"]
            data = tools.query(params["name"], **params["arguments"])
            result = {"content": [{"type": "text", "text": encode(data).decode()}]}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Unknown method"}}
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    @contextmanager
    def listen(self, port=0, *, model_socket=None, sandbox_socket=None):
        if self.base_url is not None:
            raise RuntimeError("Run service is already listening")
        service = self

        class Handler(BaseHTTPRequestHandler):
            routes = None
            purpose = None

            def setup(self):
                super().setup()
                self.connection.settimeout(20)

            def log_message(self, *_):
                return None

            def _write(self, status, content=b"", content_type="application/json", request_id=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                if request_id:
                    self.send_header("request-id", request_id)
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self):
                self._write(405)

            def do_DELETE(self):
                self._write(405)

            def do_POST(self):
                try:
                    if self.routes is not None and self.path not in self.routes:
                        raise PermissionError("Operation unavailable on this listener")
                    auth = self.headers.get("Authorization", "")
                    token = auth[7:] if auth.startswith("Bearer ") else self.headers.get("x-api-key", "")
                    if not token or len(token) > 256:
                        raise PermissionError("Missing run capability")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= BODY_LIMIT:
                        raise ValueError("Request body exceeds its limit")
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError("Expected a JSON object")
                    if self.purpose is None:
                        result = service.dispatch(self.path, token, payload, headers=self.headers)
                    else:
                        result = service.dispatch(self.path, token, payload, headers=self.headers, purpose=self.purpose)
                except ProviderToolDisallowed as error:
                    self._write(400, encode({"type": "error", "error": {
                        "type": "provider_tool_disallowed", "message": str(error),
                    }}))
                    return
                except PermissionError:
                    self._write(403, encode({"error": "Capability or operation rejected"}))
                    return
                except ProductBudgetLimit:
                    self._write(400, encode({"type": "error", "error": {
                        "type": "budget_exhausted", "message": "Benchmark model budget exhausted",
                    }}))
                    return
                except ProductBudgetUnavailable:
                    self._write(503, encode({"type": "error", "error": {
                        "type": "api_error", "message": "Benchmark budget guard unavailable",
                    }}))
                    return
                except (BudgetLimit, Stopped, TimeoutError):
                    self._write(429, encode({"error": "Budget, deadline, or kill switch reached"}))
                    return
                except (ValueError, KeyError, TypeError):
                    self._write(400, encode({"error": "Invalid request"}))
                    return
                except UpstreamFailure as error:
                    self._write(502, encode({"error": "Model upstream unavailable"}), request_id=error.request_id)
                    return
                except Exception:
                    self._write(503, encode({"error": "Benchmark service unavailable"}))
                    return
                if result is None:
                    self._write(202)
                elif isinstance(result, dict):
                    self._write(200, encode(result))
                else:
                    media = "text/event-stream" if result.streaming else "application/json"
                    self._write(200, result.content, media, result.request_id)

        @contextmanager
        def serve(server):
            with server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    yield server
                finally:
                    server.shutdown()
                    worker.join()

        with ExitStack() as listeners:
            server = listeners.enter_context(serve(ThreadingHTTPServer(("127.0.0.1", port), Handler)))
            for path, purpose, routes in (
                (model_socket, "model", {"/v1/messages", "/v1/messages?beta=true", "/v1/messages/count_tokens",
                                         "/v1/messages/count_tokens?beta=true"}),
                (sandbox_socket, "sandbox", {"/mcp"}),
            ):
                if path is not None:
                    class UnixHandler(Handler):
                        pass

                    UnixHandler.routes = routes
                    UnixHandler.purpose = purpose
                    listeners.enter_context(serve(ThreadingUnixStreamServer(str(path), UnixHandler)))
                    listeners.callback(path.unlink, missing_ok=True)
            self.base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                yield self.base_url
            finally:
                with self.lock:
                    for grant in self.grants.values():
                        grant.revoked.set()
                    self.grants.clear()
                self.base_url = None
