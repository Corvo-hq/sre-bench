"""Synthetic two-lane upstreams exercised through the native product relays."""
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from harness.live.product_kube import KubernetesScope, KubeError, kubernetes_origin
from harness.live.product_container import STDERR_CAPTURE_LIMIT, cli_container, redact_stderr
from harness.live.product_launch import UnixHTTP
from harness.live.product_native import holmes_native_toolsets, native_cli
from harness.live.product_observation import PrivateHandler, PrivateOrigins, holmes_health_request
from harness.live.product_run import relay_query, verify_native_observer
from harness.storage import Journal
from injector.control import Lane


NS = "sre-bench-lane-01"
OTHER = "sre-bench-lane-02"
START = 1_800_000_000
NOW = START + 600
CATALOG = "product-catalog"
RS = CATALOG + "-hidden-variant"
PODS = "/api/v1/namespaces/" + NS + "/pods"
MANIFEST = os.getenv("SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST")


class HolmesHealthRequests(unittest.TestCase):
    def test_pinned_loki_probe_keeps_the_call_window_and_scope(self):
        path = "/loki/api/v1/query_range?"
        params = {"query": '{job="test_endpoint"}', "limit": "1",
                  "start": "2026-12-07T03:00:00Z", "end": "2026-12-07T03:00:01Z"}
        query = urlencode(params)
        routed, reply = holmes_health_request("loki", path + query)
        self.assertEqual(parse_qs(urlsplit(routed).query),
                         {k: [v] for k, v in (params | {"query": '{service_name="checkout"}'}).items()})
        self.assertEqual(reply["data"]["result"], [])
        for request in (path + query + "&query=", path + query + "&tenant=lane-02"):
            self.assertEqual(holmes_health_request("loki", request), (request, None))

    def test_pinned_tempo_probe_uses_the_scoped_native_search(self):
        path = "/api/search?" + urlencode({"q": '{ .service.name = "test-endpoint" }', "limit": 1})
        routed, reply = holmes_health_request("tempo", path)
        self.assertEqual(parse_qs(urlsplit(routed).query),
                         {"q": ['{ resource.service.name = "checkout" }'], "limit": ["1"]})
        self.assertEqual(reply, {"traces": []})
        self.assertEqual(holmes_health_request("grafana", path), (path, None))


class NativeStderrRedaction(unittest.TestCase):
    def test_masks_credentials_and_multiline_keys_before_limiting_utf8_tail(self):
        grant = "single-run-capability-synthetic-value"
        raw = ("-----BEGIN PRIVATE KEY-----\n" + "a" * 5000 + "\nkey-material\n"
               "-----END PRIVATE KEY-----\n" + "失敗" * 800 + "\n"
               "token=short fixture token; native error\n"
               "prefix " + grant[:12] + "\x1b[31m" + grant[12:] + "\x1b[0m\n"
               "DB URL https://fixture:raw-pass@example.invalid\n"
               "Authorization: Bearer sk-fixturevalue0123456789\nlast line\n")
        tail, capture = redact_stderr(BytesIO(raw.encode()), (grant,))
        self.assertEqual(capture, "captured")
        self.assertLessEqual(len(tail.encode()), 4096)
        self.assertTrue(tail.endswith("last line\n"))
        self.assertIn("native error", tail)
        for private in ("key-material", "a" * 20, "short fixture token", grant, "raw-pass", "fixturevalue"):
            self.assertNotIn(private, tail)

    def test_oversized_stderr_is_drained_but_never_retained(self):
        stream = BytesIO(b"x" * STDERR_CAPTURE_LIMIT + b"private suffix")
        self.assertEqual(redact_stderr(stream, ()), ("", "capture_limit"))
        self.assertEqual(stream.read(), b"")


class NativeStderrJournal(unittest.TestCase):
    grant = "single-run-capability-synthetic-value"

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.journal = Journal(self.root / "journal.sqlite")
        self.record_failure = partial(self.journal.append, "run", "product_cli_diagnostics")

    def launch(self, exit_code, callback):
        sockets = self.root / "sockets"
        sockets.mkdir(mode=0o700)
        inputs = self.root / "inputs"
        inputs.mkdir()

        def spawn(args, *, stdin, stdout, stderr, env):
            stdout.write(b"completed")
            folded = self.grant[:19] + "\r\n  \x1b[31m" + self.grant[19:] + "\x1b[0m"
            return Mock(returncode=exit_code, poll=Mock(return_value=exit_code),
                        stderr=BytesIO(f"wrapped: {folded}\nmy diagnostic\n".encode()))

        with socket.socket(socket.AF_UNIX) as origin:
            origin.bind(str(sockets / "model.sock"))
            with (patch("harness.live.product_container.docker"),
                  patch("harness.live.product_container.subprocess.Popen", side_effect=spawn)):
                with cli_container("sha256:" + "1" * 64, sockets, inputs, {},
                                   on_failure=callback, credentials=(self.grant,)) as (run, _):
                    return run(("product",), None, time.time() + 10, time.time() + 20, lambda: None)

    def test_nonzero_exit_records_redacted_folded_grants_in_private_journal(self):
        with self.assertRaisesRegex(RuntimeError, "exited with status 17"):
            self.launch(17, self.record_failure)
        event, = self.journal.events("run")
        self.assertEqual(event["kind"], "product_cli_diagnostics")
        self.assertEqual(event["payload"], {"exit_code": 17, "stderr_capture": "captured",
                                            "stderr_tail": "wrapped: [redacted]\nmy diagnostic\n"})

    def test_success_never_calls_failure_callback(self):
        callback = Mock()
        self.assertEqual(self.launch(0, callback), "completed")
        callback.assert_not_called()

    def test_callback_failure_records_marker_without_masking_process_exit(self):
        callback = Mock(side_effect=[RuntimeError("journal callback failed"), None])
        with self.assertRaisesRegex(RuntimeError, "exited with status 17"):
            self.launch(17, callback)
        self.assertEqual(callback.call_count, 2)
        callback.assert_called_with(exit_code=17, stderr_tail="", stderr_capture="capture_failed")

    def test_reader_failure_records_marker_without_masking_process_exit(self):
        with patch("harness.live.product_container.redact_stderr", side_effect=RuntimeError("redactor failed")):
            with self.assertRaisesRegex(RuntimeError, "exited with status 17"):
                self.launch(17, self.record_failure)
        event, = self.journal.events("run")
        self.assertEqual(event["payload"], {"exit_code": 17, "stderr_capture": "capture_failed", "stderr_tail": ""})


class FormalObservationCheck(unittest.TestCase):
    def test_retries_identical_observation_read_after_one_rate_window(self):
        busy = HTTPError(None, 429, "Too Many Requests", {}, None)
        with patch("harness.live.product_run.urlopen", side_effect=[busy, BytesIO(b'{"data":[]}')]) as fetch:
            with patch("harness.live.product_run.time.sleep") as wait:
                self.assertEqual(relay_query(8085, "/api/search", start="545", end="600"), {"data": []})
        wait.assert_called_once_with(1)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[0], fetch.call_args_list[1])

    def test_fails_closed_after_retry_or_non_rate_error(self):
        for code, calls in ((429, 2), (403, 1)):
            with self.subTest(code=code):
                error = HTTPError(None, code, "Rejected", {}, None)
                with patch("harness.live.product_run.urlopen", side_effect=error) as fetch:
                    with patch("harness.live.product_run.time.sleep"):
                        with self.assertRaises(HTTPError) as rejected:
                            relay_query(8085, "/api/search", start="545", end="600")
                self.assertEqual(rejected.exception.code, code)
                self.assertEqual(fetch.call_count, calls)

    def test_requires_diagnostics_from_each_scoped_signal(self):
        logs = {"data": {"result": [{"values": [["2", "Checkout timeout"]]}]}}
        success = {"traces": [{"traceID": "opaque-trace"}]}
        detail = {"trace": {"batches": [{"scopeSpans": [{"spans": [{"name": "flagd"}]}]}]}}
        redaction_failure = {"trace": {"batches": [{"scopeSpans": [{"spans": [{"name": "flagd-config"}]}]}]}}
        with patch("harness.live.product_run.verify_observer", return_value={"checkout": 1}):
            with patch("harness.live.product_run.relay_query", side_effect=[logs, success, detail]) as query:
                self.assertEqual(verify_native_observer(8085, 600, earliest=545),
                                 {"checkout": 1, "loki_entries": 1, "tempo_traces": 1, "tempo_spans": 1})
                self.assertEqual(query.call_args.kwargs, {"start": "545", "end": "600"})
            with patch("harness.live.product_run.relay_query", side_effect=[logs, {"traces": []}]):
                with self.assertRaisesRegex(RuntimeError, "incomplete Checkout logs or traces"):
                    verify_native_observer(8085, 600, earliest=545)
            with patch("harness.live.product_run.relay_query", side_effect=[logs, success, redaction_failure]):
                with self.assertRaisesRegex(ValueError, "exposed a control name"):
                    verify_native_observer(8085, 600, earliest=545)


def timestamp(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat().replace("+00:00", "Z")


def pod(suffix, namespace=NS, *, owner_uid="hidden-owner"):
    return {
        "metadata": {"name": RS + "-" + suffix, "namespace": namespace, "resourceVersion": "hidden-pod-version",
                     "uid": "hidden-pod-uid", "labels": {"app": CATALOG, "scenario": "hidden-test-case"},
                     "ownerReferences": [{"kind": "ReplicaSet", "name": RS, "controller": True, "uid": owner_uid}]},
        "spec": {"nodeName": "hidden-node", "containers": [
            {"name": CATALOG, "image": "hidden-image", "env": [{"name": "TOKEN", "value": "hidden-token"}],
             "resources": {"limits": {"cpu": "1500m", "memory": "256Mi"}, "requests": {"cpu": "10m"}}},
            {"name": "hidden-control", "image": "hidden-control-image"}]},
        "status": {"phase": "Running", "containerStatuses": [
            {"name": CATALOG, "ready": True, "restartCount": 1, "imageID": "hidden-digest"}]},
    }


def event(name, when, related):
    return {
        "metadata": {"name": name, "namespace": NS, "resourceVersion": "hidden-event-version"},
        "involvedObject": {"kind": "Pod", "namespace": NS, "name": related},
        "regarding": {"kind": "Pod", "namespace": NS, "name": related},
        "type": "Warning", "reason": "Unhealthy", "lastTimestamp": timestamp(when),
        "message": "hidden-telltale", "note": "hidden-telltale",
    }


class FakeKube:
    def __init__(self):
        self.calls = []
        self.pods = [pod("a"), pod("b"), pod("cross", OTHER), pod("forged", owner_uid="hidden-wrong-uid")]
        self.events = [event("hidden-event-current", NOW - 4, RS + "-a"),
                       event("hidden-event-old", START - 1, RS + "-a"),
                       event("hidden-event-forged", NOW - 4, RS + "-forged")]
        self.parent = {"metadata": {"name": RS, "namespace": NS, "uid": "hidden-owner", "ownerReferences": [
            {"kind": "Deployment", "name": CATALOG, "controller": True}]}}

    def __call__(self, path, params, *, watch=False, text=False):
        self.calls.append((path, params))
        if f"/namespaces/{NS}/" not in path:
            raise AssertionError(f"unexpected upstream namespace: {path}")
        if path.endswith("/replicasets/" + RS):
            return self.parent
        if path == PODS:
            if watch:
                return [{"type": "MODIFIED", "object": item} for item in self.pods]
            return {"metadata": {"resourceVersion": "hidden-list-version"}, "items": self.pods}
        if path.endswith("/events"):
            return {"metadata": {"resourceVersion": "hidden-event-list-version"}, "items": self.events}
        if path.startswith(PODS + "/"):
            name, *rest = path.removeprefix(PODS + "/").split("/")
            if rest == ["log"] and text:
                return "\n".join(f"{timestamp(when)} {line}" for when, line in (
                    (START - 1, "ERROR hidden-old"), (NOW - 2, "WARN hidden-message"), (NOW + 1, "ERROR hidden-late"),
                ))
            if not rest:
                return next(item for item in self.pods if item["metadata"]["name"] == name)
        raise KubeError(404)


class KubeReadTests(unittest.TestCase):
    @contextmanager
    def origin(self):
        self.kube = FakeKube()
        self.now = NOW
        self.lease = True

        def check():
            if not self.lease:
                raise KubeError(403)

        self.scope = KubernetesScope(Lane("lane-01"), start=START, end=START + 900, fetch=self.kube, check=check,
                                     clock=lambda: self.now)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.sock = root / "kubernetes.sock"
            with kubernetes_origin(PrivateOrigins(root), self.scope, root) as (certificate, key):
                kubeconfig = json.loads((root / "kubeconfig").read_text())
                self.assertEqual(kubeconfig["users"][0]["user"], {"token": self.scope.token})
                self.assertTrue(certificate.exists() and key.exists())
                yield
            self.assertFalse((root / "kubeconfig").exists() or self.sock.exists() or key.exists())

    def request(self, path, *, token=None, method="GET"):
        connection = UnixHTTP(str(self.sock), timeout=5)
        try:
            connection.request(method, path, headers={
                "Authorization": "Bearer " + (self.scope.token if token is None else token)
            })
            response = connection.getresponse()
            payload = response.read().decode()
            self.assertNotIn("hidden-", payload)
            self.assertNotIn(OTHER, payload)
            if response.getheader("Content-Type") == "application/json":
                payload = json.loads(payload)
            return response.status, payload
        finally:
            connection.close()

    def test_typed_pods_paginate_watch_and_correlate_events_and_logs(self):
        with self.origin():
            label = {"labelSelector": "app=product-catalog"}
            status, first = self.request(PODS + "?" + urlencode(label | {"limit": 1}))
            self.assertEqual(status, 200)
            [item] = first["items"]
            alias = item["metadata"]["name"]
            self.assertRegex(alias, "^pod-[a-f0-9]{24}$")
            self.assertEqual(item["spec"]["containers"][0]["resources"]["limits"]["cpu"], "1500m")
            self.assertEqual(item["metadata"]["ownerReferences"][0]["apiVersion"], "apps/v1")
            next_page = first["metadata"]["continue"]
            status, page = self.request(PODS + "?" + urlencode(label | {"limit": 1, "continue": next_page}))
            self.assertEqual(status, 200)
            self.assertNotEqual(alias, page["items"][0]["metadata"]["name"])
            self.assertEqual(self.request(PODS + "?" + urlencode({"limit": 1, "continue": next_page}))[0], 410)
            self.assertEqual(self.request(PODS + "/" + alias)[1], item)
            self.assertEqual(self.request(PODS + "/" + alias + "/log?tailLines=20"), (200, "WARN\n"))
            self.assertEqual(self.request(PODS + "/" + alias + "/log?follow=true")[0], 400)

            events_path = f"/api/v1/namespaces/{NS}/events"
            status, events = self.request(events_path + "?" + urlencode({"fieldSelector": "involvedObject.name=" + alias}))
            self.assertEqual(status, 200)
            [related] = events["items"]
            self.assertEqual(related["involvedObject"]["name"], alias)
            self.assertEqual(related["message"], "Unhealthy")
            self.assertEqual(len(self.request(events_path)[1]["items"]), 1)

            revision = first["metadata"]["resourceVersion"]
            params = label | {"watch": "true", "timeoutSeconds": 120, "resourceVersion": revision}
            connection = UnixHTTP(str(self.sock), timeout=5)
            try:
                connection.request("GET", PODS + "?" + urlencode(params),
                                   headers={"Authorization": "Bearer " + self.scope.token})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                frames = [json.loads(line) for line in response.read().splitlines()]
                self.assertEqual(len(frames), 2)
                self.assertEqual(frames[0]["object"]["metadata"]["name"], alias)
                self.assertNotIn("hidden-", json.dumps(frames))
                self.assertEqual(next(params["timeoutSeconds"] for _, params in self.kube.calls if "watch" in params), 6)
            finally:
                connection.close()
            self.assertEqual(self.request(events_path + "?" + urlencode(params))[0], 410)

    def test_denies_writes_cross_lane_and_admin_and_expires(self):
        with self.origin():
            rejected = {
                f"/api/v1/namespaces/{OTHER}/pods": 404,
                f"/api/v1/namespaces/{NS}/secrets": 404,
                "/api/v1/nodes": 404,
                "/api/v1/pods": 404,
                PODS + "/../../secrets": 404,
                PODS + "/" + RS + "-a": 404,
                PODS + "?labelSelector=scenario=hidden-test-case": 400,
                PODS + "?resourceVersion=hidden-list-version&watch=true": 410,
                PODS + "?limit=1&limit=2": 400,
            }
            self.assertEqual(self.request(PODS, token="wrong")[0], 401)
            for method in ("POST", "PATCH", "DELETE"):
                self.assertEqual(self.request(PODS, method=method)[0], 405)
            for path, expected in rejected.items():
                with self.subTest(path=path):
                    self.assertEqual(self.request(path)[0], expected)
            self.assertEqual(self.kube.calls, [])
            self.assertEqual(self.request("/apis")[0], 200)
            self.lease = False
            self.assertEqual(self.request("/api/v1")[0], 403)
            self.lease = True
            self.now = START + 900
            self.assertEqual(self.request(PODS)[0], 403)


OPENSRE = """
from integrations.catalog import load_env_integrations
from integrations.config_models import KubernetesIntegrationConfig
from integrations.grafana.client import get_grafana_client
from integrations.kubernetes.client import KubernetesClient
integrations = load_env_integrations()
kinds = {entry.get('service') or entry.get('name') or entry.get('type') for entry in integrations}
assert {'grafana', 'kubernetes'} <= kinds, kinds
grafana = get_grafana_client()
assert set(grafana.discover_datasource_uids().values()) >= {'prometheus', 'loki', 'tempo'}
metric = grafana.query_mimir('srebench_checkout_requests_total')
assert metric['success'] and metric['metrics'][0]['value'][1] == '42', metric
with KubernetesClient(KubernetesIntegrationConfig(kubeconfig_path='/input/kubeconfig', namespace=namespace)) as kube:
    result = kube.list_pods(namespace, label_selector='app=product-catalog')
    assert result['success'] and result['total'] == 2, result
    alias = result['pods'][0]['name']
    assert alias.startswith('pod-') and 'hidden-' not in str(result)
    assert kube.get_pod_logs(namespace, alias)['lines'] == ['WARN']
    events = kube.get_events(namespace, field_selector='involvedObject.name=' + alias)
    assert events['success'] and events['total'] == 1 and events['events'][0]['reason'] == 'Unhealthy', events
"""

HOLMES = r"""
from holmes.plugins.toolsets.grafana.common import GrafanaTempoConfig
from holmes.plugins.toolsets.grafana.grafana_tempo_api import GrafanaTempoAPI
from holmes.plugins.toolsets.grafana.loki_api import execute_loki_query
import subprocess
import time
tempo = GrafanaTempoAPI(GrafanaTempoConfig(api_url=toolsets['grafana/tempo']['config']['api_url']))
assert tempo.query_echo_endpoint()
seen = tempo.search_traces_by_query('{resource.service.name = "checkout"}', start=start, end=now)
[trace] = seen['traces']
assert trace['traceID'] != raw_trace and 'hidden-' not in str(seen), seen
details = tempo.query_trace_by_id_v2(trace['traceID'])
assert trace['traceID'] in str(details) and 'hidden-' not in str(details), details
tags = tempo.search_tag_values_v2('resource.service.name')
assert 'checkout' in str(tags), tags
prometheus = toolsets['prometheus/metrics']['config']['prometheus_url']
assert request(prometheus + '/api/v1/query?query=srebench_checkout_requests_total')['data']['result'][0]['value'][1] == '42'
loki = toolsets['grafana/loki']['config']['api_url']
logs = execute_loki_query(loki, None, None, '{service_name="checkout"}', start * 10**9, now * 10**9, 10)
assert any('severity=ERROR product-catalog timeout' in entry['log'] for entry in logs), logs
assert all(entry['labels']['srebench_lane'] == 'lane-01' for entry in logs), logs
assert all(marker not in str(logs) for marker in ('synthetic', 'outside-window', 'hidden-pod')), logs
def kubectl(*args):
    result = subprocess.run(['kubectl', '--namespace', namespace, *args], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return result.stdout
assert 'pods' in kubectl('api-resources')
pods = json.loads(kubectl('get', 'pods', '-o', 'json'))
assert len(pods['items']) == 2 and 'hidden-' not in str(pods), pods
assert kubectl('logs', pods['items'][0]['metadata']['name']) == 'WARN\n'
# The pinned observer limits the shared listener to six queries per second.
time.sleep(1.05)
denied(tempo.config.api_url + '/api/v2/traces/' + raw_trace, 404)
denied(tempo.config.api_url + '/api/metrics/query', 403)
"""

CLIENT = """
import json
from pathlib import Path
import traceback
import urllib.parse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

def request(url):
    return json.load(urlopen(url, timeout=4))

def denied(url, status, **options):
    try:
        urlopen(Request(url, **options), timeout=4)
    except HTTPError as error:
        assert error.code == status, (url, error.code)
    else:
        raise AssertionError('Unexpected access')

def verify():
    assert not Path('/run/benchmark/kubernetes.sock').exists()
    assert not Path('/etc/nginx/kube.key').exists()
    assert not Path('/input/tls.key').exists()
    denied('https://127.0.0.1:8086/api/v1/namespaces/sre-bench-lane-02/pods', 404,
           headers={'Authorization': 'Bearer ' + json.loads(Path('/input/kubeconfig').read_text())['users'][0]['user']['token']})
    denied('https://127.0.0.1:8086/api/v1/namespaces/sre-bench-lane-01/pods', 403, method='POST')

try:
    # Use the test kubeconfig's CA for direct deny probes as well as native clients.
    import base64
    import ssl
    cfg = json.loads(Path('/input/kubeconfig').read_text())
    ca = base64.b64decode(cfg['clusters'][0]['cluster']['certificate-authority-data']).decode()
    ssl._create_default_https_context = lambda: ssl.create_default_context(cadata=ca)
    verify()
    exec(compile(program, "<native-client>", "exec"))
    print('isolated')
except Exception:
    traceback.print_exc(file=__import__('sys').stdout)
"""


@unittest.skipUnless(MANIFEST, "set SREBENCH_PRODUCTS_V2_SMOKE_MANIFEST to the built images manifest")
class ProductNativeContainerTests(unittest.TestCase):
    def test_failed_container_journals_only_redacted_stderr(self):
        from harness.storage import Journal

        image = json.loads(Path(MANIFEST).read_text())["products"]["holmesgpt"]["image_id"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sockets, inputs = root / "sockets", root / "inputs"
            sockets.mkdir(mode=0o700)
            inputs.mkdir(mode=0o755)
            journal = Journal(root / "journal.sqlite")
            origins = PrivateOrigins(sockets)
            kube = KubernetesScope(Lane("lane-01"), start=START, end=START + 900,
                                   fetch=FakeKube(), check=lambda: None, clock=lambda: NOW)
            credential = "opaque-single-run-fixture"

            def retain(**payload):
                journal.append("fixture", "product_cli_diagnostics", **payload)

            with origins.open("model", PrivateHandler), native_cli(
                "holmesgpt", image, sockets, inputs, {"FIXTURE_CREDENTIAL": credential},
                kubernetes=kube, observer_port=1, credentials=(credential,), on_failure=retain,
            ) as (launch, _):
                program = (
                    "import json, os, sys\n"
                    "with open('/input/kubeconfig') as file:\n"
                    "    print(json.load(file)['users'][0]['user']['token'], file=sys.stderr)\n"
                    "sys.stderr.write('x' * 131072 + '\\n')\n"
                    "print(os.environ['FIXTURE_CREDENTIAL'], file=sys.stderr)\n"
                    "print('runner failed', file=sys.stderr)\n"
                    "sys.exit(17)"
                )
                with self.assertRaisesRegex(RuntimeError, "^Native diagnostic exited with status 17$"):
                    launch(("python3", "-c", program), None, time.time() + 15, time.time() + 20, kube.active)
            [event] = journal.events("fixture")
            record = event["payload"]
            self.assertEqual(record["exit_code"], 17)
            self.assertEqual(record["stderr_capture"], "captured")
            self.assertTrue(record["stderr_tail"].endswith("[redacted]\nrunner failed\n"))
            self.assertEqual(len(record["stderr_tail"].encode()), 4096)
            self.assertNotIn(credential, str(record))
            self.assertNotIn(kube.token, str(record))

    def test_native_clients_use_the_scoped_observer_and_kubernetes(self):
        infra = Path(__file__).resolve().parents[1] / "infra" / "product-observation"
        sys.path.insert(0, str(infra))
        try:
            from test_observer import Observer, Server, Source, TRACE, Window
        finally:
            sys.path.remove(str(infra))
        images = json.loads(Path(MANIFEST).read_text())["products"]
        source = Source()
        with Server(("127.0.0.1", 0), Observer(Window(START, START + 900), source, lambda: NOW)) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for product, program in {"opensre": OPENSRE, "holmesgpt": HOLMES}.items():
                    with self.subTest(product=product), TemporaryDirectory() as directory:
                        root = Path(directory)
                        sockets, inputs = root / "sockets", root / "inputs"
                        sockets.mkdir(mode=0o700)
                        inputs.mkdir(mode=0o755)
                        origins = PrivateOrigins(sockets)
                        kube = KubernetesScope(Lane("lane-01"), start=START, end=START + 900,
                                               fetch=FakeKube(), check=lambda: None, clock=lambda: NOW)
                        settings = {
                            "namespace": NS, "start": START, "now": NOW, "raw_trace": TRACE,
                            "toolsets": holmes_native_toolsets(), "program": program,
                        }
                        with origins.open("model", PrivateHandler), native_cli(
                            product, images[product]["image_id"], sockets, inputs, {},
                            kubernetes=kube, observer_port=server.server_address[1],
                        ) as (launch, endpoints):
                            self.assertEqual(endpoints["kubernetes"], "https://127.0.0.1:8086")
                            prefix = "\n".join(f"{key} = {value!r}" for key, value in settings.items())
                            output = launch(("python3", "-c", prefix + CLIENT), None,
                                            time.time() + 25, time.time() + 35, kube.active)
                            self.assertEqual(output, "isolated\n", output)
                        self.assertFalse((inputs / "kubeconfig").exists())
            finally:
                server.shutdown()
                thread.join()
        self.assertTrue(all("lane-02" not in json.dumps(call[2]) for call in source.calls))


if __name__ == "__main__":
    unittest.main()
