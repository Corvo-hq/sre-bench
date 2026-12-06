"""Private ticket-scoped read path for SigNoz MCP trace details."""
from contextlib import contextmanager
from hmac import compare_digest, digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from secrets import token_bytes, token_urlsafe
import re
import ssl
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .process import RPC

TRACE_ID = re.compile(r"[0-9a-f]{32}")
TOOL = "signoz_get_trace_details"
TRACE_FIELDS = ("trace_id", "span_id", "service", "operation", "duration_nano", "has_error", "time_ms")


class SpanAliases:
    def __init__(self):
        self.key = token_bytes(32)

    def trace(self, value):
        return digest(self.key, ("trace:" + value).encode(), "sha256").hex()[:32]

    def rows(self, rows):
        return [dict(row, trace_id=self.trace(row["trace_id"]),
                     span_id=digest(self.key, ("span:" + row["trace_id"] + ":" + row["span_id"]).encode(),
                                    "sha256").hex()[:16])
                for row in rows]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Reader:
    def __init__(self, url, ca, key):
        address = urlsplit(url)
        if (not key or address.scheme != "https" or address.hostname not in {
            "localhost", "telemetry-reader.sre-bench-product-query.svc.cluster.local",
        } or address.username or address.password or address.path not in {"", "/"} or address.query or address.fragment):
            raise ValueError("Expected the private telemetry reader endpoint")
        self.url = url.rstrip("/")
        self.key = key
        self.client = build_opener(ProxyHandler({}), NoRedirect(),
                                   HTTPSHandler(context=ssl.create_default_context(cafile=ca)))

    def traces(self, snapshot, *, trace_id=None, limit=40):
        query = {
            "lane": snapshot["lane"], "start_ms": int(snapshot["start"] * 1000),
            "end_ms": int(snapshot["end"] * 1000), "limit": limit,
        }
        if trace_id is not None:
            query["trace_id"] = trace_id
        request = Request(self.url + "/v1/traces", json.dumps(query).encode(), {
            "authorization": "Bearer " + self.key, "content-type": "application/json",
        })
        with self.client.open(request, timeout=10) as response:
            rows = json.loads(response.read(256_001))["rows"]
        return [{key: row[key] for key in TRACE_FIELDS} for row in rows]


@contextmanager
def signoz_compat(reader, snapshot, trace_id, aliases):
    ticket = aliases.trace(trace_id)
    capability = token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.connection.settimeout(12)
            if (self.path != "/api/v5/query_range"
                    or not compare_digest(self.headers.get("Signoz-Api-Key", ""), capability)):
                self.send_error(403)
                return
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 12_000:
                    raise ValueError("Invalid request size")
                queries = json.loads(self.rfile.read(length))["compositeQuery"]["queries"]
                if len(queries) != 1 or queries[0]["spec"]["filter"]["expression"] != f"trace_id = '{ticket}'":
                    raise ValueError("Query is outside the trace ticket")
            except (KeyError, ValueError, TypeError, OSError):
                self.send_error(400)
                return
            try:
                rows = aliases.rows(reader.traces(snapshot, trace_id=trace_id))
            except (OSError, ValueError, KeyError, TypeError):
                self.send_error(503)
                return
            result = {"status": "success", "data": {"results": [{"rows": rows}]}}
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", capability
        finally:
            server.shutdown()
            worker.join()


def one_trace(runtime, env, deadline, snapshot, reader, aliases):
    candidates = [row for row in reader.traces(snapshot) if TRACE_ID.fullmatch(row["trace_id"])]
    if not candidates:
        raise ValueError("No trace is available in the incident window")
    chosen = max(candidates, key=lambda row: (row["has_error"], row["duration_nano"]))["trace_id"]
    ticket = aliases.trace(chosen)
    with signoz_compat(reader, snapshot, chosen, aliases) as (url, key), runtime.child(
            [], env | {"SIGNOZ_URL": url, "SIGNOZ_API_KEY": key}, deadline, {"trace": url}) as process:
        mcp = RPC(process, deadline, max_output=2_000_000)
        mcp.call("initialize", protocolVersion="2025-03-26", capabilities={},
                 clientInfo={"name": "sre-bench", "version": "1"})
        mcp.send(method="notifications/initialized")
        tools = mcp.call("tools/list")["tools"]
        if not any(tool["name"] == TOOL and tool.get("annotations", {}).get("readOnlyHint") is True for tool in tools):
            raise ValueError("SigNoz MCP read-only trace tool is unavailable")
        result = mcp.call("tools/call", name=TOOL, arguments={"traceId": ticket, "includeSpans": True})
        if result.get("isError"):
            raise ValueError("SigNoz MCP trace query failed")
        payload = result.get("structuredContent")
        if payload is None:
            payload = json.loads(result["content"][0]["text"])
        rows = payload["data"]["results"][0]["rows"]
        if not rows or any(row["trace_id"] != ticket for row in rows):
            raise ValueError("SigNoz MCP returned no matching trace")
        return rows
