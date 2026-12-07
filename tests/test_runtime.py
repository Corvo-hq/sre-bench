import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
import urllib.request
from unittest.mock import Mock, patch

from catalog.loader import load_catalog
from harness.adapters import AgentRequest, Answer, Trigger, make_stub
from harness.analysis import cohen_kappa, holm, paired_t, primary, time_to_event, wilson
from harness.broker import BareGitDrafts, Broker, Patch, ResourcePolicy, SANDBOX_REPO
from harness.cloud_cost import registry_size_bytes
from harness.evidence import EvidenceTools, Snapshot
from harness.gateway import Budget, BudgetLimit, Gateway, HAIKU, SONNET, Reply, Usage
from harness.grader import Gold, export_review, grade, judge
from harness.lanes import FileSnapshots, KubeLifecycle, LIFECYCLE_REQUEST, LIFECYCLE_STATUS, LaneServices
from harness.live import controller, observer, transport, variant_rollout
from harness.live.deploy import IMAGE, manifest
from harness.live.evidence import (Evidence, catalog_cfs_windows, catalog_cpu_frames, catalog_throttled_windows,
                                   checkout_samples, merge_samples)
from harness.live.kafka_quota import KafkaQuotaFault
from harness.live.pilot import fault_orders
from harness.live.probe import CheckoutMetrics, SAMPLE_MINIMUM, window
from harness.live.reset import KAFKA_CLI_TIMEOUT, create_topic, require_generation, topic_offsets
from harness.runner import Case, KillSwitch, RESET_CHECKS, Run, Runner
from harness.schedule import runs
from harness.service import RunService
from harness.storage import Journal
from harness.webhook import ingest
from injector.catalog_cpu import CatalogCPU, CatalogCPUFault
from injector.control import CARD_LABEL, ImageAttestation, Injector, LANE_LABEL, MANAGED_LABEL, Lane, MemoryControl
from injector.verifier import SLOS, Verifier


class CheckoutMetricsTests(unittest.TestCase):
    @patch("harness.live.probe.post")
    def test_otlp_observations_are_cumulative_and_reset_with_generation(self, post):
        metrics = CheckoutMetrics()
        metrics.observe(15, "first", [{"order": "a", "latency": .2}, {"order": None}])
        metrics.observe(30, "first", [{"order": "b", "latency": 1.5}])
        metrics.observe(30, "first", [{"order": "duplicate", "latency": .5}])
        metrics.observe(45, "next", [{"order": "c", "latency": .1}])

        self.assertEqual(post.call_count, 3)
        signal, data = post.call_args_list[1].args
        self.assertEqual(signal, "metrics")
        counters, histogram = data["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        self.assertEqual(counters["name"], "srebench.checkout.requests")
        self.assertEqual(histogram["name"], "srebench.checkout.duration")
        self.assertEqual([row["asInt"] for row in counters["sum"]["dataPoints"]], ["2", "1"])
        point = histogram["histogram"]["dataPoints"][0]
        self.assertEqual(point["startTimeUnixNano"], "15000000000")
        self.assertEqual(point["timeUnixNano"], "45000000000")
        self.assertEqual(point["bucketCounts"], ["0", "0", "1", "0", "0", "0", "1", "0", "0"])
        self.assertAlmostEqual(point["sum"], 1.7)
        _, data = post.call_args.args
        counters = data["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
        self.assertEqual([row["asInt"] for row in counters["sum"]["dataPoints"]], ["1", "0"])


class CloudInventoryTests(unittest.TestCase):
    def test_unmeasured_image_index_keeps_child_manifest_sizes(self):
        images = [
            {"metadata": {"mediaType": "application/vnd.oci.image.index.v1+json", "imageSizeBytes": "None"}},
            {"metadata": {"mediaType": "application/vnd.oci.image.manifest.v1+json", "imageSizeBytes": "4096"}},
            {"metadata": {"mediaType": "application/vnd.oci.image.manifest.v1+json", "imageSizeBytes": "1024"}},
        ]
        self.assertEqual(registry_size_bytes(images), 5120)

    def test_unmeasured_image_manifest_fails_the_sample(self):
        images = [{"metadata": {"mediaType": "application/vnd.oci.image.manifest.v1+json", "imageSizeBytes": "None"}}]
        with self.assertRaisesRegex(ValueError, "invalid Docker image size"):
            registry_size_bytes(images)


class CatalogCPUObservationTests(unittest.TestCase):
    def test_paired_windows_reject_legacy_samples_and_pod_changes(self):
        lines = [
            "K656_OBS_11 pod-a/1 31000 50000 2 100",
            "K656_OBS_11 pod-a/1 43000 50000 5 220",
            "K656_OBS_11 pod-a/1 46000 50000 5 250",
            "K656_OBS_11 pod-a/1 58000 50000 5 370",
        ]
        frames = list(catalog_cpu_frames(lines))
        windows = catalog_cfs_windows(frames + frames, 30, 60)
        self.assertEqual([(row["start"], row["throttled"], row["periods"]) for row in windows],
                         [(30, 3, 120), (45, 0, 120)])
        self.assertEqual(catalog_throttled_windows(lines), {30})
        for invalid in (
            [line.rsplit(" ", 1)[0] for line in lines],
            lines[:2] + [line.replace("pod-a/1", "pod-b/2") for line in lines[2:]],
            lines[:-1] + ["K656_OBS_11 pod-a/1 58000 50000 5 250"],
        ):
            with self.assertRaises(ValueError):
                catalog_cfs_windows(catalog_cpu_frames(invalid), 30, 60)

    def test_same_window_increase_from_one_capped_catalog_process(self):
        self.assertEqual(catalog_throttled_windows([
            "CATALOG_CGROUP_CPU pod-a/1 30200 6000 4",
            "CATALOG_CGROUP_CPU pod-a/1 32200 6000 4",
            "CATALOG_CGROUP_CPU pod-a/1 34200 6000 23",
        ]), {30})

    def test_rejects_cross_window_cross_process_and_uncapped_deltas(self):
        self.assertEqual(catalog_throttled_windows([
            "CATALOG_CGROUP_CPU pod-a/1 44000 6000 4",
            "CATALOG_CGROUP_CPU pod-a/1 46000 6000 24",
            "CATALOG_CGROUP_CPU pod-a/2 48000 6000 25",
            "CATALOG_CGROUP_CPU pod-a/2 50000 15000 28",
            "CATALOG_CGROUP_CPU pod-a/2 52000 0 44",
            "CATALOG_CGROUP_CPU pod-a/2 54000 0 66",
            "CATALOG_CGROUP_CPU pod-a/2 56000 15000 bad-data",
        ]), set())


class ShippingTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_relay_expires_only_after_idle_timeout(self):
        async def echo(reader, writer):
            try:
                while data := await reader.read(1):
                    writer.write(data)
                    await writer.drain()
            finally:
                await transport.close(writer)

        connect = asyncio.open_connection
        async with await asyncio.start_server(echo, "127.0.0.1", 0) as backend:
            port = backend.sockets[0].getsockname()[1]
            async def open_origin(host, unused_port):
                return await connect(host, port)

            with (patch.object(transport, "CONNECTION_IDLE_SECONDS", 0.4),
                  patch.object(transport, "profile", return_value={}),
                  patch.object(transport.asyncio, "open_connection", side_effect=open_origin)):
                async with await asyncio.start_server(
                    lambda rx, tx: transport.handle("127.0.0.1", rx, tx), "127.0.0.1", 0
                ) as proxy:
                    reader, writer = await connect("127.0.0.1", proxy.sockets[0].getsockname()[1])
                    try:
                        for data in (b"a", b"b", b"c", b"d", b"e"):
                            writer.write(data)
                            await writer.drain()
                            self.assertEqual(await asyncio.wait_for(reader.read(1), 0.8), data)
                            await asyncio.sleep(0.12)
                        self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b"")
                    finally:
                        await transport.close(writer)


class LaneLifecycleTests(unittest.TestCase):
    def test_lifecycle_projects_a_dedicated_token_without_deployment_role(self):
        resources = manifest(Lane("lane-01"), [])
        lifecycle = {resource["kind"]: resource for resource in resources
                     if resource["metadata"]["name"] == "sre-bench-lifecycle"}
        self.assertEqual({rule["apiGroups"][0] for rule in lifecycle["Role"]["rules"]}, {""})
        pod = lifecycle["Deployment"]["spec"]["template"]["spec"]
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        projected = volumes["workload-status-identity"]["projected"]["sources"][0]["serviceAccountToken"]
        self.assertEqual(projected["audience"], "sre-bench-observer")
        self.assertEqual(volumes["workload-status-ca"]["configMap"]["name"], "sre-bench-gateway-ca")
        self.assertNotIn("astronomy-db", controller.SERVICES)

    def test_reset_generation_rejects_a_workload_reverted_to_the_base_topic(self):
        lane = Lane("lane-01")
        topic = f"k656-pilot-{'a' * 32}"
        with patch("harness.live.reset.topic_env", side_effect=[("1", 0, topic), ("2", 0, "orders")]):
            with self.assertRaisesRegex(RuntimeError, "checkout no longer uses"):
                require_generation(Mock(), lane, topic)

    def test_rollback_removes_owned_profile_left_by_manual_base_image_restore(self):
        lane = Lane("lane-01")
        workload = "shipping"
        volume = {"name": variant_rollout.VOLUME, "configMap": {"name": controller.CONTROL,
                  "defaultMode": 420, "items": [{"key": "profile.json", "path": "profile.json"}]}}
        mount = {"name": variant_rollout.VOLUME, "mountPath": "/sre-bench", "readOnly": True}
        base_state = "|".join((lane.namespace, "true", "k656", lane.name, "1234", "1",
                               f"{workload} {variant_rollout.READER}", variant_rollout.BASE_IMAGES[workload],
                               json.dumps([volume]), json.dumps([mount]), IMAGE))
        client = Mock()
        client.read.return_value = (None, None)
        with (patch.object(variant_rollout, "command", return_value=base_state) as command,
              patch.object(variant_rollout, "wait_ready") as wait_ready):
            with self.assertRaises(PermissionError):
                variant_rollout.state(client, lane, workload)
            variant_rollout.rollout(client, lane, workload)
        args = command.call_args.args[2]
        operations = json.loads(args[args.index("--patch") + 1])
        self.assertEqual(operations[0], {"op": "test", "path": "/metadata/resourceVersion", "value": "1234"})
        self.assertEqual([operation["path"] for operation in operations if operation["op"] == "remove"], [
            "/spec/template/spec/containers/1", "/spec/template/spec/volumes",
            "/spec/template/spec/containers/0/volumeMounts",
        ])
        wait_ready.assert_called_once_with(client, lane, workload)

    def test_kafka_admin_does_not_inherit_the_broker_heap_or_agent(self):
        client = Mock()
        lane = Lane("lane-01")
        generation = "a" * 32
        topic = f"k656-pilot-{generation}"
        with patch("harness.live.reset.command", return_value="") as command:
            create_topic(client, lane, topic, partition_count=1)
            topic_offsets(client, lane, topic)
            self.assertIsNone(KafkaQuotaFault(client)._rate(lane, f"k656-{generation}-a"))

        self.assertEqual(len(command.call_args_list), 3)
        for call, script in zip(command.call_args_list, (
            "kafka-topics.sh", "kafka-get-offsets.sh", "kafka-configs.sh",
        ), strict=True):
            self.assertEqual(call.args[:2], (client, lane))
            self.assertEqual(call.args[2][:7], ["exec", "deploy/kafka", "--", "env", "-u", "KAFKA_OPTS",
                                                 "KAFKA_HEAP_OPTS=-Xms32m -Xmx96m"])
            self.assertIn(f"/opt/kafka/bin/{script}", call.args[2])
            self.assertEqual(call.kwargs["timeout"], KAFKA_CLI_TIMEOUT)

    def test_stale_pilot_cannot_replace_the_current_lifecycle_request(self):
        client = KubeLifecycle(Path("/tmp/kubeconfig"), "gke_corvo-qa_pilot_sre-bench-k656", writable=True)
        lane = Lane("lane-01")
        deadline = datetime.now(timezone.utc).timestamp() + 30
        client._get = Mock(return_value={"data": {"request.json": json.dumps({"key": "current:reset"})}})
        client._call = Mock()
        self.assertIsNone(client.request(lane, "cleanup", "stale:cleanup", deadline, owner="stale"))
        client._get.assert_called_once_with(lane, LIFECYCLE_REQUEST)
        client._call.assert_not_called()

    def test_lifecycle_retry_ignores_the_expired_attempt_status(self):
        client = KubeLifecycle(Path("/tmp/kubeconfig"), "gke_corvo-qa_pilot_sre-bench-k656", writable=True)
        lane = Lane("lane-01")
        now = datetime.now(timezone.utc).timestamp()
        key = "pilot:cleanup"
        request = {"key": key, "op": "cleanup", "deadline": now - 30}
        expired = {"key": key, "state": "failed", "deadline": request["deadline"], "reason": "deadline"}
        complete = {"key": key, "state": "complete", "op": "cleanup", "generation": None}
        client._get = Mock(side_effect=[{"data": {"request.json": json.dumps(request)}},
                                       {"data": {"status.json": json.dumps(expired)}},
                                       {"data": {"status.json": json.dumps(complete)}}])
        client._call = Mock()
        with patch("harness.lanes.time.sleep"):
            self.assertEqual(client.request(lane, "cleanup", key, now + 30, owner="pilot"), complete)
        self.assertEqual([call.args[1] for call in client._get.call_args_list],
                         [LIFECYCLE_REQUEST, LIFECYCLE_STATUS, LIFECYCLE_STATUS])
        client._call.assert_called_once()

    def test_postgres_rule_check_rejects_false_and_unavailable_observations(self):
        lifecycle = Mock()
        lifecycle.active_generation.return_value = None
        lifecycle.reset.return_value = {"database"}
        lane = Lane("lane-01")
        service = LaneServices(lifecycle, None)
        args = (lane, 1, "steady", "early", "pilot:reset", 30)
        with patch.object(observer, "query", return_value=True) as query:
            self.assertEqual(service.reset(*args), {"database", "pg_hba"})
            query.assert_called_once_with(
                lifecycle, lane, "sql", "SELECT to_json(sre_bench_health.pg_hba_ready());"
            )
        lifecycle.reset.assert_called_once_with(*args)
        lifecycle.reset.reset_mock()
        for result in (False, None, 1, "true"):
            with self.subTest(result=result), patch.object(observer, "query", return_value=result):
                with self.assertRaisesRegex(RuntimeError, "pg_hba"):
                    service.reset(*args)
        lifecycle.reset.assert_not_called()
        with patch.object(observer, "query", side_effect=subprocess.TimeoutExpired("query", 20)):
            with self.assertRaisesRegex(RuntimeError, "could not verify PostgreSQL pg_hba"):
                service.check_database(lane)

    def test_payment_window_distinguishes_absent_evidence_from_empty_receipts(self):
        rows = [{"trace": f"trace-{index}", "order": f"order-{index}", "latency": 0.1, "started": 10}
                for index in range(SAMPLE_MINIMUM)]
        ledger = {row["order"]: {"recorded": 11, "shipping": 1, "items": 1} for row in rows}
        quotes = [(True, 0.05, None)] * SAMPLE_MINIMUM
        observed = window(0, rows, quotes, None, ledger, [], 0)
        self.assertNotIn("payment", observed["measured"])
        self.assertFalse(observed["invariants_ok"])
        observed = window(0, rows, quotes, [], ledger, [], 0)
        self.assertIn("payment", observed["breached"])
        self.assertEqual(observed["counts"]["missing_payment"], SAMPLE_MINIMUM)
        observed = window(0, rows, quotes, [row["trace"] for row in rows], ledger, [], 0)
        self.assertTrue(observed["invariants_ok"])
        self.assertFalse(observed["breached"])

    def test_fault_orders_reject_incomplete_checkout_logs(self):
        first = {"generation": "run", "order": "first"}
        last = {"generation": "run", "order": "last"}
        windows = [{"generation": "run", "start": start, "counts": {"orders": 1}} for start in (0, 15)]
        self.assertEqual(fault_orders({0: [first], 15: [last]}, windows, "run", 10, 20), [first, last])
        with self.assertRaisesRegex(RuntimeError, "window 0"):
            fault_orders({15: [last]}, windows, "run", 10, 20)
        with self.assertRaisesRegex(RuntimeError, "same order ID"):
            fault_orders({0: [first], 15: [first]}, windows, "run", 10, 20)

    def test_fault_orders_reconcile_across_log_reconnects(self):
        first = {"window": 0, "generation": "run", "trace": "first-trace", "order": "first"}
        last = {"window": 15, "generation": "run", "trace": "last-trace", "order": "last"}
        captured = checkout_samples(["CHECKOUT " + json.dumps(first), "CHECKOUT {"], allow_partial=True)
        recent = checkout_samples(["CHECKOUT " + json.dumps(row) for row in (first, last)])
        counts = [{"generation": "run", "start": start, "counts": {"orders": 1}} for start in (0, 15)]
        reported = merge_samples(captured, recent)
        self.assertEqual(fault_orders(reported, counts, "run", 10, 20), [first, last])
        duplicate = {**last, "trace": "other-trace", "order": "first"}
        with self.assertRaisesRegex(RuntimeError, "same order ID"):
            fault_orders(merge_samples(captured, {15: [duplicate]}), counts, "run", 10, 20)

    def test_observer_joins_checkout_samples_after_publisher_logs_rotate(self):
        lane = Lane("lane-02")
        client = Mock()
        client._get.side_effect = lambda *_: {"data": {"evidence.json": "{}"}}
        bridge = Evidence(client, lane, observer=True)
        first = {"window": 120, "generation": "run", "trace": "first-trace", "order": "first"}
        second = {**first, "trace": "second-trace", "order": "second"}
        expired = {**first, "window": 30, "trace": "expired-trace", "order": "expired"}
        orders = {row["order"]: {"recorded": 131, "shipping": 1, "items": 1} for row in (first, second)}
        reads = Mock(side_effect=[{30: [expired], 120: [first]}, {120: [first, second]}, {}, {}])
        receipts = Mock(side_effect=lambda _, __, traces: list(traces))
        ledger = Mock(return_value=orders)
        with (patch("harness.live.evidence.time.time", side_effect=[155, 160, 170, 245]),
              patch.multiple("harness.live.evidence", samples=reads, query=Mock(return_value={}),
                             observer_lock_wait=Mock(return_value=False), declined_payments=Mock(return_value=set()),
                             dependency_signals=Mock(return_value={120: set()}), read_receipts=receipts,
                             ledger=ledger)):
            bridge.publish()
            bridge.publish()
            client._call.assert_not_called()
            bridge.publish()
            bridge.publish()
        client._call.assert_called_once()
        ledger.assert_called_once_with(client, lane, [first, second], observer=True)
        receipts.assert_called_once()
        published = json.loads(client._call.call_args.args[2]["data"]["evidence.json"])
        self.assertEqual(published, {"120": {"orders": orders, "receipts": ["first-trace", "second-trace"],
                                            "signals": [], "payment_failures": 0}})


class Clock:
    def __init__(self, now=10_000):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Fixtures:
    def __init__(self, store, lane, clock, entry):
        self.store = store
        self.lane = lane
        self.clock = clock
        self.entry = entry
        self.history = []
        self.archive = {}
        self.last = clock()
        self.database_checks = []

    def reset(self, lane, seed, traffic, phase, key, deadline):
        self.check_database(lane)
        return RESET_CHECKS

    def check_database(self, lane):
        self.database_checks.append(lane)

    def cleanup(self, lane, key, deadline):
        if self.store.read(lane)[1] is not None:
            raise RuntimeError("Fixture still has active fault")

    def sleep(self, seconds):
        self.clock.sleep(seconds)
        if self.clock() - self.last < 15:
            return
        fault = self.store.read(self.lane)[1]
        spec = self.entry["verifier"]
        self.history.append(dict(
            lane=self.lane.name, start=self.last, end=self.clock(),
            signals=spec["signals"] if fault else [], breached=[spec["slo"]] if fault else [],
            measured=sorted(SLOS), invariants_ok=True,
        ))
        self.last = self.clock()

    def observations(self, lane):
        return self.history

    def capture(self, lane, start, end, deadline):
        record = {"kind": "metrics", "lane": lane.name, "service": "fixture", "stamp": end - 1,
                  "fields": {"value": 2}}
        return Snapshot.build(lane, start, end, [record])

    def persist(self, run_id, snapshot, event):
        self.archive[run_id] = (snapshot, event)


class StubSessions:
    def __init__(self):
        self.tools = None

    def open(self, run, event, tools, deadline, check):
        self.tools = tools
        return AgentRequest(run.id, run.case.id, run.track, event, deadline, "http://127.0.0.1", "fake")

    def close(self, run_id):
        return None


class ToyAgent:
    id = "toy"
    version = "test"

    def __init__(self, sessions):
        self.sessions = sessions

    def run(self, request):
        tools = self.sessions.tools
        data = tools.query("metrics", tools.snapshot.start, tools.snapshot.end)
        return Answer(True, "fixture", "fixture wait", tuple(row["id"] for row in data["rows"]))

    def cancel(self, run_id):
        return None


class FakeUpstream:
    def count(self, payload, timeout, check):
        return 100

    def generate(self, payload, timeout, check):
        response = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps({
            "mechanism": "equivalent", "remediation": "abstain", "citations": [], "reason": "Toy result",
        })}]}
        return Reply("fake-request", payload["model"], Usage(100, 12), json.dumps(response).encode())


class HarnessTests(unittest.TestCase):
    def setUp(self):
        root = os.environ.get("SRE_BENCH_TEST_DIR")
        self.workspace = TemporaryDirectory(dir=root)
        self.addCleanup(self.workspace.cleanup)
        self.root = Path(self.workspace.name)
        self.clock = Clock()
        self.journal = Journal(self.root / "runs.sqlite", self.clock)
        self.kill = KillSwitch(self.root / "stop")
        self.lane = Lane("lane-01")
        self.image = ImageAttestation("example.invalid/fixture@sha256:" + "a" * 64, True, True)

    def test_full_common_lifecycle_retry_and_replay(self):
        store = MemoryControl()
        catalog = load_catalog()
        fixture = Fixtures(store, self.lane, self.clock, catalog["C01"])
        sessions = StubSessions()
        case = Case("toy-case", 1, "Toy symptom", "C01", "peak", 80, image=self.image)
        run = Run("toy-run1", self.lane, "common", case)
        runner = Runner(self.journal, self.kill, Injector(store, catalog), Verifier(fixture), fixture, sessions,
                        clock=self.clock, sleep=fixture.sleep)
        answer = runner.execute(run, ToyAgent(sessions))
        snapshot = sessions.tools.snapshot
        self.assertEqual(fixture.archive[run.id][0].id, snapshot.id)
        events = self.journal.events(run.id)
        phases = [row["payload"]["phase"] for row in events if row["kind"] == "phase_end"]
        self.assertEqual(phases, ["reset", "baseline", "inject", "qualify", "run", "verify", "cleanup"])
        self.assertEqual(runner.execute(run, ToyAgent(sessions)), answer)
        self.assertEqual(self.journal.events(run.id), events)
        with self.assertRaisesRegex(RuntimeError, "already bound"):
            runner.execute(replace(run, case=replace(run.case, id="different")), ToyAgent(sessions))
        result = grade(answer, Gold("fixture", ("fixture wait",), (answer.evidence_ids,)), snapshot, events, self.clock())
        self.assertTrue(result["rca_success"])
        chosen = next(row for row in snapshot.records if row.id == answer.evidence_ids[0])
        fields = json.loads(chosen.content)["fields"]
        gold = Gold.from_rubric({"component": "fixture", "mechanisms": ["fixture wait"],
                                 "evidence_selectors": [[{"kind": chosen.kind, "fields": fields}]]})
        self.assertTrue(grade(answer, gold, snapshot, events, self.clock())["rca_success"])
        self.assertFalse(grade(replace(answer, evidence_ids=()), gold, snapshot, events, self.clock())["rca_success"])
        self.assertFalse(grade(
            replace(answer, evidence_ids=("unknown",)), Gold("fixture"), snapshot, events, self.clock()
        )["citations_valid"])
        service = FileSnapshots(self.root)
        trigger = Trigger("toy-evt", self.lane.name, 10_000, "Toy symptom", None, "fallback")
        service.save(self.root / "snap.json", snapshot, trigger)
        replay = service.load(self.root / "snap.json", self.lane)
        self.assertEqual(runner.execute(replace(run, id="toy-run2"), ToyAgent(sessions), replay), answer)
        self.assertEqual(fixture.database_checks, [self.lane, self.lane])

    def test_kill_cleanup_and_quarantine(self):
        store = MemoryControl()
        catalog = load_catalog()
        fixture = Fixtures(store, self.lane, self.clock, catalog["C01"])
        sessions = StubSessions()
        runner = Runner(self.journal, self.kill, Injector(store, catalog), Verifier(fixture), fixture, sessions,
                        clock=self.clock, sleep=fixture.sleep)
        case = Case("toy-case", 1, "Toy symptom", "C01", "peak", 80, image=self.image)
        run = Run("toy-run", self.lane, "native", case)
        original = fixture.cleanup
        fixture.cleanup = Mock(side_effect=RuntimeError("Fixture disconnected"))
        with self.assertRaises(RuntimeError):
            runner.execute(run, make_stub("opensre"))
        self.assertIsNone(store.read(self.lane)[1])
        with self.assertRaisesRegex(RuntimeError, "quarantined"):
            runner.execute(replace(run, id="next-run"), make_stub("opensre"))
        self.kill.flag.touch()
        fixture.cleanup = original
        runner.recover(run)
        self.assertEqual(self.journal.events(run.id)[-1]["payload"]["state"], "aborted")

    def test_qualification_waits_for_publication_without_accepting_newer_samples(self):
        catalog = load_catalog()
        case = Case("toy-case", 1, "Toy symptom", "K31", "region-a", 35, image=self.image)
        for offset in (270, 285):
            with self.subTest(first_window_offset=offset):
                store = MemoryControl()
                clock = Clock()
                journal = Journal(self.root / f"runs-{offset}.sqlite", clock)
                fixture = Fixtures(store, self.lane, clock, catalog["K31"])
                sessions = StubSessions()
                run = Run(f"toy-run-{offset}", self.lane, "common", case)

                def observed(lane):
                    if store.read(lane)[1] is None:
                        return fixture.history
                    injected_at = next(event["stamp"] for event in journal.events(run.id)
                                       if event["kind"] == "qualify_pg_hba")
                    return [row for row in fixture.history if row["end"] + 42 <= clock()
                            and (not row["breached"] or row["start"] >= injected_at + offset)]

                runner = Runner(journal, self.kill, Injector(store, catalog), Verifier(fixture), fixture,
                                sessions, clock=clock, sleep=fixture.sleep)
                with patch.object(fixture, "observations", side_effect=observed):
                    if offset == 270:
                        runner.execute(run, ToyAgent(sessions))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "consecutive mechanism and SLO breach"):
                            runner.execute(run, ToyAgent(sessions))

                events = {event["kind"]: event for event in journal.events(run.id)}
                window = events["qualification_window"]["payload"]
                if offset == 270:
                    self.assertEqual(events["breach"]["payload"]["stamp"], window["window_end"] - 30)
                    self.assertGreater(events["breach"]["stamp"], window["window_end"])
                else:
                    self.assertNotIn("breach", events)
                self.assertIsNone(store.read(self.lane)[1])

    def test_tool_server_restricts_purpose_scope_and_revokes_grants(self):
        budget = Budget(self.journal)
        budget.update_cloud(1, 10)
        gateway = Gateway(budget, FakeUpstream(), self.clock)
        run = Run("toy-run", self.lane, "common", Case("toy-case", 1, "Toy symptom"))
        event = Trigger("toy-evt", self.lane.name, self.clock(), "Toy symptom", None, "fallback")
        tools = EvidenceTools(run.id, Snapshot.build(self.lane, self.clock() - 10, self.clock(), []),
                              self.journal, lambda: None)
        service = RunService(gateway, self.journal, self.kill, {self.lane}, "a" * 40)
        with service.listen() as url:
            session = service.open(run, event, tools, self.clock() + 15, lambda: None)
            payload = {"model": SONNET, "max_tokens": 20, "messages": [{"role": "user", "content": "test"}]}
            request = urllib.request.Request(url + "/v1/messages", data=json.dumps(payload).encode(),
                                             headers={"x-api-key": session.gateway_token})
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers["request-id"], "fake-request")
            mcp = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            listing = service.dispatch("/mcp", session.evidence_token, mcp)
            self.assertEqual(len(listing["result"]["tools"]), 5)
            with self.assertRaises(PermissionError):
                service.dispatch("/actions", session.gateway_token, {})
            service.close(run.id)
            with self.assertRaises(PermissionError):
                service.dispatch("/v1/messages", session.gateway_token, payload)
        usage = [event for event in self.journal.events(run.id) if event["kind"] == "model_receipt"]
        self.assertEqual(usage[0]["payload"]["usd_micro"], 480)

    def test_atomic_budget_and_stale_cloud(self):
        budget = Budget(self.journal, cap=100_000, input_limit=500, output_limit=100)
        budget.update_cloud(70_000, 16_000)
        results = []

        def attempt():
            try:
                results.append(budget.reserve("toy-run", SONNET, 300, 60))
            except BudgetLimit:
                results.append(None)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(result is not None for result in results), 1)
        thresholds = [e["payload"]["percent"] for e in self.journal.events("") if e["kind"] == "budget_threshold"]
        self.assertEqual(thresholds, [70, 85])
        self.clock.sleep(901)
        with self.assertRaisesRegex(BudgetLimit, "stale"):
            budget.preflight()
        budget.update_cloud(100_000, 0)
        with self.assertRaises(BudgetLimit):
            budget.preflight()

    def test_webhook_dedup_and_judge_schema(self):
        stamp = datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat()
        alert = {"alerts": [{
            "status": "firing", "labels": {"srebench_lane": self.lane.name, "slo": "checkout_latency"},
            "annotations": {"summary": "Slow checkout"}, "startsAt": stamp, "fingerprint": "toy",
        }]}
        self.assertEqual(len(ingest(self.journal, {"received_at": stamp, "payload": alert}, {self.lane})), 1)
        self.assertEqual(ingest(self.journal, alert, {self.lane}), [])
        self.assertEqual(self.journal.events("")[0]["payload"]["received_at"], self.clock())
        budget = Budget(self.journal)
        budget.update_cloud(100, 10)
        verdict = judge(Gateway(budget, FakeUpstream(), self.clock), "judge-1", "toy-case", Answer(True),
                        Gold("fixture"), [], self.clock() + 5, lambda: None)
        self.assertEqual(verdict["mechanism"], "equivalent")
        self.assertEqual(verdict["remediation"], "abstain")

    def test_broker_validates_before_writes_and_never_counts_local_git_as_pr(self):
        repo = self.root / "sandbox.git"
        work = self.root / "work"
        previous = b"replicaCount: 1\n"
        updated = b"replicaCount: 2\n"
        path = f"lanes/{self.lane.name}/values.yaml"
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
        (work / path).parent.mkdir(parents=True)
        (work / path).write_bytes(previous)
        subprocess.run(["git", "-C", str(work), "add", path], check=True)
        subprocess.run(["git", "-C", str(work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "fixture"], check=True)
        subprocess.run(["git", "-C", str(work), "push", "-q", str(repo), "main"], check=True)
        drafts = BareGitDrafts(repo, {"toy": Patch(path, previous, updated)})
        backend = Mock()
        labels = {LANE_LABEL: self.lane.name, MANAGED_LABEL: "true", CARD_LABEL: "k656"}
        deployment = {"metadata": {"namespace": self.lane.namespace, "name": "cart", "resourceVersion": "12",
                                   "labels": labels}, "spec": {"replicas": 1}}
        backend.read.return_value = deployment
        backend.replace.return_value = {"metadata": {"resourceVersion": "13"}}
        broker = Broker("toy-run", self.lane, "native", [ResourcePolicy("deployment", "cart", {"replicas": (2,)})],
                        drafts, backend, self.journal, lambda: None, patch_ids={"toy"})
        restore = {"op": "restore", "namespace": self.lane.namespace, "kind": "deployment", "name": "cart",
                   "field": "replicas", "value": 90, "resource_version": "12"}
        with self.assertRaises(PermissionError):
            broker.execute(restore)
        backend.replace.assert_not_called()
        self.assertEqual(broker.execute(restore | {"value": 2})["after_version"], "13")
        patch = broker.execute({"op": "draft_pr", "repository": SANDBOX_REPO, "patch_id": "toy"})
        self.assertIsNone(patch["draft_pr"])
        self.assertEqual(broker.execute({"op": "draft_pr", "repository": SANDBOX_REPO, "patch_id": "toy"})["commit"],
                         patch["commit"])
        with self.assertRaises(PermissionError):
            broker.execute(restore | {"value": 2})
        self.assertEqual(subprocess.check_output(["git", "--git-dir", str(repo), "show", f"main:{path}"]), previous)

    def test_cpu_runtime_restores_exact_prior_value(self):
        client = Mock(dry_run=False)
        state = CatalogCPU("uid", "100", 1, "50m", "500m", True, 0)
        client.read.side_effect = (state, replace(state, revision="101", cpu_limit="200m"))
        fault = CatalogCPUFault(client, self.journal)
        store = MemoryControl()
        catalog = load_catalog()
        injector = Injector(store, catalog, {"catalog-cpu-cap": fault})
        injector.inject(self.lane, "cpu-test", "R06", "browse-peak", 200)
        with self.assertRaisesRegex(RuntimeError, "driver is required"):
            Injector(store, catalog).restore(self.lane, "cpu-test")
        injector.restore(self.lane, "cpu-test")
        injector.restore(self.lane, "cpu-test")
        self.assertIsNone(store.read(self.lane)[1])
        self.assertEqual([call.args[-1] for call in client.change.call_args_list], ["200m", "500m"])

    def test_analysis_and_blind_review_on_synthetic_data(self):
        self.assertAlmostEqual(wilson(0, 24)[1], 0.13798, places=4)
        self.assertEqual(holm([0.01, 0.04, 0.02]), [0.03, 0.04, 0.04])
        self.assertAlmostEqual(paired_t([0.0, 0.5, 1.0])["p"], 0.2254033, places=6)
        self.assertEqual(cohen_kappa([("yes", "yes"), ("no", "no")]), 1)
        self.assertEqual(time_to_event([(2, True), (10, False)], 10)["restricted_mean_seconds"], 6)
        data = [
            {"case_id": f"toy-{mechanism}", "mechanism": mechanism, "product": name, "track": "common",
             "repeat": "1", "rca_success": str(int(i % 2 == slot % 2))}
            for i, mechanism in enumerate(("a", "b", "c", "d", "e"))
            for slot, name in enumerate(("one", "two", "three", "four"))
        ]
        report = primary(data, draws=100)
        self.assertEqual(len(report["comparisons"]), 6)
        self.assertEqual(report["paired_cases"], 5)
        output = io.StringIO()
        self.assertEqual(export_review([
            {"submission_id": f"s{i}", "product": row["product"], "track": "common", "category": "toy", "answer": "=A1"}
            for i, row in enumerate(data)
        ], output, 8, seed=1), 8)
        self.assertNotIn("product", output.getvalue().splitlines()[0])
        self.assertIn("'=A1", output.getvalue())
        schedule = list(runs([
            {"id": "toy-1", "fault_id": "C01", "category": "configuration", "difficulty": "medium", "condition": "peak"},
            {"id": "toy-2", "fault_id": None, "category": "healthy", "difficulty": "control", "condition": "review"},
        ], [self.lane, Lane("lane-02")], seed=1))
        self.assertEqual(len(schedule), 21)
