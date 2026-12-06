from contextlib import closing
import http.client
from http.server import ThreadingHTTPServer
import json
import re
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

import server
from resources import HOST
from tls import create_ca, issue


class QueryTests(unittest.TestCase):
    scope = {"lane": "lane-01", "start_ms": 1760000000000, "end_ms": 1760000300000}

    def test_filters_are_bound_parameters(self):
        marker = "coffee & tea ' ☕"
        sql, params = server.telemetry_query("logs", {**self.scope, "contains": marker})
        self.assertIn("{contains:String}", sql)
        self.assertNotIn(marker, sql)
        self.assertEqual(params["contains"], marker)
        self.assertEqual(params["lane"], "lane-01")

    def test_product_logs_exclude_observer_markers_before_user_filters(self):
        sql, params = server.telemetry_query("logs", {**self.scope, "contains": "PAYMENT_DEADLINE"})
        self.assertIn("NOT match(body, {observer_events:String})", sql)
        self.assertIn("NOT startsWith(service, 'sre-bench-')", sql)
        for body in ("PAYMENT_DEADLINE 123", "stderr: K656_OBS_01 123", "prefix QUOTE_RESET {}"):
            self.assertRegex(body, params["observer_events"])
        self.assertIsNone(re.search(params["observer_events"], "application deadline exceeded"))

    def test_product_traces_exclude_control_services_even_when_requested(self):
        service = "sre-bench-publisher"
        sql, params = server.telemetry_query("traces", {**self.scope, "service": service})
        self.assertIn("AND NOT startsWith(serviceName, 'sre-bench-')", sql)
        self.assertEqual(params["service"], service)

    def test_metric_samples_and_names_exclude_both_service_name_sources(self):
        for signal, filters in (("metrics", {"metric": "http.duration"}), ("metric-names", {})):
            with self.subTest(signal=signal):
                sql, _ = server.telemetry_query(signal, {**self.scope, **filters})
                self.assertIn("AND NOT startsWith(resource_attrs['service.name'], 'sre-bench-')", sql)
                self.assertIn("AND NOT startsWith(JSONExtractString(labels, 'service.name'), 'sre-bench-')", sql)

    def test_scope_limits(self):
        for override in (
            {"lane": "all"},
            {"start_ms": 1},
            {"limit": True},
            {"limit": 251},
            {"sql": "SELECT 1"},
            {"trace_id": "not-a-trace-id"},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                server.telemetry_query("traces", {**self.scope, **override})

    def test_denial_verification_rejects_unrelated_errors_and_success(self):
        with patch.object(server, "clickhouse", side_effect=server.ClickHouseError(500, "497")) as query:
            server.verify_denials()
            self.assertEqual(query.call_count, 9)
        for outcome in (None, server.ClickHouseError(500, "60")):
            with (patch.object(server, "clickhouse", side_effect=outcome),
                  self.assertRaisesRegex(RuntimeError, "permission denial for INSERT")):
                server.verify_denials()


class TLSTests(unittest.TestCase):
    def test_idle_connection_and_certificate_reload(self):
        ca, key = create_ca()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("initial", "renewed"):
                version = root / name
                version.mkdir()
                for file, content in issue(ca, key, HOST).items():
                    (version / file).write_bytes(content)
            (root / "..data").symlink_to("initial")
            client_tls = ssl.create_default_context(cadata=ca.decode())
            with server.TLSQueryServer(("127.0.0.1", 0), root) as service:
                service.handshake_timeout = 1
                accepted = threading.Event()
                handle_connection = service.process_request_thread

                def notify_then_handle(*args):
                    accepted.set()
                    handle_connection(*args)

                service.process_request_thread = notify_then_handle
                thread = threading.Thread(target=service.serve_forever)
                thread.start()
                try:
                    def certificate():
                        port = service.server_address[1]
                        with closing(http.client.HTTPSConnection("localhost", port, timeout=2, context=client_tls)) as conn:
                            conn.connect()
                            peer = conn.sock.getpeercert(binary_form=True)
                            conn.request("GET", "/healthz")
                            self.assertEqual(conn.getresponse().status, 200)
                            return peer

                    with socket.create_connection(service.server_address, timeout=2) as idle:
                        self.assertTrue(accepted.wait(timeout=2))
                        first = certificate()
                        self.assertEqual(idle.recv(1), b"")
                    (root / "..next").symlink_to("renewed")
                    (root / "..next").replace(root / "..data")
                    self.assertNotEqual(certificate(), first)
                finally:
                    service.shutdown()
                    thread.join(timeout=3)


class HTTPTests(unittest.TestCase):
    def test_only_authenticated_structured_queries_reach_database(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "api-key"
            key.write_text("a" * 64)
            with (patch.object(server, "API_KEY", key),
                  patch.object(server, "clickhouse", return_value=[]) as database,
                  ThreadingHTTPServer(("127.0.0.1", 0), server.QueryHandler) as service):
                thread = threading.Thread(target=service.serve_forever)
                thread.start()
                try:
                    def status(method, path, token=None, fields=None):
                        conn = http.client.HTTPConnection(*service.server_address, timeout=3)
                        headers = {"Content-Type": "application/json"}
                        if token is not None:
                            headers["Authorization"] = f"Bearer {token}"
                        try:
                            conn.request(method, path, json.dumps(fields), headers)
                            response = conn.getresponse()
                            response.read()
                            return response.status
                        finally:
                            conn.close()

                    scope = QueryTests.scope
                    self.assertEqual(status("POST", "/v1/logs", fields=scope), 401)
                    self.assertEqual(status("POST", "/v1/logs", "invalid-key", scope), 401)
                    self.assertEqual(status("POST", "/v1/logs", "a" * 64, {**scope, "query": "SELECT 1"}), 400)
                    self.assertEqual(status("POST", "/api/v2/dashboards", "a" * 64, {}), 404)
                    self.assertEqual(status("PUT", "/v1/logs", "a" * 64, scope), 501)
                    database.assert_not_called()
                    self.assertEqual(status("POST", "/v1/logs", "a" * 64, scope), 200)
                    database.assert_called_once()
                finally:
                    service.shutdown()
                    thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
