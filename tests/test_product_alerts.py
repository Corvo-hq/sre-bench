import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from harness.live.product_alerts import ingest_receiver_log
from harness.live.product_launch import opensre_launch
from harness.product_alerts import ALERT_NAME, ProductAlerts, ProductInvestigation, local_prometheus, utc
from harness.service import RunService
from harness.storage import Journal
from injector.control import Lane

LABELS = {"alertname": ALERT_NAME, "slo": "checkout_latency", "srebench_lane": "lane-02"}
TOKENS = {"alertmanager": "A" * 32, "signoz": "S" * 32}


class NativeProductAlerts(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Journal(Path(tmp.name) / "alerts.sqlite")
        self.now = 2000
        self.samples = []
        self.pending = False
        self.source_values = {"sum(increase": "50", "histogram_quantile": "0.4"}
        self.alerts = ProductAlerts(self.journal, self.prometheus, clock=lambda: self.now)
        self.service = RunService(None, self.journal, None, {}, "W" * 32,
                                  product_alerts=self.alerts, product_alert_tokens=TOKENS)

    def prometheus(self, query, at):
        self.assertIn('srebench_lane="lane-02"', query)
        if (operation := query.split("(", 1)[0]) in {"sum", "histogram_quantile"}:
            self.assertRegex(query, 'run_id="(?:run|P0[1-4])"')
            key = "sum(increase" if operation == "sum" else operation
            value = self.source_values[key]
            shape = "vector"
            result = [{"metric": {}, "value": [at, value]}] if value is not None else []
        elif '[' in query:
            self.assertIn('alertstate="firing"', query)
            shape = "matrix"
            result = ([{"metric": {**LABELS, "alertstate": "firing"}, "values": self.samples}]
                      if self.samples else [])
        else:
            self.assertNotIn('alertstate', query)
            shape = "vector"
            result = [{}] if self.pending else []
        return {"status": "success", "data": {"resultType": shape, "result": result}}

    def delivery(self, **changes):
        return {"alerts": [{"status": "firing", "startsAt": utc(2002),
                            "fingerprint": "01" * 8,
                            "labels": {**LABELS, "fault": "R06", "private": "hidden"},
                            "annotations": {"bad": "gold"}, **changes}]}

    def post(self, base, source, payload, token=None):
        request = Request(f"{base}/webhooks/products/{source}", json.dumps(payload).encode(),
                          {"Authorization": "Bearer " + (token or TOKENS[source])})
        with urlopen(request, timeout=3) as response:
            return json.load(response)["accepted"]

    def test_reference_and_native_delivery_are_required_for_each_entry(self):
        for product in ("P01", "P02", "P03", "P04"):
            with self.subTest(product=product), self.service.listen() as base:
                source = "signoz" if product == "P03" else "alertmanager"
                other = "alertmanager" if source == "signoz" else "signoz"
                self.now = 2000
                self.samples = []
                launches = []
                runner = ProductInvestigation(self.alerts, product,
                                              lambda body, rca, pr, check: launches.append((body, rca, pr)))
                runner.arm(product, Lane("lane-02"), 1399, 2000)
                self.now = 2030
                self.assertEqual(self.post(base, other, self.delivery()), 1)
                self.assertIsNone(self.alerts.take(product))
                self.samples = [(2006, "1"), (2010, "1")]
                self.assertIsNone(self.alerts.take(product))
                self.assertEqual(self.post(base, source, self.delivery(startsAt="1970-01-01T06:03:22+05:30")), 1)
                self.assertEqual(self.post(base, source, self.delivery()), 0)
                runner.investigate(product, lambda: None)
                (body, rca, pr), = launches
                self.assertEqual((rca, pr), (2606, 3206))
                self.assertNotIn("gold", str(body))
                self.assertNotIn("R06", str(body))
                if product == "P02":
                    self.assertIn("benchmark_task", body["annotations"])
                elif product == "P04":
                    self.assertEqual(body[0]["labels"]["alertname"], ALERT_NAME)
                else:
                    self.assertIn(ALERT_NAME, body)
                item = next(event["payload"] for event in self.journal.events(product)
                            if event["kind"] == "product_alert_trigger")
                self.assertEqual(item["rca_deadline"], utc(2606))
                self.assertEqual(item["pr_deadline"], utc(3206))
                with self.assertRaises(RuntimeError):
                    self.alerts.take(product)
                runner.close(product)

    def test_stale_wrong_lane_and_cross_capabilities(self):
        with self.service.listen() as base:
            self.pending = True
            with self.assertRaises(RuntimeError):
                self.alerts.arm("run", "lane-02", "P01", 1399, 2000, alert_timeout=60)
            self.pending = False
            self.alerts.arm("run", "lane-02", "P01", 1399, 2000, alert_timeout=60)
            self.now = 2030
            self.assertEqual(self.post(base, "alertmanager", self.delivery(startsAt=utc(1999))), 0)
            self.assertEqual(self.post(base, "alertmanager", self.delivery(status="resolved")), 0)
            self.assertEqual(self.post(base, "alertmanager", self.delivery(
                labels={**LABELS, "srebench_lane": "lane-01"})), 0)
            for token in (TOKENS["signoz"], "W" * 32):
                with self.assertRaises(HTTPError) as caught:
                    self.post(base, "alertmanager", self.delivery(), token=token)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
            self.now = 2061
            self.assertEqual(self.post(base, "alertmanager", self.delivery()), 0)
            with self.assertRaises(TimeoutError):
                self.alerts.take("run")

    def test_runner_hook_from_prometheus_and_webhook_to_native_cli_and_candidate(self):
        queries = []
        observer = self.prometheus

        class Prometheus(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path != "/api/v1/query":
                    self.send_error(404)
                    return
                params = parse_qs(url.query)
                query, at = params["query"][0], float(params["time"][0])
                queries.append((query, at))
                body = json.dumps(observer(query, at)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        candidate = object()

        def check_active():
            pass

        def cli(argv, prompt, rca, pr, check):
            check()
            self.assertEqual(argv[0], "opensre")
            self.assertIn(ALERT_NAME, prompt)
            self.assertEqual((rca, pr), (2606, 3206))
            return candidate

        def verify(run, lane, proposed, check):
            check()
            self.assertEqual((run, lane, proposed), ("run", "lane-02", candidate))
            return "verified"

        with ThreadingHTTPServer(("127.0.0.1", 0), Prometheus) as observer_server:
            worker = Thread(target=observer_server.serve_forever, daemon=True)
            worker.start()
            try:
                self.alerts.prometheus = local_prometheus(observer_server.server_port)
                runner = ProductInvestigation(self.alerts, "P01", opensre_launch(cli), verify_candidate=verify)
                with self.service.listen() as base:
                    runner.arm("run", Lane("lane-02"), 1399, 2000)
                    self.now = 2030
                    self.samples = [(2006, "1")]
                    self.assertEqual(self.post(base, "alertmanager", self.delivery()), 1)
                    self.assertEqual(runner.investigate("run", check_active), "verified")
                    runner.close("run")
            finally:
                observer_server.shutdown()
                worker.join()
        self.assertEqual([at for _, at in queries], [2000, 2000, 2000, 2030])
        self.assertTrue(queries[-1][0].endswith("[30s]"))

    def test_reference_alert_needs_live_healthy_inputs(self):
        for counts, latency in ((None, "0.4"), ("29", "0.4"), ("150", "NaN"), ("200", "0.9")):
            with self.subTest(counts=counts, latency=latency):
                self.source_values.update({"sum(increase": counts, "histogram_quantile": latency})
                with self.assertRaisesRegex(RuntimeError, "no qualifying healthy checkout baseline"):
                    self.alerts.arm("run", "lane-02", "P01", 1399, 2000, alert_timeout=60)
                self.assertIsNone(self.alerts.active)

    def test_native_receiver_preserves_original_timestamp_and_lane(self):
        def row(received, payload):
            return json.dumps({"received_at": utc(received), "payload": payload})

        output = "\n".join((
            "a truncated log prefix",
            '{"received_at":',
            row(1999, self.delivery(startsAt=utc(1998))),
            row(2001, self.delivery()),
            row(2031, self.delivery()),
            row(2011, self.delivery(labels={**LABELS, "srebench_lane": "lane-01"})),
            row(2012, self.delivery()),
            row(2013, self.delivery()),
        ))
        dispatched = []
        runner = ProductInvestigation(self.alerts, "P04", lambda payload, *_: dispatched.extend(payload),
                                      poll_native=lambda alerts: ingest_receiver_log(alerts, output))
        runner.arm("run", Lane("lane-02"), 1399, 2000)
        self.now = 2030
        self.samples = [(2006, "1")]
        runner.investigate("run", lambda: None)
        self.assertEqual(dispatched[0]["updatedAt"], utc(2012))
        events = [event for event in self.journal.events("run") if event["kind"] == "product_alert_delivery"]
        self.assertEqual(len(events), 1)


class ProductLaunchTransports(unittest.TestCase):
    def test_headless_commands_receive_prompt_via_stdin(self):
        from harness.live.product_launch import claude_launch, opensre_launch

        def fake_cli(argv, prompt, rca, pr, check):
            check()
            self.assertEqual((prompt, rca, pr), ("agreed prompt", 120, 240))
            return argv

        opensre = opensre_launch(fake_cli)
        claude = claude_launch(fake_cli, "/run/mcp.json", "mcp__signoz__signoz_query_metrics")
        self.assertEqual(opensre("agreed prompt", 120, 240, lambda: None)[-1], "-")
        self.assertIn("--strict-mcp-config", claude("agreed prompt", 120, 240, lambda: None))

    def test_alertmanager_origin_can_bind_only_the_relay_socket(self):
        from harness.live.product_launch import UnixHTTP, holmes_alertmanager

        payload = [{"labels": LABELS}]
        with TemporaryDirectory() as root:
            path = Path(root) / "alertmanager.sock"
            with holmes_alertmanager(payload, lambda: None, socket_path=path) as origin:
                self.assertIsNone(origin)
                client = UnixHTTP(str(path), 2)
                try:
                    client.request("GET", "/api/v2/alerts")
                    self.assertEqual(json.load(client.getresponse()), payload)
                finally:
                    client.close()
            self.assertFalse(path.exists())

    def test_holmes_reads_only_live_scoped_alert(self):
        from contextlib import nullcontext
        from harness.live.product_launch import holmes_launch

        revoked = False
        payload = [{"labels": LABELS}]

        def check():
            if revoked:
                raise PermissionError("closed")

        def fake_cli(argv, prompt, rca, pr, lease):
            nonlocal revoked
            lease()
            self.assertIsNone(prompt)
            self.assertIn("srebench_lane=lane-02", argv)
            origin = argv[argv.index("--alertmanager-url") + 1]
            with urlopen(origin + "/api/v2/alerts?active=true", timeout=2) as response:
                self.assertEqual(json.load(response), payload)
            for method, path, status in (("GET", "/ui", 404), ("POST", "/api/v2/alerts", 501)):
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(origin + path, method=method), timeout=2)
                self.assertEqual(error.exception.code, status)
                error.exception.close()
            revoked = True
            with self.assertRaises(HTTPError) as error:
                urlopen(origin + "/api/v2/alerts", timeout=2)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
            return "done"

        self.assertEqual(holmes_launch(fake_cli, "/run/holmes.yaml", nullcontext)(
            payload, 120, 240, check), "done")

    def test_nuphos_uses_private_socket_and_native_capability_exactly_once(self):
        from http.server import BaseHTTPRequestHandler
        from socketserver import UnixStreamServer
        from threading import Thread
        from harness.live.product_launch import nuphos_launch

        seen = []

        class Nuphos(BaseHTTPRequestHandler):
            def address_string(self):
                return "unix"

            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append((self.path, self.headers["X-Webhook-Secret"],
                             json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()

        with TemporaryDirectory() as directory, UnixStreamServer(str(Path(directory) / "alerts.sock"), Nuphos) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                payload = {"annotations": {"benchmark_task": "test"}}
                launch = nuphos_launch(directory, "fixed-run", "fake-fixture",
                                       lambda rca, pr, check: (rca, pr), clock=lambda: 90)
                self.assertEqual(launch(payload, 120, 240, lambda: None), (120, 240))
                self.assertEqual(seen, [("/webhooks/fixed-run", "fake-fixture", payload)])
                with self.assertRaises(TimeoutError):
                    launch(payload, 90, 240, lambda: None)
                self.assertEqual(len(seen), 1)
            finally:
                server.shutdown()
                worker.join()
