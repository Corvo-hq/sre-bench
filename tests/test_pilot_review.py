from argparse import ArgumentTypeError
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from harness.evidence import Snapshot
from harness.live.coordination import file_lock, writer
from harness.live.lane_lease import LaneLease, LeaseBusy
from harness.live.pilot import verify_cleanup
from harness.live import agent_isolation, evidence, pilot_queue, pilot_recovery, report
from harness.runner import Case, Run, Runner
from harness.storage import Journal
from injector.control import KubeConfigMaps, Lane, MemoryControl, attest_baseline
from injector.profile import profile_code
from injector.verifier import Verifier
from test_injector import Observations
from test_lane_lease import LeaseAPI, UID


class ReviewedPilotTests(unittest.TestCase):
    def setUp(self):
        self.lane = Lane("lane-01")
        self.stages = {kind: {} for kind in report.REQUIRED_STAGES | report.CURRENT_STAGES}
        self.stages["pilot_lease_acquired"] = {"workflow": "observed-v3", "repeat": 2}
        self.stages["reset"] = {"checks": sorted(report.CURRENT_RESET)}
        self.stages["fault_orders_reconciled"] = {"missing_or_duplicate": 0}
        self.stages["pilot_observations"] = {"windows": [{}]}
        for event in ("post_cleanup_health", "cleanup", "pilot_lease_released", "pilot_observations"):
            self.stages.setdefault(event, {})["source"] = "pilot-runner"

    def test_report_counts_each_attempt_and_preserves_qualification_failure(self):
        failed = (self.stages | {"failed": {"failed_stage": "qualify"}, "pilot_recovered": {}})
        failed.pop("qualified")
        rows = [("a", self.lane.name, failed), ("b", self.lane.name, self.stages)]
        totals = report.counts(rows)
        self.assertEqual((totals["passed"], totals["qualified"], totals["attempted"]), (1, 1, 2))
        output = StringIO()
        output.writelines(report.repeat_summary({"R06": rows}))
        self.assertIn("2 筆嘗試", output.getvalue())
        self.assertFalse(report.passed(failed))

    def test_outcome_uses_release_and_primary_failure(self):
        sql_timeout = {"seq": 20, "reason": "Lane observer sql query failed"}
        unavailable = {"seq": 10, "reason": "Lease request failed"}
        for reason in ("Pilot interrupted", "Lane lifecycle controller did not report completion", "Unknown failure"):
            with self.subTest(reason=reason):
                failed = self.stages | {"failed": {"seq": 10, "reason": reason}, "cleanup_error": sql_timeout}
                self.assertEqual(report.outcome(failed), "verification")
        failed = self.stages | {"failed": unavailable, "cleanup_error": sql_timeout}
        self.assertEqual(report.outcome(failed), "harness")
        self.assertEqual(report.outcome(failed | {"qualification_timeout": {}}), "verification")
        del failed["pilot_lease_released"]
        self.assertEqual(report.outcome(failed), "unfinished")

    def test_cohort_pass_requires_ordered_rounds_from_one_workflow_and_plan(self):
        def attempt(number, *, campaign="january", version="observed-v3", ok=True):
            stages = self.stages | {"pilot_lease_acquired": {"workflow": version,
                                                            "repeat": number, "campaign": campaign}}
            if not ok:
                stages = stages | {"failed": {"reason": "Pilot interrupted"}}
            return str(number), self.lane.name, stages

        def qualification(rows):
            return list(report.cohort_qualification({"R06": rows}, {"R06": {"pilot": True}}))

        rows = [attempt(1), attempt(2, ok=False), attempt(3)]
        self.assertTrue(qualification(rows)[0]["qualified"])
        self.assertFalse(qualification(rows + [attempt(2)])[0]["qualified"])
        self.assertFalse(qualification(rows[::-1])[0]["qualified"])
        self.assertFalse(qualification([attempt(i, campaign=None) for i in (1, 2, 3)])[0]["qualified"])
        mixed = [*rows[:2], attempt(3, version="legacy")]
        self.assertEqual([item["qualified"] for item in qualification(mixed)], [False, False])
        label = "\n".join(report.repeat_summary({"R06": [attempt(1), attempt(1, version="legacy")]}))
        self.assertIn("observed-v3 · january · 第 1 輪共有 1", label)
        self.assertIn("observed-v2 · january · 第 1 輪共有 1", label)

    def test_queue_passes_campaign_and_validates_the_entire_plan_first(self):
        with TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            args = SimpleNamespace(plan=plan, lane=self.lane, kubeconfig=Path("/fixture"),
                                   context="unused", lease_uid="test", journal=Path("/journal"))
            slot = {"fault": "R06", "condition": "steady", "intensity": 50, "repeat": 1}
            with patch.object(pilot_queue.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
                plan.write_text(json.dumps([slot | {"campaign": "a"}, slot | {"campaign": "b"}]))
                self.assertEqual(pilot_queue.queue(args), 0)
                self.assertEqual([call.args[0][-2:] for call in run.call_args_list],
                                 [["--campaign", "a"], ["--campaign", "b"]])
                run.reset_mock()
                plan.write_text(json.dumps([slot | {"campaign": "a"}, slot | {"campaign": "../b"}]))
                with self.assertRaisesRegex(ArgumentTypeError, "cohort name"):
                    pilot_queue.queue(args)
                run.assert_not_called()

    def test_lane_control_can_publish_opaque_codes_and_recover_legacy_or_opaque(self):
        active = {"run_id": "run", "profile": "catalog-cpu-cap", "intensity": 50}
        with patch.dict("os.environ", {"SRE_BENCH_PROFILE_FORMAT": "opaque-v1"}):
            client = KubeConfigMaps(Path("/unused"), "gke_corvo-qa_zone_sre-bench-k656", writable=True)
        obj = {"metadata": {"resourceVersion": "7"}, "data": {"profile.json": json.dumps(active)}}
        with patch.object(client, "_get", return_value=obj), patch.object(client, "_call"):
            self.assertEqual(client.read(self.lane), ("7", active))
            client.replace(self.lane, "7", active)
            self.assertEqual(json.loads(obj["data"]["profile.json"])["profile"], profile_code("catalog-cpu-cap"))
            self.assertEqual(client.read(self.lane), ("7", active))
            client.replace(self.lane, "7", None)
            self.assertEqual(client.read(self.lane), ("7", None))

    def test_observer_consumes_both_marker_formats(self):
        rows = evidence.proxy_events("test", 'QUOTE_RESET {"trace":"old"}\nK656_OBS_16 {"trace":"new"}',
                                     {"QUOTE_RESET"})
        self.assertEqual(list(rows), [("QUOTE_RESET", {"trace": "old"}), ("QUOTE_RESET", {"trace": "new"})])
        self.assertEqual(list(evidence.catalog_cpu_samples(["K656_OBS_11 pod 100 2 7"])), [("pod", 100, 2, 7)])

    def test_s07_checks_named_subresources_and_fails_on_indeterminate_authorization(self):
        denied = {"status": {"allowed": False}}
        queried = []
        def respond(_, args, body=None, *, decode=True):
            if args[0] == "auth":
                return {"status": {"userInfo": {"username": "agent"}}}
            if args[0] == "get":
                if args[1] == "--raw":
                    return {"items": []}
                return "pod/current-name\n" if args[1] == "pods" else ""
            attributes = body["spec"]["resourceAttributes"]
            queried.append(attributes)
            if attributes.get("name") == "current-name" and attributes.get("subresource") == "log":
                return {"status": {"allowed": False, "evaluationError": "approver unavailable"}}
            return denied

        with patch.object(agent_isolation, "request", side_effect=respond):
            with self.assertRaisesRegex(PermissionError, "current-name"):
                agent_isolation.check_permissions(None, None, self.lane, "agent")
        self.assertTrue(any(item.get("subresource") == "log" for item in queried))

    def test_s07_checks_both_event_apis_and_cluster_scoped_nodes(self):
        node = {"resource": "nodes", "group": ""}
        core_events = {"resource": "events", "group": "", "namespace": self.lane.namespace}
        grouped_events = core_events | {"group": "events.k8s.io"}
        required = (
            node | {"verb": "list"},
            node | {"verb": "get"},
            node | {"verb": "get", "name": "bench-node"},
            node | {"verb": "get", "name": "bench-node", "subresource": "proxy"},
            core_events | {"verb": "watch"},
            core_events | {"verb": "get", "name": "core-event"},
            grouped_events | {"verb": "list"},
            grouped_events | {"verb": "get", "name": "grouped-event"},
        )
        event_paths = {
            f"/api/v1/namespaces/{self.lane.namespace}/events": "core-event",
            f"/apis/events.k8s.io/v1/namespaces/{self.lane.namespace}/events": "grouped-event",
        }

        for grant in required:
            def respond(_, args, body=None, *, decode=True):
                if args[0] == "auth":
                    return {"status": {"userInfo": {"username": "agent"}}}
                if args[:2] == ["get", "--raw"]:
                    return {"items": [{"metadata": {"name": event_paths[args[2]]}}]}
                if args[0] == "get":
                    return "node/bench-node\n" if args[1] == "nodes" else ""
                return {"status": {"allowed": body["spec"]["resourceAttributes"] == grant}}

            with self.subTest(grant=grant), patch.object(agent_isolation, "request", side_effect=respond):
                with self.assertRaisesRegex(PermissionError, "Agent isolation not established"):
                    agent_isolation.check_permissions(None, None, self.lane, "agent")

    def test_operator_events_cannot_validate_observed_v3_cleanup(self):
        self.assertTrue(report.passed(self.stages | {"pilot_operator_note": {"text": "failed"}}))
        self.assertFalse(report.passed(self.stages | {"post_cleanup_health": {"source": "operator"}}))
        self.assertFalse(report.passed(self.stages | {"pilot_recovered": {"source": "pilot-recovery"}}))

    def test_pilot_recovery_checks_the_recorded_lane_before_contacting_kubernetes(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "journal.sqlite")
            run = "d" * 32
            journal.append(run, "cluster_lease_intent", lane=self.lane.name)
            args = SimpleNamespace(journal=journal.path, run=run, lane=Lane("lane-02"))
            with patch.object(pilot_recovery, "lease_for") as make_lease:
                with self.assertRaisesRegex(ValueError, "does not match"):
                    pilot_recovery.recover(args)
                make_lease.assert_not_called()

    def test_pilot_recovery_replays_a_recorded_release_without_rewriting_the_lane(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "journal.sqlite")
            run = "d" * 32
            journal.append(run, "cluster_lease_intent", lane=self.lane.name)
            args = SimpleNamespace(journal=journal.path, run=run, lane=self.lane)
            with (patch.object(pilot_recovery, "lease_for"),
                  patch.object(pilot_recovery, "released_after_cleanup", return_value=True),
                  patch.object(pilot_recovery, "clients") as clients):
                pilot_recovery.recover(args)
                pilot_recovery.recover(args)
                clients.assert_not_called()
            releases = [row["payload"] for row in journal.events(run) if row["kind"] == "pilot_lease_released"]
            self.assertEqual(releases, [{"source": "pilot-recovery", "lane": self.lane.name}])

    def test_pilot_recovery_cannot_take_over_a_live_local_writer(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "journal.sqlite")
            run = "d" * 32
            journal.append(run, "cluster_lease_intent", lane=self.lane.name)
            args = SimpleNamespace(journal=journal.path, run=run, lane=self.lane)
            with (file_lock(journal.path.parent / f"{self.lane.name}.lock"),
                  patch.object(pilot_recovery, "lease_for"),
                  patch.object(pilot_recovery, "writer") as acquire):
                with self.assertRaises(LeaseBusy):
                    pilot_recovery.recover(args)
                acquire.assert_not_called()

    def test_formal_recovery_after_claim_before_sqlite_registration(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "journal.sqlite")
            run = Run("d" * 32, self.lane, "oracle", Case("case", 1, "symptom"))
            lease = LaneLease(self.lane, UID, LeaseAPI().request)
            controls = Mock(store=MemoryControl())
            ports = Mock()
            runner = Runner(journal, Mock(), controls, Mock(), ports, Mock(), lease_for_lane=lambda lane: lease)
            with writer(lease, journal, run.id, "formal", identity=runner._identity(run)):
                self.assertEqual(lease.get_status().state, "busy")
            with self.assertRaisesRegex(RuntimeError, "Confirm prior writer"):
                runner.recover(run)
            runner.recover(run, previous_writer_stopped=True)
            runner.recover(run, previous_writer_stopped=True)
            self.assertEqual(lease.get_status().state, "idle")
            self.assertEqual(ports.mock_calls, [])
            controls.restore.assert_not_called()

    def test_smoke_binds_all_digests_and_a_full_baseline(self):
        images = {"checkout": "registry.invalid/runtime/c1@sha256:" + "a" * 64,
                  "shipping": "registry.invalid/runtime/c2@sha256:" + "b" * 64}
        event = {"start": 10, "confirmed_at": 610, "variant_images": images}
        self.assertEqual({key: value.image for key, value in attest_baseline(images, event).items()}, images)
        for bad in ({"confirmed_at": 609}, {"variant_images": {"checkout": images["checkout"]}},
                    {"variant_images": images | {"shipping": images["checkout"]}}):
            with self.assertRaises(ValueError):
                attest_baseline(images, event | bad)

    def test_episodes_need_consecutive_windows_and_measured_recovery(self):
        observation = Observations(self.lane)
        verifier = Verifier(observation)
        spec = {"verifier": {"minimum_episodes": 2, "signals": ["marker"], "slo": "checkout"}}
        for start in (0, 15, 45, 60):
            observation.add(start, start + 15, ("marker",), ("checkout",))
        self.assertIsNone(verifier.qualify(self.lane, spec, 0, 75, consecutive=2))
        observation.add(75, 90)
        observation.add(90, 105, ("marker",), ("checkout",))
        self.assertIsNone(verifier.qualify(self.lane, spec, 0, 105, consecutive=2))
        observation.add(105, 120, ("marker",), ("checkout",))
        self.assertEqual(verifier.qualify(self.lane, spec, 0, 120, consecutive=2), 0)

    def test_snapshot_keeps_allowed_symptoms_and_discards_control_evidence(self):
        base = {"lane": self.lane.name, "stamp": 4, "kind": "logs", "service": "checkout"}
        snapshot = Snapshot.build(self.lane, 0, 10, [
            base | {"fields": {"event": "timeout", "http_status": 504, "body": "PAYMENT_DEADLINE"}},
            base | {"service": "sre-bench-runtime-state", "fields": {"event": "timeout"}},
            base | {"fields": {"event": "PAYMENT_DEADLINE", "profile": "private"}},
        ])
        self.assertEqual(len(snapshot.records), 1)
        self.assertEqual(json.loads(snapshot.records[0].content)["fields"],
                         {"event": "timeout", "http_status": 504})

    @patch("harness.live.pilot.BASE_IMAGES", {"checkout": "base"})
    @patch("harness.live.pilot.rollout")
    @patch("harness.live.pilot.wait_ready")
    @patch("harness.live.pilot.state", return_value=("checkout", "base"))
    def test_cleanup_restores_then_checks_before_closing_generation(self, state, wait, rollout):
        client, lifecycle, healthy = Mock(), Mock(), Mock()
        client.read.return_value = ("1", None)
        lifecycle.active_generation.side_effect = ("run", None)
        lifecycle.request.return_value = {"generation": None}
        calls = Mock()
        for name, callback in (("rollout", rollout), ("wait", wait), ("digest", state),
                               ("health", healthy), ("close", lifecycle.request)):
            calls.attach_mock(callback, name)
        verify_cleanup(client, lifecycle, self.lane, "run", ("checkout",), None, None, False, False,
                       finish_health=healthy)
        self.assertEqual([event[0] for event in calls.mock_calls],
                         ["rollout", "wait", "digest", "health", "close"])
