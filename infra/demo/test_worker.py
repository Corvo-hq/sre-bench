"""Run with the reviewed harness archive on PYTHONPATH."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import signal
from subprocess import Popen, TimeoutExpired
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from harness.live.lane_lease import LaneLease, LeaseBusy, LeaseStatus, LeaseUnavailable
from injector.control import Lane


WORKER = Path(__file__).resolve().parents[2] / "scripts" / "demo-worker.py"
SPEC = importlib.util.spec_from_file_location("demo_worker", WORKER)
demo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(demo)
IMAGE = "asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656/runtime/c7@sha256:" + "a" * 64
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


class FenceTests(unittest.TestCase):
    def check_terminal_failure(self, *, change_lease=None, expected_stop):
        clock = SimpleNamespace(now=0)
        lane = Lane("lane-01")
        obj = {
            "apiVersion": "coordination.k8s.io/v1", "kind": "Lease",
            "metadata": {
                "name": "sre-bench-run-lock", "namespace": lane.namespace, "uid": str(uuid4()), "resourceVersion": "1",
                "labels": {"sre-bench": "true", "sre-bench-card": "k656", "sre-bench-lane": lane.name},
            },
            "spec": {},
        }

        def request(_path, update):
            nonlocal obj
            if clock.now >= 15 and change_lease is None:
                raise LeaseUnavailable("Apiserver unavailable")
            if update is not None:
                obj = update
            return deepcopy(obj)

        lease = LaneLease(lane, obj["metadata"]["uid"], request, utc=lambda: 1796486400 + clock.now,
                          monotonic=lambda: clock.now)
        handle = lease.acquire("demo", uuid4().hex, uuid4().hex)
        permit = Path(self.enterContext(TemporaryDirectory()), "permit")
        fence = demo.RunFence(handle, Event(), permit, 15, 30)
        retries = []

        def wait(seconds):
            clock.now += seconds
            if clock.now >= 15:
                self.assertEqual(float(permit.read_text()), 29)
                retries.append(clock.now)
                if clock.now == 15 and change_lease:
                    change_lease(obj)
            self.assertLessEqual(clock.now, expected_stop)
            return False

        with patch.object(demo, "time", SimpleNamespace(monotonic=lambda: clock.now)), patch.object(
                fence.stop, "wait", side_effect=wait):
            fence.maintain()
            self.assertTrue(fence.lost.is_set())
            self.assertTrue(fence.restore.is_set())
            self.assertFalse(permit.exists())
            self.assertEqual(clock.now, expected_stop)
            fence.restoring = True
            with self.assertRaises(LeaseUnavailable):
                fence.command(["kubectl"])
        self.assertEqual(retries, list(range(15, expected_stop + 1, 2)))

    def test_fence_stops_when_renewal_cutoff_is_reached(self):
        self.check_terminal_failure(expected_stop=31)

    def test_fence_revokes_immediately_when_lease_is_replaced(self):
        self.check_terminal_failure(change_lease=lambda obj: obj["metadata"].update(uid=str(uuid4())), expected_stop=15)

    def test_fence_revokes_immediately_when_holder_changes(self):
        def change_holder(obj):
            obj["spec"].update(holderIdentity=f"formal.{uuid4().hex}.{uuid4().hex}", leaseTransitions=2)

        self.check_terminal_failure(change_lease=change_holder, expected_stop=15)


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

    def test_cleanup_verifies_restored_workloads_before_closing_generation(self):
        from harness.live import pilot, reset, variant_rollout

        lane = Lane("lane-01")
        run = uuid4().hex
        topic = f"k656-pilot-{run}"
        previous = {workload: "orders" for workload in reset.WORKLOADS}
        base = variant_rollout.BASE_IMAGES[demo.WORKLOAD]
        self.worker.journal.append(run, "demo_variant_intent", image=IMAGE, previous=base)
        self.worker.journal.append(run, "demo_generation", topic=topic, previous=previous)
        self.worker.control = Mock()
        self.worker.control.read.return_value = (None, None)
        self.worker.lifecycle = Mock()
        self.worker.lifecycle.active_generation.return_value = run
        self.worker.execution.fence = Mock()
        steps = Mock()
        steps.topic_env.return_value = (None, None, "orders")
        steps.state.side_effect = [(None, IMAGE), (None, base)]
        steps.health.return_value = 123
        self.worker.lifecycle.request = steps.close
        with patch.multiple(reset, restore=steps.restore_topic, retire_topic=steps.retire_topic,
                            topic_env=steps.topic_env), patch.multiple(
                variant_rollout, state=steps.state, rollout=steps.rollout), patch(
                "harness.live.deploy.wait_ready", steps.ready), patch.object(pilot, "cleanup_health", steps.health):
            self.worker.clean(lane, run, None, None)

        self.assertEqual([call[0] for call in steps.mock_calls], [
            "restore_topic", "retire_topic", "topic_env", "topic_env", "state", "rollout", "ready", "state",
            "health", "close",
        ])
        self.assertEqual(next(event["payload"] for event in self.worker.journal.events(run)
                              if event["kind"] == "demo_post_cleanup_health"), {"seconds": 300, "confirmed_at": 123})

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

    def test_one_failed_renewal_still_allows_cleanup_and_release(self):
        lane = "lane-01"
        lease = self.leases[lane]
        restore, active = Event(), Event()
        with patch.object(self.worker, "start_job"):
            run = self.worker.start(lane, ACTOR, time.time() + 10)["run_id"]
        handle = Mock(recovery=False, _stopped=False, assert_owned=Mock())
        attempts = 0

        def renew():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                if not active.wait(3):
                    raise AssertionError("Injection did not begin")
                raise LeaseUnavailable("One timed-out renewal")

        def inject(*_):
            self.assertFalse(restore.is_set())
            active.set()
            self.assertTrue(restore.wait(3))
            return False

        def clean(*_):
            self.assertTrue(restore.is_set())
            command = self.worker.control.command
            self.assertEqual(command[3], "--fenced-kubectl")
            handle.assert_owned.assert_called_with(restoring=True)
            self.assertGreaterEqual(attempts, 3)

        handle.renew.side_effect = renew
        handle.release.side_effect = lambda: setattr(lease, "claimed", LeaseStatus("idle", transition=1))
        with (patch("harness.live.lane_lease.RENEW_INTERVAL", 0.05),
              patch.object(demo, "RENEW_RETRY_INTERVAL", 0.01),
              patch("harness.live.evidence.CheckoutLog.follow"),
              patch.object(self.worker, "require_idle"),
              patch.object(self.worker, "verifier"),
              patch.object(self.worker, "inject", side_effect=inject),
              patch.object(self.worker, "clean", side_effect=clean) as cleanup):
            self.worker.exercise(Lane(lane), run, ACTOR, handle, restore)
        self.assertTrue(active.is_set())
        cleanup.assert_called_once()
        handle.release.assert_called_once()
        self.assertIsNone(self.worker.active(lane))
        self.assertEqual(self.worker.journal.events(run)[-1]["kind"], "demo_lease_released")

    def test_budget_preflight_checks_projection_identity(self):
        stamp = demo.datetime.now(demo.timezone.utc).isoformat().replace("+00:00", "Z")
        obj = {"metadata": {"name": "sre-bench-demo-budget", "namespace": "sre-bench-public",
                            "labels": {"sre-bench": "true", "sre-bench-card": "k656"}},
               "data": {"schema": "k656-demo-budget-v1", "allowed": "true",
                        "evaluated_at_utc": stamp, "cloud_sampled_at_utc": stamp}}
        with patch.object(demo.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(obj)
            demo.Coordinator.budget_preflight(self.worker)
            for path, value in ((("name",), "other-budget"), (("namespace",), "default"),
                                (("labels", "sre-bench"), "false"), (("labels", "sre-bench-card"), "other-card")):
                mismatched = deepcopy(obj)
                target = mismatched["metadata"]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                run.return_value.stdout = json.dumps(mismatched)
                with self.subTest(path=path), self.assertRaises(demo.BudgetUnavailable):
                    demo.Coordinator.budget_preflight(self.worker)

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

    def test_sigterm_requests_restoration_on_both_lanes_before_join(self):
        handlers = {}
        restores = [Event(), Event()]

        def join():
            self.assertTrue(all(restore.is_set() for restore in restores))

        jobs = {lane: (uuid4().hex, restore, Mock(join=Mock(side_effect=join)))
                for lane, restore in zip(demo.LANES, restores)}
        self.worker.jobs = jobs

        def poll(*_):
            handlers[signal.SIGTERM]()
            return None

        with (patch.object(sys, "path", sys.path[:]),
              patch.object(signal, "signal", side_effect=handlers.__setitem__),
              patch.object(demo, "Coordinator", return_value=self.worker),
              patch.object(self.worker, "reconcile"),
              patch.object(demo, "relay", side_effect=poll)):
            demo.run_worker(SimpleNamespace(harness=WORKER.parent), "test")
        for _, _, thread in jobs.values():
            thread.join.assert_called_once()


if __name__ == "__main__":
    unittest.main()
