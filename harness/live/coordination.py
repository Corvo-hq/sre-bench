"""Formal writer's side of the shared Kubernetes lane Lease."""
from contextlib import ExitStack, contextmanager
import fcntl
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from injector.fence import use_fence
from .lane_lease import LaneLease, LeaseBusy, LeaseUnavailable, RENEW_INTERVAL


class RunFence:
    def __init__(self, handle):
        self.handle = handle
        self.restoring = handle.recovery
        self.stop = Event()
        self.paused = Event()
        self.interrupted = Event()
        self.children = set()
        self.lock = Lock()
        self.monitor = Thread(target=self._renew, name="lane-lease-renew")

    def __enter__(self):
        self.monitor.start()
        return self

    def _cancel_children(self):
        with self.lock:
            for child in self.children:
                if child.poll() is None:
                    child.kill()
            self.children.clear()

    def watch(self, child):
        with self.lock:
            self.children = {old for old in self.children if old.poll() is None}
            self.children.add(child)
            if self.paused.is_set():
                if child.poll() is None:
                    child.kill()

    def _renew(self):
        delay = RENEW_INTERVAL
        while not self.stop.wait(delay):
            try:
                self.handle.renew()
            except Exception as error:
                self.interrupted.set()
                self.paused.set()
                self._cancel_children()
                if self.handle.stopped or not isinstance(error, LeaseUnavailable):
                    return
                delay = 2
            else:
                self.paused.clear()
                delay = RENEW_INTERVAL

    def check(self, lane):
        if lane != self.handle.lease.lane:
            raise LeaseUnavailable("Write targets a different lane")
        if self.paused.is_set() or (self.interrupted.is_set() and not self.restoring):
            raise LeaseUnavailable("Lease renewal interrupted this run")
        try:
            self.handle.assert_owned(restoring=self.restoring)
        except LeaseUnavailable:
            self.interrupted.set()
            self.paused.set()
            self._cancel_children()
            raise

    def begin_restore(self):
        self.restoring = True
        until = monotonic() + 30
        while self.paused.is_set() and not self.handle.stopped and monotonic() < until:
            self.stop.wait(2)
        self.check(self.handle.lease.lane)

    def release(self):
        self.check(self.handle.lease.lane)
        self.stop.set()
        self.monitor.join()
        self.handle.release()

    def __exit__(self, *_):
        self.stop.set()
        self.monitor.join()
        self._cancel_children()


@contextmanager
def file_lock(path):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LeaseBusy("Lane is held by a local process") from error
        yield


@contextmanager
def local_locks(fence, *paths):
    with ExitStack() as stack:
        try:
            for path in paths:
                stack.enter_context(file_lock(path))
        except LeaseBusy:
            if fence and not fence.restoring:
                fence.release()
            raise
        yield


def lease_for(args):
    return LaneLease.from_kubeconfig(args.lane, args.lease_uid, args.kubeconfig, args.context)


def released_after_cleanup(lease, journal, run_id):
    events = journal.events(run_id)
    claim = next((row["payload"] for row in reversed(events) if row["kind"] == "cluster_lease_claim"), None)
    if claim is None or claim["uid"] != lease.uid:
        return False
    intent = next((row["payload"] for row in reversed(events)
                   if row["kind"] == "cluster_lease_release_intent"), {})
    if intent.get("transition") != claim["transition"]:
        return False
    status = lease.get_status()
    return status.state == "idle" and status.transition == claim["transition"]


def release_after_cleanup(fence, journal, run_id, **payload):
    journal.append(run_id, "cluster_lease_release_intent", transition=fence.handle.transition, **payload)
    fence.release()


@contextmanager
def writer(lease, journal, run_id, role, *, recovery=False, identity=None):
    """The journal keeps claim intent even when the API outcome is ambiguous."""
    owner = uuid4().hex
    if recovery:
        events = journal.events(run_id)
        status = lease.get_status()
        if status.state == "unavailable":
            raise LeaseUnavailable("Could not verify recovery Lease")
        claims = [e["payload"] for e in events if e["kind"] in (
            "cluster_lease_intent", "cluster_lease_recovery_intent", "cluster_lease_claim"
        )]
        claim = next((item for item in reversed(claims) if item["uid"] == lease.uid
                      and item["holder"] == status.holder_identity), None)
        if claim is None or status.transition != claim.get("transition", status.transition):
            raise LeaseUnavailable("No matching durable Kubernetes Lease claim")
        journal.append(run_id, "cluster_lease_recovery_intent", uid=lease.uid,
                       holder=f"recovery.{run_id}.{owner}", lane=lease.lane.name)
        # The recovery CLI must establish that the old writer and its children stopped.
        handle = lease.resume(run_id, owner, previous_holder=claim["holder"],
                              previous_transition=status.transition, previous_writer_stopped=True)
    else:
        journal.append(run_id, "cluster_lease_intent", uid=lease.uid,
                       holder=f"{role}.{run_id}.{owner}", lane=lease.lane.name, identity=identity)
        handle = lease.acquire(role, run_id, owner)
    journal.append(run_id, "cluster_lease_claim", uid=handle.uid, holder=handle.holder_identity,
                   transition=handle.transition, lane=lease.lane.name)
    with RunFence(handle) as fence, use_fence(fence):
        yield fence
