import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import server


class QueryTests(unittest.TestCase):
    scope = {"lane": "lane-01", "start_ms": 1760000000000, "end_ms": 1760000300000}

    def test_filters_are_bound_parameters(self):
        marker = "coffee & tea ' ☕"
        sql, params = server.telemetry_query("logs", {**self.scope, "contains": marker})
        self.assertIn("{contains:String}", sql)
        self.assertNotIn(marker, sql)
        self.assertEqual(params["contains"], marker)
        self.assertEqual(params["lane"], "lane-01")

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
