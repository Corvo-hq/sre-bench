from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier, Lock
import unittest

from harness.live.lane_lease import LaneLease, LeaseBusy, LeaseConflict, LeaseUnavailable
from injector.control import Lane


RUN = "a" * 32
OWNER = "b" * 32
OTHER = "c" * 32
UID = "k656-lane-01-lease"


class LeaseAPI:
    def __init__(self):
        self.obj = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {
                "name": "sre-bench-run-lock", "namespace": "sre-bench-lane-01",
                "resourceVersion": "1", "uid": UID,
                "labels": {"sre-bench": "true", "sre-bench-card": "k656", "sre-bench-lane": "lane-01"},
            },
            "spec": {},
        }
        self.lock = Lock()
        self.unavailable = False
        self.contest = None

    def request(self, path, replacement):
        assert path == "/apis/coordination.k8s.io/v1/namespaces/sre-bench-lane-01/leases/sre-bench-run-lock"
        if self.unavailable:
            raise OSError("API is unreachable")
        if replacement and self.contest:
            self.contest.wait(timeout=5)
        with self.lock:
            if replacement:
                version = self.obj["metadata"]["resourceVersion"]
                if replacement["metadata"]["resourceVersion"] != version:
                    raise LeaseConflict("resourceVersion changed")
                self.obj = deepcopy(replacement)
                self.obj["metadata"]["resourceVersion"] = str(int(version) + 1)
            return deepcopy(self.obj)


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.api = LeaseAPI()
        self.elapsed = 0
        self.lease = LaneLease(Lane("lane-01"), UID, self.api.request,
                               utc=lambda: 1796486400 + self.elapsed, monotonic=lambda: self.elapsed)

    def test_two_writers_can_only_acquire_once(self):
        self.api.contest = Barrier(2)

        def acquire(owner):
            try:
                return self.lease.acquire("pilot", RUN, owner)
            except LeaseBusy:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            handles = list(pool.map(acquire, [OWNER, OTHER]))
        self.api.contest = None
        winner, = [handle for handle in handles if handle is not None]
        self.assertEqual(self.lease.get_status().holder_identity, winner.holder_identity)
        winner.release()
        self.assertEqual(self.lease.get_status().state, "idle")
        self.assertEqual(self.lease.acquire("demo", RUN, OTHER).transition, 2)

    def test_renewal_preserves_ownership_until_api_loss(self):
        handle = self.lease.acquire("formal", RUN, OWNER)
        for self.elapsed in range(15, 660, 15):
            handle.renew()
            handle.assert_owned()
        self.api.unavailable = True
        with self.assertRaises(LeaseUnavailable):
            handle.assert_owned()
        self.elapsed += 30
        with self.assertRaises(LeaseUnavailable):
            handle.renew()
        self.api.unavailable = False
        with self.assertRaises(LeaseUnavailable):
            handle.assert_owned(restoring=True)
        self.assertEqual(self.lease.get_status().state, "busy")

    def test_expired_holder_can_only_be_resumed_for_the_same_run(self):
        handle = self.lease.acquire("demo", RUN, OWNER)
        self.elapsed = 120
        self.assertEqual(self.lease.get_status().state, "recovery_required")
        with self.assertRaises(LeaseBusy):
            self.lease.acquire("pilot", RUN, OTHER)
        recovery = dict(previous_holder=handle.holder_identity, previous_transition=1)
        with self.assertRaises(ValueError):
            self.lease.resume(RUN, OTHER, **recovery, previous_writer_stopped=False)
        with self.assertRaises(ValueError):
            self.lease.resume("d" * 32, OTHER, **recovery, previous_writer_stopped=True)
        resumed = self.lease.resume(RUN, OTHER, **recovery, previous_writer_stopped=True)
        with self.assertRaises(LeaseBusy):
            self.lease.resume(RUN, OTHER, **recovery, previous_writer_stopped=True)
        with self.assertRaises(LeaseUnavailable):
            resumed.assert_owned()
        resumed.assert_owned(restoring=True)
        resumed.release()
        self.assertEqual(self.lease.get_status().state, "idle")

    def test_new_uid_latches_writer_stopped(self):
        handle = self.lease.acquire("demo", RUN, OWNER)
        self.api.obj["metadata"]["uid"] = "unexpected"
        self.assertEqual(self.lease.get_status().state, "unavailable")
        with self.assertRaises(LeaseUnavailable):
            handle.assert_owned()
        self.api.obj["metadata"]["uid"] = UID
        with self.assertRaises(LeaseUnavailable):
            handle.assert_owned()
