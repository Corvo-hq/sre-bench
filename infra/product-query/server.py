"""Serve bounded queries over K656's SigNoz telemetry tables."""

import hmac
import json
import os
import re
import ssl
import threading
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

LOGS = "signoz_logs.logs_v2"
TRACES = "signoz_traces.signoz_index_v3"
SAMPLES = "signoz_metrics.samples_v4"
SERIES = "signoz_metrics.time_series_v4"
TABLES = (LOGS, TRACES, SAMPLES, SERIES)
READER = "sre_bench_k656_product_reader"
SETTINGS = {
    "readonly": 1, "allow_ddl": 0, "max_threads": 1, "max_execution_time": 6,
    "max_memory_usage": 268435456, "max_rows_to_read": 10000000, "max_result_rows": 250,
    "max_result_bytes": 2097152, "max_concurrent_queries_for_user": 2,
}
DB_PASSWORD = Path("/run/db/password")
API_KEY = Path("/run/api/api-key")
MAX_RESPONSE = 2 * 1024 * 1024
QUERIES = threading.BoundedSemaphore(2)

PRIVATE_LOG_EVENTS = (
    r"(^|[^A-Za-z0-9_])("
    "PAYMENT_DEADLINE|CHECKOUT_SHIPPING_POOL_WAIT|CHECKOUT_KAFKA_QUEUE|KAFKA_PRODUCER_THROTTLE|"
    "SHIPPING_QUOTE_RETRY|CATALOG_COMPRESSION_WAIT|ACCOUNTING_POOL_WAIT|CART_VERSION_MISSING|"
    "CART_VERSION_EVICTIONS|PAYMENT_HOP_DELAY|CATALOG_CGROUP_CPU|PAYMENT_LIMIT|"
    "TRANSPORT|SHIPPING_VERSION|CARRIER_LATENCY|QUOTE_RESET|"
    "QUOTE_RETRY_ERROR|QUOTE_ORIGIN_PRESSURE|K656_OBS_[0-9]+"
    ")([^A-Za-z0-9_]|$)"
)


class ClickHouseError(RuntimeError):
    def __init__(self, status, code):
        super().__init__(f"ClickHouse HTTP {status}")
        self.code = code


def telemetry_query(signal, fields):
    common = {"lane", "start_ms", "end_ms", "limit"}
    filters = {
        "logs": {"service", "trace_id", "contains"},
        "traces": {"service", "trace_id", "contains"},
        "metrics": {"metric", "service"},
        "metric-names": {"service", "contains"},
    }[signal]
    if not isinstance(fields, dict) or fields.keys() - common - filters:
        raise ValueError
    lane, start, end = (fields.get(name) for name in ("lane", "start_ms", "end_ms"))
    limit = fields.get("limit", 100)
    if lane not in ("lane-01", "lane-02"):
        raise ValueError
    if (type(start) is not int or type(end) is not int
            or not 0 < start < end < 4_102_444_800_000 or end - start > 3_600_000):
        raise ValueError
    if type(limit) is not int or not 1 <= limit <= 250:
        raise ValueError

    parameters = {"lane": lane, "start": start, "end": end, "limit": limit}
    for name in filters:
        value = fields.get(name, "")
        if not isinstance(value, str) or len(value) > 160 or (value and not value.isprintable()):
            raise ValueError
        parameters[name] = value
    if parameters.get("trace_id") and not re.fullmatch(r"[0-9a-f]{32}", parameters["trace_id"]):
        raise ValueError
    if signal == "metrics" and not parameters["metric"]:
        raise ValueError

    if signal == "logs":
        parameters["observer_events"] = PRIVATE_LOG_EVENTS
        sql = f"""
            SELECT intDiv(timestamp, 1000000) AS time_ms, resources_string['service.name'] AS service,
                trace_id, span_id, severity_text AS severity, substringUTF8(body, 1, 2048) AS message
            FROM {LOGS}
            WHERE timestamp >= {{start:UInt64}} * 1000000 AND timestamp < {{end:UInt64}} * 1000000
                AND resources_string['srebench.lane'] = {{lane:String}}
                AND ({{service:String}} = '' OR service = {{service:String}})
                AND ({{trace_id:String}} = '' OR trace_id = {{trace_id:String}})
                AND NOT startsWith(service, 'sre-bench-')
                AND NOT match(body, {{observer_events:String}})
                AND ({{contains:String}} = '' OR positionCaseInsensitiveUTF8(body, {{contains:String}}) > 0)
            ORDER BY timestamp DESC LIMIT {{limit:UInt16}}
        """
    elif signal == "traces":
        sql = f"""
            SELECT toUnixTimestamp64Milli(timestamp) AS time_ms, serviceName AS service,
                trace_id, span_id, substringUTF8(name, 1, 2048) AS operation, duration_nano, has_error
            FROM {TRACES}
            WHERE timestamp >= fromUnixTimestamp64Milli({{start:Int64}})
                AND timestamp < fromUnixTimestamp64Milli({{end:Int64}})
                AND resources_string['srebench.lane'] = {{lane:String}}
                AND ({{service:String}} = '' OR serviceName = {{service:String}})
                AND ({{trace_id:String}} = '' OR trace_id = {{trace_id:String}})
                AND NOT startsWith(serviceName, 'sre-bench-')
                AND ({{contains:String}} = '' OR positionCaseInsensitiveUTF8(name, {{contains:String}}) > 0)
            ORDER BY timestamp DESC LIMIT {{limit:UInt16}}
        """
    else:
        # These series tables can hold several records per fingerprint in a window.
        # Collapse duplicates before joining samples to their series.
        scope = """
            (resource_attrs['srebench.lane'] = {lane:String} OR JSONExtractString(labels, 'srebench.lane') = {lane:String})
            AND NOT startsWith(resource_attrs['service.name'], 'sre-bench-')
            AND NOT startsWith(JSONExtractString(labels, 'service.name'), 'sre-bench-')
            AND ({service:String} = '' OR resource_attrs['service.name'] = {service:String}
                OR JSONExtractString(labels, 'service.name') = {service:String})
        """
        if signal == "metrics":
            sql = f"""
                SELECT samples.unix_milli AS time_ms, samples.value AS value,
                    toString(samples.fingerprint) AS series
                FROM {SAMPLES} AS samples
                WHERE samples.metric_name = {{metric:String}}
                    AND samples.unix_milli >= {{start:Int64}} AND samples.unix_milli < {{end:Int64}}
                    AND samples.fingerprint IN (
                        SELECT fingerprint FROM {SERIES}
                        WHERE metric_name = {{metric:String}} AND {scope}
                            AND unix_milli >= {{start:Int64}} - 3600000 AND unix_milli < {{end:Int64}}
                    )
                ORDER BY samples.unix_milli DESC LIMIT {{limit:UInt16}}
            """
        else:
            sql = f"""
                SELECT DISTINCT metric_name AS metric FROM {SERIES}
                WHERE unix_milli >= {{start:Int64}} - 3600000 AND unix_milli < {{end:Int64}}
                    AND {scope}
                    AND ({{contains:String}} = '' OR positionCaseInsensitiveUTF8(metric_name, {{contains:String}}) > 0)
                ORDER BY metric LIMIT {{limit:UInt16}}
            """
    return sql, parameters


def clickhouse(sql, parameters=None, *, result_format=True):
    query = {"wait_end_of_query": "1"}
    query.update({f"param_{key}": value for key, value in (parameters or {}).items()})
    connection = HTTPConnection(os.environ["CLICKHOUSE_HOST"], 8123, timeout=9)
    try:
        if result_format:
            sql += " FORMAT JSONEachRow"
        connection.request("POST", "/?" + urlencode(query), sql.encode(), {
            "X-ClickHouse-User": READER, "X-ClickHouse-Key": DB_PASSWORD.read_text().strip(),
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ClickHouseError(response.status, response.getheader("X-ClickHouse-Exception-Code"))
        if not result_format:
            return
        result = response.read(MAX_RESPONSE + 1)
        if len(result) > MAX_RESPONSE:
            raise RuntimeError("ClickHouse result exceeds the response limit")
        # Parse the entire result before acknowledging success.
        return [json.loads(line) for line in result.splitlines()]
    finally:
        connection.close()


def verify_database():
    columns = ", ".join(f"getSetting('{name}') AS {name}" for name in SETTINGS)
    settings = clickhouse("SELECT currentUser() AS account, " + columns)[0]
    if settings["account"] != READER or any(float(settings[name]) != value for name, value in SETTINGS.items()):
        raise RuntimeError("ClickHouse read-only settings do not match")


def verify_denials():
    probes = {
        # No rows or schema changes even if the server permits either statement.
        "INSERT": f"INSERT INTO {LOGS} (timestamp) SELECT toUInt64(0) WHERE 0",
        "ALTER": f"ALTER TABLE {LOGS} ADD COLUMN IF NOT EXISTS timestamp UInt64",
        "SYSTEM": "SYSTEM FLUSH LOGS",
        "SET": "SET readonly=0",
        "SETTINGS": "SELECT 1 SETTINGS max_execution_time=600",
        "file()": "SELECT * FROM file('k656-denial-probe.csv', 'CSV', 'x UInt8') LIMIT 1",
        "url()": "SELECT * FROM url('http://127.0.0.1:1/k656-denial-probe', 'CSV', 'x UInt8') LIMIT 1",
        "system.query_log": "SELECT 1 FROM system.query_log WHERE 0",
        "system.users": "SELECT 1 FROM system.users WHERE 0",
    }
    for name, statement in probes.items():
        try:
            clickhouse(statement, result_format=False)
        except ClickHouseError as exc:
            if exc.code in {"164", "497"}:  # READONLY or ACCESS_DENIED
                continue
        raise RuntimeError(f"ClickHouse did not return a permission denial for {name}")
    print(f"ClickHouse denied all {len(probes)} forbidden operations")


class QueryHandler(BaseHTTPRequestHandler):
    timeout = 12
    routes = {f"/v1/{signal}": signal for signal in ("logs", "traces", "metrics", "metric-names")}

    def log_message(self, _format, *_args):
        # Paths, headers, and telemetry payloads are not included in logs.
        pass

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=True, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        if self.path == "/healthz":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": "unknown route"})

    def do_POST(self):
        if self.path not in self.routes:
            self.send_json(404, {"error": "unknown route"})
            return
        try:
            key = API_KEY.read_bytes().strip()
        except OSError:
            self.send_json(503, {"error": "query credential unavailable"})
            return
        authorization = self.headers.get_all("Authorization", [])
        if (len(key) != 64 or len(authorization) != 1
                or not hmac.compare_digest(authorization[0].encode("latin-1"), b"Bearer " + key)):
            self.send_json(401, {"error": "invalid query credential"})
            return
        try:
            size, = self.headers.get_all("Content-Length", [])
            if (not size.isascii() or not size.isdecimal() or not 0 < int(size) <= 4096
                    or self.headers.get("Transfer-Encoding") is not None
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError
            sql, parameters = telemetry_query(self.routes[self.path], json.loads(self.rfile.read(int(size))))
        except (ValueError, OSError):
            self.send_json(400, {"error": "invalid query parameters"})
            return
        if not QUERIES.acquire(blocking=False):
            self.send_json(429, {"error": "query capacity reached"})
            return
        try:
            self.send_json(200, {"rows": clickhouse(sql, parameters)})
        except (RuntimeError, ValueError, OSError, HTTPException) as exc:
            # Only a safe classification is logged. Queries and upstream error bodies may contain data.
            print(f"Telemetry query failed ({type(exc).__name__})", flush=True)
            self.send_json(503, {"error": "telemetry unavailable"})
        finally:
            QUERIES.release()


class TLSQueryServer(ThreadingHTTPServer):
    handshake_timeout = 3

    def __init__(self, address, tls_dir):
        self.tls_dir = tls_dir
        self.tls_version = None
        self.tls_lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(32)
        self.tls_context()
        super().__init__(address, QueryHandler)

    def tls_context(self):
        with self.tls_lock:
            # A Secret volume changes both files by swapping the same ..data symlink.
            version = (self.tls_dir / "..data").resolve(strict=True)
            if version != self.tls_version:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.load_cert_chain(version / "tls.crt", version / "tls.key")
                self.context = context
                self.tls_version = version
            return self.context

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(self.handshake_timeout)
            with self.tls_context().wrap_socket(request, server_side=True) as secured:
                super().process_request_thread(secured, client_address)
        except OSError:
            self.close_request(request)
        finally:
            self.connections.release()


def serve():
    with TLSQueryServer(("0.0.0.0", 8443), Path("/run/tls")) as server:
        server.serve_forever()


if __name__ == "__main__":
    serve()
