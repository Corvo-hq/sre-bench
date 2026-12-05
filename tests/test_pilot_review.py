from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from harness.evidence import Snapshot
from harness.live.coordination import writer
from harness.live.lane_lease import LaneLease
from harness.live.pilot import verify_cleanup
from harness.live import pilot_recovery, report
from harness.runner import Case, Run, Runner
from harness.storage import Journal
from injector.control import Lane, MemoryControl, attest_baseline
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
