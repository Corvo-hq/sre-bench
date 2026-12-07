"""Private read-only native telemetry routes for one product run."""

import http.client
import json
import math
import os
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from scope import (LABEL_VALUES, LANE, LANE_LABEL, METRICS, SERVICES, NS, LOOKBACK,
                   Rejected, Window, limit, log_result, log_selector, log_time,
                   metric_result, permitted, prom_expression, success, timestamp,
                   trace_result, unsigned)

BACKENDS = {"prometheus": 9090, "loki": 3100, "tempo": 3200}
MAX_RESPONSE = 1024 * 1024
DATASOURCES = [{"id": index, "uid": name, "name": name, "type": name, "isDefault": index == 1}
               for index, name in enumerate(BACKENDS, 1)]
NATIVE_PREFIX = {"prometheus": "/api/v1/", "loki": "/loki/api/v1/", "tempo": "/api/"}
PROM_VALUES = {**LABEL_VALUES, "__name__": METRICS}
LOKI_VALUES = {LANE_LABEL: {LANE}, "service_name": SERVICES}
TRACE_TAGS = {"resource": ["service.name", "srebench.lane"]}


def backend_get(name, path, params, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Rejected(504)
    connection = http.client.HTTPConnection(f"{name}.sre-bench-observability.svc", BACKENDS[name],
                                            timeout=min(remaining, 3))
    try:
        connection.request("GET", f"{path}?{urlencode(params)}", headers={"Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status == 404 and name == "tempo":
                raise Rejected(404)
            if response.status != 200:
                raise Rejected(502)
            payload = response.read(MAX_RESPONSE + 1)
        if len(payload) > MAX_RESPONSE:
            raise Rejected(502)
        return json.loads(payload)
    finally:
        connection.close()


class Observer:
    def __init__(self, window, fetch=backend_get, clock=time.time):
        self.window = window
        self.fetch = fetch
        self.clock = clock
        self.alias_key = secrets.token_bytes(32)
        self.trace_cache = OrderedDict()
        self.trace_lock = threading.Lock()

    def query(self, path, params, deadline):
        window = self.window.current(self.clock())
        # Grafana connector only receives local datasource metadata and fixed proxy routes.
        if path == "/api/datasources":
            permitted(params)
            return DATASOURCES
        match = re.fullmatch(r"/api/datasources/(?:uid/)?(prometheus|loki|tempo)", path)
        if match:
            permitted(params)
            return next(item for item in DATASOURCES if item["uid"] == match[1])
        match = re.fullmatch(r"/api/datasources/proxy/(?:uid/)?(prometheus|loki|tempo|[123])(/.+)", path)
        datasource = None
        if match:
            datasource = {"1": "prometheus", "2": "loki", "3": "tempo"}.get(match[1], match[1])
            path = match[2]
            if not path.startswith(NATIVE_PREFIX[datasource]):
                raise Rejected(404)
        if path.startswith(NATIVE_PREFIX["prometheus"]) and datasource in (None, "prometheus"):
            return self.prometheus(path, params, deadline, window)
        if path.startswith(NATIVE_PREFIX["loki"]) and datasource in (None, "loki"):
            return self.loki(path, params, deadline, window)
        if datasource in (None, "tempo"):
            return self.tempo(path, params, deadline, window)
        raise Rejected(404)

    def prometheus(self, path, params, deadline, window):
        if path == "/api/v1/query":
            permitted(params, "query", "time")
            if params == {"query": "up"}:
                # Holmes checks HTTP status with this expression. Do not expose target metadata.
                return success([], "vector")
            scope, history = prom_expression(params.get("query", ""))
            when = timestamp(params["time"]) if params.get("time") else window.end
            if not window.start + max(history, LOOKBACK) <= when <= window.end:
                raise Rejected(400)
            raw = self.fetch("prometheus", path, {"query": scope, "time": str(when),
                                                   "lookback_delta": f"{LOOKBACK}s"}, deadline)
            return metric_result(raw, "vector", when, when)
        if path == "/api/v1/query_range":
            permitted(params, "query", "start", "end", "step")
            scope, history = prom_expression(params.get("query", ""))
            first, last = window.intersect(params, timestamp, history=max(history, LOOKBACK))
            step = re.fullmatch(r"([0-9]{1,4}(?:\.[0-9]{1,6})?)([smh])?", params.get("step", "15"))
            if not step:
                raise Rejected()
            seconds = max(15, math.ceil(float(step[1]) * {None: 1, "s": 1, "m": 60, "h": 3600}[step[2]]))
            raw = self.fetch("prometheus", path, {"query": scope, "start": str(first), "end": str(last),
                                                   "step": str(seconds), "lookback_delta": f"{LOOKBACK}s"}, deadline)
            return metric_result(raw, "matrix", first, last)
        return vocabulary(path, params, "/api/v1", PROM_VALUES, window, timestamp)

    def loki(self, path, params, deadline, window):
        if path in {"/loki/api/v1/query", "/loki/api/v1/query_range"}:
            permitted(params, "query", "start", "end", "limit", "direction")
            selected, operator, search = log_selector(params.get("query", ""))
            first, last = window.intersect(params, log_time, NS)
            direction = params.get("direction", "backward").lower()
            if direction not in ("forward", "backward"):
                raise Rejected()
            raw = self.fetch("loki", "/loki/api/v1/query_range", {"query": selected,
                "start": str(first), "end": str(last), "limit": str(limit(params.get("limit"), 50, 200)),
                "direction": direction}, deadline)
            return log_result(raw, first, last, operator, search)
        return vocabulary(path, params, "/loki/api/v1", LOKI_VALUES, window, log_time, NS)

    def tempo(self, path, params, deadline, window):
        if path == "/api/echo":
            permitted(params)
            return "echo"
        match = re.fullmatch(r"/api/(v2/)?traces/([0-9A-Fa-f]{32})", path)
        if match:
            permitted(params, "start", "end")
            first, last = window.intersect(params, unsigned)
            with self.trace_lock:
                trace = self.trace_cache.get(match[2].lower())
            if trace is None:
                raise Rejected(404)
            for batch in trace["batches"]:
                for scope in batch["scopeSpans"]:
                    for span in scope["spans"]:
                        if not first * NS <= int(span["startTimeUnixNano"]) <= int(span["endTimeUnixNano"]) <= last * NS:
                            raise Rejected(404)
            return {"trace": trace} if match[1] else trace
        if path == "/api/search":
            permitted(params, "q", "start", "end", "limit")
            first, last = window.intersect(params, unsigned)
            if first == last:
                return {"traces": []}
            trace_window = Window(first, last)
            terms = [f'resource.srebench.lane = "{LANE}"']
            query = params.get("q", "{}").strip()
            if query not in ("{}", "{ true }", "{true}"):
                match = re.fullmatch(r'\{\s*resource\.service\.name\s*=\s*"([a-z-]+)"\s*\}', query)
                if not match or match[1] not in SERVICES:
                    raise Rejected()
                terms.append(f'resource.service.name = "{match[1]}"')
            query_params = {"q": "{ " + " && ".join(terms) + " }", "start": str(first), "end": str(last),
                            "limit": str(limit(params.get("limit"), 5, 5))}
            raw = self.fetch("tempo", path, query_params, deadline)
            traces = []
            for item in raw.get("traces", [])[:5]:
                trace_id = item.get("traceID", "")
                # Tempo's search formats the integer as hex without its leading zeroes.
                if not re.fullmatch(r"[0-9A-Fa-f]{1,32}", trace_id):
                    continue
                trace_id = trace_id.lower().zfill(32)
                try:
                    detail = self.fetch("tempo", f"/api/v2/traces/{trace_id}", {}, deadline)
                    if detail.get("status", "COMPLETE") not in (0, "COMPLETE"):
                        continue
                    projected, summary = trace_result(detail["trace"], trace_id, trace_window, self.alias_key)
                except Rejected as error:
                    if error.status != 404:
                        raise
                    continue
                with self.trace_lock:
                    public_id = summary["traceID"]
                    self.trace_cache[public_id] = projected
                    self.trace_cache.move_to_end(public_id)
                    if len(self.trace_cache) > 40:
                        self.trace_cache.popitem(last=False)
                traces.append(summary)
            return {"traces": traces}
        if path in {"/api/search/tags", "/api/v2/search/tags"}:
            permitted(params, "scope", "start", "end")
            window.intersect(params, unsigned)
            scope = params.get("scope", "resource")
            tags = TRACE_TAGS.get(scope, [])
            if path.startswith("/api/v2"):
                return {"scopes": [{"name": scope, "tags": tags}] if tags else []}
            return {"tagNames": tags}
        match = re.fullmatch(r"/api/(v2/)?search/tag/(service\.name|resource\.service\.name|srebench\.lane|resource\.srebench\.lane)/values", path)
        if match:
            permitted(params, "start", "end")
            window.intersect(params, unsigned)
            values = sorted(SERVICES) if match[2].endswith("service.name") else [LANE]
            if match[1]:
                return {"tagValues": [{"type": "string", "value": value} for value in values]}
            return {"tagValues": values}
        raise Rejected(404)


def vocabulary(path, params, prefix, fields, window, parse, scale=1):
    """Static projected schema, independent of upstream series discovery."""
    values_match = re.fullmatch(re.escape(prefix) + r"/label/([a-zA-Z_][a-zA-Z_0-9]*)/values", path)
    if path != prefix + "/labels" and not values_match:
        raise Rejected(404)
    permitted(params, "start", "end", "limit")
    window.intersect(params, parse, scale)
    values = fields.get(values_match[1], ()) if values_match else fields
    return success(sorted(values)[:limit(params.get("limit"), 100, 100)])


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, address, observer):
        super().__init__(address, Handler)
        self.observer = observer
        self.slots = threading.BoundedSemaphore(4)
        self.rate_lock = threading.Lock()
        self.requests = deque(maxlen=6)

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

    def check_rate(self):
        with self.rate_lock:
            now = time.monotonic()
            if len(self.requests) == self.requests.maxlen and now - self.requests[0] < 1:
                raise Rejected(429)
            self.requests.append(now)


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *_args):
        # Query text, upstream errors and trace identifiers stay out of Pod logs.
        pass

    def respond(self, status, result):
        body = json.dumps(result, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > MAX_RESPONSE:
            status, body = 502, b'{"error":"query unavailable"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_query(self):
        self.server.check_rate()
        if len(self.path) > 4096 or self.headers.get("Transfer-Encoding"):
            raise Rejected()
        if len(self.headers.get_all("Content-Length", [])) > 1:
            raise Rejected()
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.fragment or not self.path.startswith("/"):
            raise Rejected()
        query = parse_qs(target.query, keep_blank_values=True, max_num_fields=12, errors="strict")
        if self.command == "POST":
            if target.path not in {"/api/v1/query", "/api/v1/query_range"} or query:
                raise Rejected(405)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise Rejected(415)
            length = unsigned(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise Rejected(413)
            query = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True,
                             max_num_fields=12, errors="strict")
        elif self.headers.get("Content-Length", "0") != "0":
            raise Rejected()
        if any(len(values) != 1 for values in query.values()):
            raise Rejected()
        params = {name: values[0] for name, values in query.items()}
        observer = self.server.observer
        result = observer.query(target.path, params, time.monotonic() + 8)
        observer.window.current(observer.clock())
        return result

    def do_GET(self):
        try:
            result = self.handle_query()
        except Rejected as error:
            message = ("multiple series share the visible labels; aggregate with sum by (container) "
                       "or sum by (service_name)" if error.status == 422
                       else "query rejected by observation boundary")
            self.respond(error.status, {"error": message})
        except (UnicodeError, ValueError):
            self.respond(400, {"error": "invalid query"})
        except (OSError, TypeError, AttributeError, KeyError, OverflowError, http.client.HTTPException):
            self.respond(502, {"error": "query unavailable"})
        else:
            self.respond(200, result)

    do_POST = do_GET

    def reject_method(self):
        self.respond(405, {"error": "read-only observation API"})

    do_HEAD = do_PUT = do_PATCH = do_DELETE = do_CONNECT = do_OPTIONS = do_TRACE = reject_method


if __name__ == "__main__":
    scope = Window(int(os.environ["RUN_START"]), int(os.environ["RUN_END"]))
    Server(("127.0.0.1", 8080), Observer(scope)).serve_forever()
