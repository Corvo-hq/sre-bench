"""Run with the reviewed harness archive on PYTHONPATH."""
import importlib.util
from pathlib import Path
from subprocess import Popen, TimeoutExpired
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from harness.live.lane_lease import LeaseBusy, LeaseStatus, LeaseUnavailable


WORKER = Path(__file__).resolve().parents[2] / "scripts" / "demo-worker.py"
SPEC = importlib.util.spec_from_file_location("demo_worker", WORKER)
demo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(demo)
IMAGE = "asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/catalog-cpu-observer@sha256:" + "a" * 64
ACTOR = "demo@corvoai.io"


class BudgetTests(unittest.TestCase):
    def test_refuses_missing_expired_future_and_denied_projection(self):
        now = 1796486400

        def stamp(seconds_ago):
            return demo.datetime.fromtimestamp(now - seconds_ago, demo.timezone.utc).isoformat().replace("+00:00", "Z")

        fresh = {"schema": "k656-demo-budget-v1", "allowed": "true",
                 "evaluated_at_utc": stamp(89), "cloud_sampled_at_utc": stamp(899)}
        demo.check_budget(fresh, now)
        for changes in ({"schema": "other"}, {"allowed": "false"}, {"allowed": True},
                        {"evaluated_at_utc": stamp(90)}, {"evaluated_at_utc": stamp(-6)},
                        {"cloud_sampled_at_utc": stamp(900)}, {"cloud_sampled_at_utc": None}):
            with self.subTest(changes=changes), self.assertRaises(demo.BudgetUnavailable):
                demo.check_budget(fresh | changes, now)
        demo.check_budget(fresh | {"evaluated_at_utc": stamp(-5)}, now)


class FakeLease:
    def __init__(self, uid):
        self.uid = uid
        self.claimed = LeaseStatus("idle", transition=0)
        self.lose_response = False

    def get_status(self):
        return self.claimed

    def acquire(self, role, run, owner):
        if self.claimed.holder_identity:
            raise LeaseBusy
        return self.claim(role, run, owner)

    def resume(self, run, owner, *, previous_holder, previous_transition, previous_writer_stopped):
        if not previous_writer_stopped or (previous_holder, previous_transition) != (
                self.claimed.holder_identity, self.claimed.transition):
            raise LeaseBusy
        return self.claim("recovery", run, owner)

    def claim(self, role, run, owner):
        self.claimed = LeaseStatus("busy", f"{role}.{run}.{owner}", self.claimed.transition + 1)
        if self.lose_response:
            raise LeaseUnavailable
        return SimpleNamespace(uid=self.uid, holder_identity=self.claimed.holder_identity,
                               transition=self.claimed.transition)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.args = SimpleNamespace(
            journal=Path(tmp, "demo-recovery.sqlite"), kubeconfig=Path(tmp, "config"), r06_image=IMAGE,
            lane_lease_uids={lane: str(uuid4()) for lane in demo.LANES},
        )
        self.leases = {lane: FakeLease(uid) for lane, uid in self.args.lane_lease_uids.items()}
        self.enterContext(patch("harness.live.lane_lease.LaneLease.in_cluster",
                                side_effect=lambda lane, uid, service_account: self.leases[lane.name]))
        self.worker = demo.Coordinator(self.args)
        self.worker.budget_preflight = lambda: None

    def test_formal_holder_blocks_demo_without_blocking_the_other_lane(self):
        self.leases["lane-01"].acquire("formal", uuid4().hex, uuid4().hex)
        request = {"actor": ACTOR, "lane": "lane-01", "expires": time.time() + 10}
        self.assertEqual(self.worker.dispatch(request | {"action": "state"})[0], 409)
        self.assertEqual(self.worker.dispatch(request | {"action": "inject", "case_id": "R06"})[0], 409)
        self.assertIsNone(self.worker.active("lane-01"))
        with patch.object(self.worker, "start_job") as job:
            self.assertEqual(self.worker.dispatch(request | {"lane": "lane-02", "action": "inject", "case_id": "R06"})[0], 202)
        job.assert_called_once()

    def test_restart_requires_approval_even_after_lease_expiration(self):
        lane = "lane-01"
        lease = self.leases[lane]
        lease.lose_response = True
        with self.assertRaises(LeaseUnavailable):
            self.worker.start(lane, ACTOR, time.time() + 10)
        run, _ = self.worker.active(lane)
        lease.lose_response = False
        holder = lease.claimed.holder_identity
        lease.claimed = LeaseStatus("recovery_required", holder, 1)
        restarted = demo.Coordinator(self.args)
        plan = {"run_id": run, "lease_uid": lease.uid, "holder": holder, "transition": 1}
        with patch.object(restarted, "start_job") as job:
            restarted.recover(lane, None)
            restarted.recover(lane, plan | {"transition": 2})
            restarted.recover(lane, plan | {"transition": True})
            job.assert_not_called()
            restarted.recover(lane, plan)
            job.assert_called_once()
        self.assertEqual(lease.claimed.holder_identity.split(".")[:2], ["recovery", run])
        self.assertEqual(restarted.journal.events(run)[-1]["payload"]["transition"], 2)

    def test_confirmed_cleanup_recovers_lost_release_response(self):
        lane = "lane-01"
        with patch.object(self.worker, "start_job"):
            run = self.worker.start(lane, ACTOR, time.time() + 10)["run_id"]
        self.worker.journal.append(run, "demo_release_intent", state="healthy")
        self.leases[lane].claimed = LeaseStatus("idle", transition=1)
        restarted = demo.Coordinator(self.args)
        restarted.recover(lane, None)
        self.assertIsNone(restarted.active(lane))
        self.assertEqual(restarted.status(lane, ACTOR)["phase"], "healthy")

    def test_all_mutating_clients_pass_through_the_active_fence(self):
        seen = []
        self.worker.execution.fence = SimpleNamespace(command=lambda argv: seen.append(argv) or ["guard", *argv])
        driver = self.worker.injector.drivers["catalog-cpu-cap"]
        for client in (self.worker.control, self.worker.lifecycle, driver.client):
            self.assertEqual(client.command[:2], ["guard", "kubectl"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(self.worker.reader.command[0], "kubectl")

    def test_revoked_permit_cancels_kubectl_subprocess(self):
        with TemporaryDirectory() as tmp:
            permit = Path(tmp, "permit")
            permit.write_text(str(time.monotonic() + 30))
            started = Path(tmp, "started")
            command = [sys.executable, "-c",
                       "from pathlib import Path; import sys, time; Path(sys.argv[1]).touch(); time.sleep(30)",
                       str(started)]
            with Popen([sys.executable, str(WORKER), "--fenced-kubectl", str(permit), *command]) as child:
                try:
                    timeout = time.monotonic() + 5
                    while not started.exists() and time.monotonic() < timeout:
                        time.sleep(0.05)
                    self.assertTrue(started.exists())
                    permit.unlink()
                    self.assertEqual(child.wait(timeout=5), 1)
                except (AssertionError, TimeoutExpired):
                    child.kill()
                    raise


if __name__ == "__main__":
    unittest.main()
