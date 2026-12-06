import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from demo_products.coordinator import records
from demo_products.results import PRODUCTS, Results, budget_run, project_observations
from demo_products.telemetry import SpanAliases, signoz_compat

RUN = "a" * 32


class DemoProductTests(unittest.TestCase):
    def test_projection_excludes_other_runs_and_fault_labels(self):
        def window(start, **changes):
            return {
                "lane": "lane-02", "generation": RUN, "start": start, "end": start + 15,
                "breached": ["checkout", "private-slo"], "measured": ["checkout"],
                "signals": ["private-fault"], "counts": {"checkout": 10, "private-count": 1},
            } | changes

        rows = [window(90), window(105), window(120, lane="lane-01"), window(120, generation="b" * 32),
                window(120), window(135)]
        result = project_observations(RUN, "lane-02", 100, 105, 142, rows)
        self.assertEqual((result["start"], result["end"]), (105, 135))
        self.assertEqual([row["breached"] for row in result["windows"]], [["checkout"], ["checkout"]])
        self.assertNotIn("private", json.dumps(result))
        with self.assertRaises(ValueError):
            project_observations(RUN, "lane-02", 100, 106, 142, rows)

    def test_reads_are_scoped_and_results_claim_once(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "results"
            self.assertFalse(path.exists())
            self.assertTrue(all(row["status"] == "pending" for row in records(path, RUN)))
            self.assertFalse(path.exists())
            clock = [1000]
            results = Results(path, clock=lambda: clock[0])
            first, second, *_ = PRODUCTS
            self.assertTrue(results.claim(RUN, first))
            self.assertFalse(results.claim(RUN, first))
            self.assertTrue(results.claim(RUN, second))
            results.finish(RUN, first, "Checkout\x00 p95   breached.")
            clock[0] += 180
            results.finish(RUN, second, "Late reply")
            rows = results.list(RUN)
            self.assertEqual([row["status"] for row in rows], ["completed", "failed", "pending", "pending"])
            self.assertEqual(rows[0]["summary"], "Checkout p95 breached.")
            self.assertFalse(results.claim(RUN, second))
            self.assertTrue(all(row["status"] == "pending" for row in records(path, "b" * 32)))
            self.assertEqual(len({budget_run(RUN, product) for product in PRODUCTS}), 4)
            with self.assertRaises(sqlite3.OperationalError):
                Results(path, readonly=True).claim(RUN, first)

    def test_mcp_trace_ticket_uses_only_the_preapproved_scope(self):
        trace_id = "b" * 32
        captured = []
        aliases = SpanAliases()
        span = {"trace_id": trace_id, "span_id": "c" * 16}
        snapshot = {"lane": "lane-02", "start": 105, "end": 135}

        class Reader:
            def traces(self, scope, **query):
                captured.append((scope, query))
                return [span]

        with signoz_compat(Reader(), snapshot, trace_id, aliases) as (base, key):
            path = "/api/v5/query_range"

            def query(expression, route=path, capability=key):
                data = {"start": 0, "end": 9_999_999, "compositeQuery": {"queries": [
                    {"spec": {"filter": {"expression": expression}, "limit": 10000}},
                ]}}
                return urlopen(Request(base + route, json.dumps(data).encode(), {"Signoz-Api-Key": capability}))

            expression = f"trace_id = '{aliases.trace(trace_id)}'"
            for arguments, expected in [((expression, "/api/v2/dashboards"), 403),
                                        ((expression, path, "wrong"), 403),
                                        ((f"trace_id = '{trace_id}'",), 400)]:
                with self.assertRaises(HTTPError) as rejected:
                    query(*arguments)
                self.assertEqual(rejected.exception.code, expected)
                rejected.exception.close()
            with query(expression) as response:
                self.assertEqual(json.load(response)["data"]["results"][0]["rows"], aliases.rows([span]))
        self.assertEqual(captured, [(snapshot, {"trace_id": trace_id})])


if __name__ == "__main__":
    unittest.main()
