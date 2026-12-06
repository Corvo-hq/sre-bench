from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from demo_products import adapters
from demo_products.__main__ import telemetry_key
from demo_products.coordinator import OUTPUT_TOKENS, analyze, model_service
from demo_products.isolated import ContainerLauncher, product_pod
from demo_products.process import child
from demo_products.results import PRODUCTS, Results
from demo_products.versions import installed
from harness.gateway import Budget, Gateway, Reply, SONNET, Usage
from harness.runner import KillSwitch
from harness.storage import Journal

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
RUN = "a" * 32
TRACE = "6546560abbaabbaa6535000000000001"
SPAN = "b" * 16
ANSWER = "Checkout latency exceeded its objective in the sample."


class Upstream:
    def __init__(self):
        self.lock = Lock()
        self.counted = []
        self.generated = []

    def count(self, payload, timeout, check):
        check()
        with self.lock:
            self.counted.append(payload)
        return 42

    def generate(self, payload, timeout, check):
        check()
        with self.lock:
            self.generated.append(payload)
        model = payload["model"]
        ident = "msg_" + uuid4().hex
        block = {"type": "text", "text": ANSWER}
        usage = {"input_tokens": 42, "output_tokens": 10,
                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        message = {"id": ident, "type": "message", "role": "assistant", "model": model,
                   "content": [block], "stop_reason": "end_turn", "stop_sequence": None, "usage": usage}
        streaming = payload.get("stream") is True
        if streaming:
            events = [
                {"type": "message_start", "message": message | {"content": [], "stop_reason": None,
                                                               "usage": usage | {"output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": block | {"text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": ANSWER}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                 "usage": {"output_tokens": 10}},
                {"type": "message_stop"},
            ]
            content = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events)
        else:
            content = json.dumps(message)
        return Reply(ident, model, Usage(42, 10), content.encode(), streaming)

class Reader:
    def __init__(self):
        self.queries = []

    def traces(self, snapshot, *, trace_id=None, limit=40):
        assert trace_id in (None, TRACE)
        self.queries.append((snapshot, trace_id, limit))
        return [{"trace_id": TRACE, "span_id": SPAN, "service": "checkout", "operation": "POST /checkout",
                 "duration_nano": 500_000_000, "has_error": True, "time_ms": 105_000}]


class FixtureLauncher:
    def __init__(self, *options):
        self.options = options

    def validate(self, product):
        assert product in PRODUCTS

    @contextmanager
    def launch(self, product, deadline):
        with child([sys.executable, str(FIXTURES / "demo_product_worker.py"), str(ROOT), product, *self.options],
                   ROOT, os.environ.copy()) as stream:
            yield stream, "fixture"


class ProductAdapterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.journal = Journal(self.root / "journal")
        self.budget = Budget(self.journal)
        self.budget.update_cloud(0, 0)
        self.upstream = Upstream()
        self.gateway = Gateway(self.budget, self.upstream, time.time)
        self.kill = KillSwitch(self.root / "stop")
        self.reader = Reader()
        self.snapshot = {"lane": "lane-02", "start": 105, "end": 135, "windows": []}
        self.results = Results(self.root / "results")

    def audit(self):
        with sqlite3.connect(self.root / "journal") as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM events WHERE run_id=? AND kind='demo_product_runtime'", (RUN,))]

    def verify_adapters(self, launcher):
        results = analyze(RUN, self.snapshot, launcher, self.reader, self.results, self.gateway, self.journal, self.kill)
        self.assertEqual([(r["status"], r["summary"]) for r in results], [("completed", ANSWER)] * 4)
        self.assertEqual(sorted(call["max_tokens"] for call in self.upstream.generated), [650, 1000, 1000, 1000])
        self.assertEqual(len(self.upstream.counted), 7)
        for call in self.upstream.counted + self.upstream.generated:
            self.assertEqual(call["model"], SONNET)
            self.assertLessEqual(call["max_tokens"], OUTPUT_TOKENS)
            self.assertNotIn("tools", call)
            self.assertNotIn("metadata", call)
            prompt = json.dumps(call["messages"])
            self.assertNotIn(TRACE, prompt)
            self.assertNotIn(SPAN, prompt)
            self.assertIn("POST /checkout", prompt)
        self.assertEqual(self.reader.queries.count((self.snapshot, TRACE, 40)), 1)
        audit = self.audit()
        self.assertEqual({event["product_id"] for event in audit}, set(PRODUCTS))
        for event in audit:
            self.assertEqual(event["model"], SONNET)
            self.assertRegex(event["prompt_sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(event["identity"]["product"], event["product_id"])

    def test_four_products_through_gateway(self):
        self.verify_adapters(FixtureLauncher())

    def test_rejects_wrong_version_and_mcp_tool_without_readonly_hint(self):
        for product, problem in (("opensre", "wrong-version"), ("signoz-agent", "non-read-only")):
            results = analyze(RUN, self.snapshot, FixtureLauncher(problem), self.reader, self.results,
                              self.gateway, self.journal, self.kill, (product,))
            self.assertEqual(next(row for row in results if row["product_id"] == product)["status"], "failed")
        self.assertEqual([event["product_id"] for event in self.audit()], ["signoz-agent"])
        self.assertFalse(self.upstream.generated)

    def test_model_dispatch_filters_payload_defaults_and_caps_tokens(self):
        service = model_service(self.gateway, self.journal, self.kill)
        with service.listen():
            run = SimpleNamespace(id=RUN, case=SimpleNamespace(id="demo"), track="common")
            grant = service.open(run, None, None, time.time() + 10, self.kill.check)
            body = {"model": SONNET, "messages": [{"role": "user", "content": "test"}],
                    "system": "diagnose", "stream": False, "tools": [None], "temperature": 2, "tool_choice": "auto"}
            for requested, expected in (({}, OUTPUT_TOKENS), ({"max_tokens": 9000}, OUTPUT_TOKENS),
                                        ({"max_tokens": 7}, 7)):
                result = service.dispatch("/v1/messages/count_tokens?beta=true", grant.gateway_token, body | requested)
                self.assertEqual(result, {"input_tokens": 42})
                self.assertEqual(self.upstream.counted[-1], {k: body[k] for k in ("model", "messages", "system", "stream")}
                                 | {"max_tokens": expected})
            for invalid in (None, False, 0, "12"):
                with self.assertRaises(ValueError):
                    service.dispatch("/v1/messages", grant.gateway_token, body | {"max_tokens": invalid})
            with self.assertRaises(PermissionError):
                service.dispatch("/v1/messages", "not-the-capability", body)

    def test_telemetry_credential_reads_only_configured_file_or_named_secret(self):
        key_file = self.root / "fixture-key"
        key_file.write_text("test-value\n")
        args = SimpleNamespace(telemetry_key_file=key_file, kubeconfig="fixture-config", context="fixture-context")
        with patch("demo_products.__main__.subprocess.run") as command:
            self.assertEqual(telemetry_key(args), "test-value")
            command.assert_not_called()
            args.telemetry_key_file = None
            command.return_value = SimpleNamespace(returncode=0, stdout=b"dGVzdC12YWx1ZQ==")
            self.assertEqual(telemetry_key(args), "test-value")
            self.assertEqual(command.call_args.args[0][-7:], [
                "-n", "sre-bench-product-query", "get", "secret", "sre-bench-product-query", "-o",
                "jsonpath={.data.api-key}",
            ])
            command.return_value = SimpleNamespace(returncode=1, stdout=b"")
            with self.assertRaises(RuntimeError):
                telemetry_key(args)

    def test_startup_fingerprints_installed_artifact(self):
        from demo_products.versions import build_identity
        git = self.root / "source"
        git.mkdir()
        product = self.root / "product"
        interpreter = product / "venv" / "bin" / "python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("fixture")
        entry = product / "venv" / "bin" / "opensre"
        entry.write_text("fixture cli")
        with patch("demo_products.versions.output",
                   side_effect=["214e4a4c6d4756092687378dd41b7841398bf0ad", "0.1", "0.1", "0.1"]):
            identity = build_identity("opensre", git, product)
            (product / "identity.json").write_text(json.dumps(identity))
            self.assertEqual(installed(product), (identity, [str(entry)]))
            entry.write_text("modified cli")
            with self.assertRaises(ValueError):
                installed(product)

    def test_kubernetes_uses_disposable_product_pod_with_no_trusted_mounts(self):
        pod = product_pod("product-fixture", "opensre", "registry.invalid/opensre@sha256:" + "0" * 64)
        spec = pod["spec"]
        self.assertEqual(spec["runtimeClassName"], "sre-bench-loopback")
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertFalse(spec["enableServiceLinks"])
        self.assertEqual(spec["securityContext"]["runAsUser"], 65532)
        self.assertEqual([volume["name"] for volume in spec["volumes"]], ["scratch"])
        self.assertEqual(len(spec["containers"]), 1)
        self.assertEqual(spec["containers"][0]["volumeMounts"], [{"name": "scratch", "mountPath": "/tmp"}])
        self.assertTrue(spec["containers"][0]["securityContext"]["readOnlyRootFilesystem"])

    @unittest.skipUnless(os.environ.get("SRE_BENCH_TEST_PRODUCT_IMAGES"), "Pinned image smoke is opt-in")
    def test_pinned_product_images_with_fake_upstream(self):
        manifest = json.loads(Path(os.environ["SRE_BENCH_TEST_PRODUCT_IMAGES"]).read_text())
        self.assertEqual(set(manifest), set(PRODUCTS))
        kubeconfig = os.environ.get("SRE_BENCH_TEST_PRODUCT_KUBECONFIG")
        context = os.environ.get("SRE_BENCH_TEST_PRODUCT_CONTEXT")
        self.assertEqual(bool(kubeconfig), bool(context), "Supply both Kubernetes test settings")
        launcher = ContainerLauncher(manifest, kubeconfig, context)
        if launcher.kubernetes:
            identity = json.loads(launcher.call(["auth", "whoami", "-o", "json"]))["status"]["userInfo"]["username"]
            self.assertEqual(identity, "system:serviceaccount:sre-bench-product-runner:sre-bench-product-coordinator")
        rows = analyze(RUN, self.snapshot, launcher, self.reader, self.results,
                       self.gateway, self.journal, self.kill)
        self.assertEqual([(row["status"], row["summary"]) for row in rows], [("completed", ANSWER)] * 4)
        audit = self.audit()
        self.assertEqual({event["product_id"] for event in audit}, set(PRODUCTS))
        for event in audit:
            self.assertEqual(event["image"], manifest[event["product_id"]])
            self.assertEqual(event["identity"]["product"], event["product_id"])
            self.assertEqual(event["model"], SONNET)
            self.assertEqual(event["prompt_sha256"], sha256(adapters.QUESTION.encode()).hexdigest())
        self.assertGreaterEqual(len(self.upstream.generated), 4)
        for call in self.upstream.generated:
            self.assertEqual(call["model"], SONNET)
            self.assertLessEqual(call["max_tokens"], OUTPUT_TOKENS)
            self.assertNotIn("tools", call)
            prompt = json.dumps(call["messages"])
            self.assertNotIn(TRACE, prompt)
            self.assertNotIn(SPAN, prompt)

    @unittest.skipUnless(os.environ.get("SRE_BENCH_DOCKER_ISOLATION_TEST") == "1", "Docker isolation test is opt-in")
    def test_four_products_in_disposable_containers(self):
        context = self.root / "context"
        context.mkdir()
        shutil.copytree(ROOT / "demo_products", context / "demo_products", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(FIXTURES / "demo_product_worker.py", context)
        shutil.copy(FIXTURES / "demo_product.py", context)
        (context / "Dockerfile").write_text("FROM python:3.13.9-slim-bookworm\nCOPY . /opt/runner\n")
        iid = self.root / "image-id"
        subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", "build", "--iidfile", iid, context],
                       capture_output=True, check=True, timeout=120)
        image = iid.read_text().strip()
        self.addCleanup(subprocess.run, ["docker", "--host", "unix:///var/run/docker.sock", "image", "rm", image],
                        capture_output=True, timeout=30)
        paths = []
        for name in ("key", "kubeconfig", "journal", "holdout"):
            path = self.root / f"coordinator-{name}"
            path.write_text("fixture sentinel")
            paths.append(str(path))
        with socket.socket() as unrelated:
            unrelated.bind(("127.0.0.1", 0))
            unrelated.listen()
            class DockerFixtures(ContainerLauncher):
                def command(self, name, product, digest):
                    command = super().command(name, product, digest)
                    return [*command[:command.index(digest) + 1], "python3", "-I",
                            "/opt/runner/demo_product_worker.py", "/opt/runner", product]

            from demo_products.coordinator import environment

            def fixture_env(home, path):
                probe = {"paths": paths, "host_port": unrelated.getsockname()[1]}
                return environment(home, path) | {"FIXTURE_ISOLATION": json.dumps(probe)}

            with patch("demo_products.coordinator.environment", fixture_env):
                self.verify_adapters(DockerFixtures({product: image for product in PRODUCTS}))


if __name__ == "__main__":
    unittest.main()
