"""Offline contract tests with synthetic data for both lanes."""

import http.client
import json
import re
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

import yaml

from scope import METRICS, NS, Rejected, Window, prom_expression, success
from server import Observer, Server
from cadvisor import CPU_METRICS, receiver

START = 1_800_000_000
NOW = START + 600
METRIC = "srebench_checkout_requests_total"
CFS = "container_cpu_cfs_throttled_periods_total"
TRACE = "00" + "a" * 30
OTHER_TRACE = "b" * 32
MIXED_TRACE = "c" * 32
PARTIAL_TRACE = "e" * 32


def trace(trace_id, lane="lane-01", start=START + 20, service="checkout"):
    return {"batches": [
        {"resource": {"attributes": [
            {"key": "srebench.lane", "value": {"stringValue": lane}},
            {"key": "service.name", "value": {"stringValue": service}},
            {"key": "internal", "value": {"stringValue": "hidden-resource"}},
        ]}, "scopeSpans": [{"scope": {"name": "hidden-scope"}, "spans": [{
            "traceId": trace_id, "spanId": "d" * 16, "parentSpanId": "e" * 16,
            "startTimeUnixNano": str(start * NS), "endTimeUnixNano": str(start * NS + 1_000_000),
            "name": "product-catalog GetProduct", "attributes": [
                {"key": "hidden-attribute", "value": {"stringValue": "hidden-payload"}},
                {"key": "http.response.status_code", "value": {"intValue": "504"}},
                {"key": "rpc.method", "value": {"stringValue": "GetProduct"}},
                {"key": "error.type", "value": {"stringValue": "DeadlineExceeded"}},
            ],
            "events": [{"name": "exception", "timeUnixNano": str(start * NS), "attributes": [
                {"key": "exception.message", "value": {"stringValue": "catalog timeout email=synthetic@example.invalid"}},
            ]}],
            "links": [{"traceId": OTHER_TRACE}],
            "status": {"code": 2, "message": 'catalog deadline exceeded password="synthetic two words"'},
        }]}]},
    ]}


class Source:
    def __init__(self):
        self.calls = []
        self.samples = [{"metric": {"__name__": METRIC, "srebench_lane": "lane-01",
                                     "service_name": "checkout-probe", "run_id": "hidden-run"},
                         "values": [[NOW - 30, "12"], [START - 1, "10"], [NOW + 1, "11"]]}]
        self.traces = {
            TRACE: trace(TRACE), OTHER_TRACE: trace(OTHER_TRACE, "lane-02"),
            MIXED_TRACE: {"batches": trace(MIXED_TRACE)["batches"] + trace(MIXED_TRACE, "lane-02")["batches"]},
            PARTIAL_TRACE: trace(PARTIAL_TRACE),
        }

    def __call__(self, backend, path, params, deadline):
        self.calls.append((backend, path, params))
        if backend == "prometheus":
            if path.endswith("query_range"):
                return success(self.samples, "matrix")
            return success([{"metric": self.samples[0]["metric"], "value": [NOW, "42"]}], "vector")
        if backend == "loki":
            return success([
                {"stream": {"srebench_lane": "lane-01", "service_name": "checkout", "pod": "hidden-pod"},
                "values": [[str((NOW - 1) * NS), 'product-catalog timeout user_email=synthetic@example.invalid; '
                             'Authorization: Bearer synthetic-token', {"severity_text": "error"}],
                            [str((NOW - 2) * NS), "hidden-info-body", {"severity_text": "info"}],
                            [str((START - 1) * NS), "outside-window", {"severity_text": "error"}]]},
                {"stream": {"srebench_lane": "lane-02", "service_name": "checkout"},
                 "values": [[str((NOW - 1) * NS), "other-lane", {"severity_text": "error"}]]},
                {"stream": {"srebench_lane": "lane-01", "service_name": "fault-controller"},
                 "values": [[str((NOW - 1) * NS), "hidden-control", {"severity_text": "error"}]]},
            ], "streams")
        if path == "/api/search":
            return {"traces": [{"traceID": trace_id.lstrip("0"), "rootTraceName": "hidden-summary"}
                               for trace_id in self.traces]}
        assert path.startswith("/api/v2/traces/")
        trace_id = path.rsplit("/", 1)[-1]
        return {"trace": self.traces[trace_id], "status": "PARTIAL" if trace_id == PARTIAL_TRACE else "COMPLETE"}


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.source = Source()
        self.observer = Observer(Window(START, START + 1000), self.source, lambda: NOW)

    def query(self, path, **params):
        return self.observer.query(path, params, time.monotonic() + 5)

    def test_prometheus_composes_native_expressions_and_scopes_every_selector(self):
        expr = f'sum(increase({METRIC}{{outcome="error"}}[5m])) / sum(increase({METRIC}[5m]))'
        projected, lookback = prom_expression(expr)
        self.assertEqual(lookback, 300)
        self.assertEqual(projected.count('srebench_lane="lane-01"'), 2)
        self.assertEqual(projected.count('service_name=~"checkout-probe|locust"'), 2)
        p95, _ = prom_expression('histogram_quantile(0.95, sum by (le) (rate('
                                 'srebench_checkout_duration_seconds_bucket[5m])))')
        self.assertIn('histogram_quantile(0.95, sum by (le)', p95)

    def test_prometheus_range_limits_input_history_and_projects_samples(self):
        result = self.query("/api/v1/query_range", query=f"sum(rate({METRIC}[5m]))",
                            start=str(START - 99), end=str(NOW + 99), step="1.0")
        _, _, sent = self.source.calls[-1]
        self.assertEqual((sent["start"], sent["end"], sent["step"], sent["lookback_delta"]),
                         (str(START + 300), str(NOW), "15", "30s"))
        self.assertEqual(result["data"]["result"], [
            {"metric": {"__name__": METRIC, "srebench_lane": "lane-01", "service_name": "checkout-probe"},
             "values": [[NOW - 30, "12"]]},
        ])
        self.source.samples[0]["metric"]["srebench_lane"] = "lane-02"
        with self.assertRaises(Rejected):
            self.query("/api/v1/query_range", query=METRIC)

    def test_prometheus_denies_disallowed_selectors_and_time_semantics(self):
        for expr in (f'{METRIC}{{srebench_lane="lane-02"}}', f'{METRIC}{{run_id="past"}}',
                     f'{METRIC}{{srebench_lane=~"lane.*"}}', f'{METRIC} offset 1d',
                     f'{METRIC} @ {START - 1}', f'sum_over_time({METRIC}[5m:1m])',
                     f'info({METRIC})', f'sum by (instance) ({METRIC})', "target_info"):
            with self.subTest(expr=expr), self.assertRaises(Rejected):
                self.query("/api/v1/query", query=expr)
        with self.assertRaises(Rejected):
            self.query("/api/v1/query", query=f"rate({METRIC}[5m])", time=str(START + 299))
        self.assertEqual(self.source.calls, [])

    def test_cadvisor_keeps_only_catalog_cpu_for_the_two_lane_namespaces(self):
        [job] = receiver()["config"]["scrape_configs"]
        self.assertEqual(job["metrics_path"], "/metrics/cadvisor")
        self.assertEqual(job["scheme"], "https")
        self.assertEqual(job["sample_limit"], 64)
        keep, lane, labels = job["metric_relabel_configs"]
        self.assertTrue(set(CPU_METRICS) <= METRICS)
        for name in CPU_METRICS:
            for namespace in ("sre-bench-lane-01", "sre-bench-lane-02"):
                row = f"{name};{namespace};product-catalog;product-catalog-abc;total"
                self.assertRegex(row, f"^(?:{keep['regex']})$")
                self.assertEqual(re.fullmatch(lane["regex"], namespace)[1], namespace[-7:])
        for row in (f"{CFS};default;product-catalog;product-catalog-abc;",
                    f"{CFS};sre-bench-lane-01;POD;product-catalog-abc;",
                    "container_memory_usage_bytes;sre-bench-lane-01;product-catalog;product-catalog-abc;"):
            self.assertNotRegex(row, f"^(?:{keep['regex']})$")
        self.assertNotRegex("image", f"^(?:{labels['regex']})$")

    def test_cadvisor_projects_catalog_workload_and_drops_cgroup_labels(self):
        self.source.samples[0]["metric"] = {
            "__name__": CFS, "srebench_lane": "lane-01", "container": "product-catalog",
            "pod": "product-catalog-abc", "cpu": "total", "id": "/kubepods/internal-id",
            "instance": "node.internal:10250",
        }
        result = self.query("/api/v1/query", query=CFS)
        self.assertIn('srebench_lane="lane-01"', self.source.calls[-1][2]["query"])
        self.assertEqual(result["data"]["result"][0]["metric"], {
            "__name__": CFS, "srebench_lane": "lane-01", "container": "product-catalog",
        })

    def test_metadata_is_static_and_redirects_are_not_upstream_queries(self):
        self.assertEqual(self.query("/api/v1/label/srebench_lane/values")["data"], ["lane-01"])
        self.assertEqual(self.query("/loki/api/v1/label/pod/values")["data"], [])
        self.assertEqual(self.query("/api/v2/search/tags")["scopes"][0]["tags"],
                         ["service.name", "srebench.lane"])
        for path in ("/api/v1/targets", "/api/datasources/proxy/uid/other/api/v1/query",
                     "/api/datasources/proxy/uid/loki/api/v1/query", "/loki/api/v1/delete"):
            with self.subTest(path=path), self.assertRaises(Rejected):
                self.query(path)
        self.assertEqual(self.source.calls, [])

    def test_loki_filters_inside_lane_and_only_searches_projected_log_text(self):
        result = self.query("/loki/api/v1/query_range", query='{service_name="checkout"} |= "timeout"')
        self.assertEqual(self.source.calls[-1][2]["query"], '{service_name="checkout",srebench_lane="lane-01"}')
        self.assertEqual(result["data"]["result"], [
            {"stream": {"srebench_lane": "lane-01", "service_name": "checkout"},
             "values": [[str((NOW - 1) * NS),
                         "severity=ERROR product-catalog timeout [redacted field]; [redacted auth]"]]},
        ])
        no_raw_query = self.query("/loki/api/v1/query_range", query='{} |= "synthetic-token"')
        self.assertEqual(no_raw_query["data"]["result"], [])
        self.assertIn('service_name=~"', self.source.calls[-1][2]["query"])
        for expression in ('{srebench_lane="lane-02"}', '{service_name="fault-controller"}',
                           '{} | json', '{} |~ "keyword"', '{pod="hidden-pod"}'):
            with self.subTest(expression=expression), self.assertRaises(Rejected):
                self.query("/loki/api/v1/query_range", query=expression)

    def test_tempo_requires_scoped_search_and_rejects_mixed_or_out_of_window_traces(self):
        old_trace = "f" * 32
        self.source.traces[old_trace] = trace(old_trace, start=START - 1)
        with self.assertRaises(Rejected) as denied:
            self.query(f"/api/traces/{OTHER_TRACE}")
        self.assertEqual(denied.exception.status, 404)
        self.assertEqual(self.source.calls, [])
        result = self.query("/api/search", q='{resource.service.name = "checkout"}', end=str(NOW + 500))
        search = self.source.calls[0][2]
        self.assertIn('resource.srebench.lane = "lane-01" && resource.service.name = "checkout"', search["q"])
        self.assertEqual(search["end"], str(NOW))
        [projected] = result["traces"]
        alias = projected["traceID"]
        self.assertRegex(alias, "^[a-f0-9]{32}$")
        for trace_id in self.source.traces:
            with self.subTest(trace_id=trace_id), self.assertRaises(Rejected):
                self.query(f"/api/v2/traces/{trace_id}")
        self.assertEqual(result, self.query("/api/search"))
        details = self.query(f"/api/traces/{alias}")
        self.assertNotIn("hidden-", json.dumps([result, details]))
        self.assertNotIn(TRACE, json.dumps(details))
        self.assertNotIn(OTHER_TRACE, json.dumps(details))
        span = details["batches"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(projected["rootServiceName"], "checkout")
        self.assertEqual(projected["rootTraceName"], "product-catalog GetProduct")
        self.assertIn("catalog deadline exceeded", span["status"]["message"])
        self.assertEqual(span["attributes"][0], {"key": "http.response.status_code", "value": {"intValue": "504"}})
        self.assertIn("catalog timeout", json.dumps(span["events"]))
        self.assertNotIn("synthetic", json.dumps(details))
        self.assertEqual(span["traceId"], alias)
        self.assertNotEqual(span["spanId"], "d" * 16)
        self.assertNotIn("parentSpanId", span)
        self.assertEqual(self.query(f"/api/v2/traces/{alias}"), {"trace": details})
        with self.assertRaises(Rejected):
            self.query(f"/api/v2/traces/{alias}", start=str(START + 22))
        with self.assertRaises(Rejected):
            self.query("/api/search", q='{resource.srebench.lane = "lane-02"}')

    def test_tempo_keeps_checkout_trace_with_flagd_and_hides_flag_text(self):
        checkout = trace(TRACE)
        checkout_span = checkout["batches"][0]["scopeSpans"][0]["spans"][0]
        flagd = trace(TRACE, start=START + 21, service="flagd")["batches"][0]
        flagd_span = flagd["scopeSpans"][0]["spans"][0]
        flag = {"key": "feature_flag.key", "value": {"stringValue": "synthetic-switch-name"}}
        checkout_span["attributes"].append(flag)
        flagd["resource"]["attributes"].append(flag)
        flagd_span.update(spanId="e" * 16, parentSpanId=checkout_span["spanId"],
                          name="ResolveBoolean for synthetic-switch-name",
                          status={"code": 2, "message": "synthetic-injection-settings"},
                          attributes=[flag, {"key": "rpc.method",
                                             "value": {"stringValue": "synthetic-switch-name"}}],
                          events=[{"name": "exception", "timeUnixNano": flagd_span["startTimeUnixNano"],
                                   "attributes": [{"key": "exception.message",
                                                   "value": {"stringValue": "synthetic-gold-label"}}]}])
        del checkout_span["parentSpanId"]
        checkout["batches"].append(flagd)
        self.source.traces = {TRACE: checkout}

        [summary] = self.query("/api/search", q='{resource.service.name = "checkout"}')["traces"]
        self.assertEqual((summary["rootServiceName"], summary["spanCount"]), ("checkout", 2))
        details = self.query(f"/api/v2/traces/{summary['traceID']}")["trace"]
        checkout_result, flagd_result = details["batches"]
        parent = checkout_result["scopeSpans"][0]["spans"][0]
        self.assertIn("catalog timeout", json.dumps(parent["events"]))
        self.assertEqual(flagd_result["resource"]["attributes"], [
            {"key": "srebench.lane", "value": {"stringValue": "lane-01"}},
            {"key": "service.name", "value": {"stringValue": "flagd"}},
        ])
        [span] = flagd_result["scopeSpans"][0]["spans"]
        span_alias = span["spanId"]
        self.assertRegex(span_alias, "^[0-9a-f]{16}$")
        self.assertNotEqual(span_alias, flagd_span["spanId"])
        self.assertEqual(span, {
            "name": "flagd", "status": {"code": 2}, "traceId": summary["traceID"], "spanId": span_alias,
            "parentSpanId": parent["spanId"], "startTimeUnixNano": flagd_span["startTimeUnixNano"],
            "endTimeUnixNano": flagd_span["endTimeUnixNano"],
        })
        visible = json.dumps([summary, details])
        for marker in ("synthetic-switch-name", "synthetic-injection-settings",
                       "synthetic-gold-label", "feature_flag.key"):
            self.assertNotIn(marker, visible)

        self.source.traces = {TRACE: {"batches": [flagd]}}
        [summary] = self.query("/api/search")["traces"]
        self.assertEqual(summary["rootTraceName"], "flagd")

    def test_tempo_flagd_resource_requires_the_same_lane_and_window(self):
        for lane, start in (("lane-02", START + 20), (None, START + 20), ("lane-01", START - 1)):
            with self.subTest(lane=lane, start=start):
                flagd = trace(TRACE, lane, start=start, service="flagd")["batches"][0]
                if lane is None:
                    del flagd["resource"]["attributes"][0]
                checkout = trace(TRACE)
                checkout["batches"].append(flagd)
                self.source.traces = {TRACE: checkout}
                self.assertEqual(self.query("/api/search")["traces"], [])
        self.assertNotIn("flagd", self.query("/api/search/tag/service.name/values")["tagValues"])
        with self.assertRaises(Rejected):
            self.query("/api/search", q='{resource.service.name = "flagd"}')

    def test_run_expiry_closes_even_cached_traces_and_schema(self):
        alias = self.query("/api/search")["traces"][0]["traceID"]
        for now in (START - 1, START + 1000):
            self.observer.clock = lambda: now
            for path in (f"/api/traces/{alias}", "/api/datasources"):
                with self.subTest(now=now, path=path), self.assertRaises(Rejected) as denied:
                    self.query(path)
                self.assertEqual(denied.exception.status, 403)

    def test_http_native_routes_and_write_refusals(self):
        with Server(("127.0.0.1", 0), self.observer) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(method, path, body=None):
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    connection.request(method, path, body, {"Content-Type": "application/x-www-form-urlencoded"})
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                status, sources = request("GET", "/api/datasources")
                self.assertEqual(status, 200)
                self.assertEqual([item["uid"] for item in sources], ["prometheus", "loki", "tempo"])
                status, metric = request("GET", f"/api/datasources/proxy/uid/prometheus/api/v1/query?query={METRIC}")
                self.assertEqual((status, metric["data"]["result"][0]["value"]), (200, [NOW, "42"]))
                status, _ = request("POST", "/api/v1/query", urlencode({"query": METRIC}))
                self.assertEqual(status, 200)
                before = len(self.source.calls)
                status, _ = request("POST", "/loki/api/v1/push", "a=b")
                self.assertEqual(status, 405)
                status, _ = request("DELETE", "/api/v1/admin/tsdb/delete_series")
                self.assertEqual(status, 405)
                status, _ = request("POST", "/api/v1/query", urlencode([("query", METRIC), ("query", "up")]))
                self.assertEqual(status, 400)
                self.assertEqual(before, len(self.source.calls))
            finally:
                server.shutdown()
                thread.join()

    def test_manifests_confine_workload_and_network(self):
        command = [sys.executable, str(Path(__file__).with_name("manifest.py")),
                   "--start", str(START), "--end", str(NOW)]
        docs = list(yaml.safe_load_all(subprocess.check_output(command, text=True)))
        self.assertEqual({item["kind"] for item in docs}, {"Namespace", "NetworkPolicy", "ConfigMap", "Deployment"})
        deploy = next(item for item in docs if item["kind"] == "Deployment")
        spec = deploy["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["cpu"], "10m")
        self.assertIn("sre-bench-obs", json.dumps(spec["affinity"]))
        self.assertEqual(deploy["metadata"]["namespace"], "sre-bench-product-observation")
        policies = [item for item in docs if item["kind"] == "NetworkPolicy"]
        self.assertEqual({item["metadata"]["namespace"] for item in policies},
                         {"sre-bench-product-observation", "sre-bench-observability"})
        for policy in policies:
            if policy["metadata"]["namespace"] == "sre-bench-product-observation":
                self.assertEqual(policy["spec"]["ingress"], [])
            else:
                self.assertEqual(policy["spec"]["policyTypes"], ["Ingress"])
                self.assertNotIn("egress", policy["spec"])
                allowed = policy["spec"]["ingress"][0]
                self.assertIn("sre-bench-product-observation", json.dumps(allowed["from"]))
                self.assertEqual(len(allowed["ports"]), 1)
        expired = subprocess.run(command[:-1] + [str(START)], capture_output=True, check=False)
        self.assertNotEqual(expired.returncode, 0)
        self.assertEqual(expired.stdout, b"")


if __name__ == "__main__":
    unittest.main()
