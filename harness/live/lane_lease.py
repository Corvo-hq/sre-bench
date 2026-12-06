"""K656 lane coordination for callers that share the lease-v1 protocol."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import ssl
import subprocess
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from injector.control import CARD_LABEL, LANE_LABEL, MANAGED_LABEL, KubeConfigMaps, Lane


PROTOCOL = "lease-v1"
NAME = "sre-bench-run-lock"
RENEW_INTERVAL = 15
RENEW_DEADLINE = 30
DURATION = 120
REQUEST_TIMEOUT = 5
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
IDENTITY = re.compile(r"(formal|pilot|demo|recovery)\.([0-9a-f]{32})\.([0-9a-f]{32})")


class LeaseUnavailable(RuntimeError):
    """The Lease cannot currently be verified."""


class LeaseConflict(LeaseUnavailable):
    """The version has changed since it was read."""


class LeaseReplaced(LeaseUnavailable):
    """The API returned a different object from the provisioned Lease."""


class LeaseBusy(RuntimeError):
    """The lane already has a holder, possibly awaiting recovery."""


@dataclass(frozen=True)
class LeaseStatus:
    state: str
    holder_identity: str | None = None
    transition: int | None = None


class LaneLease:
    def __init__(self, lane: Lane, expected_uid: str, request, *, utc=time.time, monotonic=time.monotonic):
        if lane.name not in {"lane-01", "lane-02"} or not expected_uid:
            raise ValueError("A provisioned K656 lane and Lease UID are required")
        self.lane = lane
        self.uid = expected_uid
        self.request = request
        self.utc = utc
        self.monotonic = monotonic
        self.path = f"/apis/coordination.k8s.io/v1/namespaces/{lane.namespace}/leases/{NAME}"

    @classmethod
    def from_kubeconfig(cls, lane, expected_uid, kubeconfig, context):
        command = KubeConfigMaps(kubeconfig, context).command[:-1]

        def request(path, obj):
            args = ["get", "--raw", path] if obj is None else ["replace", "--raw", path, "-f", "-"]
            result = subprocess.run(
                [*command, f"--request-timeout={REQUEST_TIMEOUT}s", *args],
                input=None if obj is None else json.dumps(obj), capture_output=True,
                text=True, timeout=REQUEST_TIMEOUT,
            )
            if result.returncode:
                if obj is not None and "Error from server (Conflict)" in result.stderr:
                    raise LeaseConflict("Lease version changed")
                raise LeaseUnavailable("Lease request failed")
            return json.loads(result.stdout)

        return cls(lane, expected_uid, request)

    @classmethod
    def in_cluster(cls, lane, expected_uid, service_account=SERVICE_ACCOUNT):
        context = ssl.create_default_context(cafile=service_account / "ca.crt")

        def request(path, obj):
            call = Request(
                "https://kubernetes.default.svc" + path,
                data=None if obj is None else json.dumps(obj).encode(),
                headers={"Authorization": "Bearer " + (service_account / "token").read_text().strip(),
                         "Content-Type": "application/json"},
                method="GET" if obj is None else "PUT",
            )
            try:
                with urlopen(call, context=context, timeout=REQUEST_TIMEOUT) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code == 409:
                    raise LeaseConflict("Lease version changed") from error
                raise LeaseUnavailable("Lease request failed") from error

        return cls(lane, expected_uid, request)

    def _request(self, obj=None):
        try:
            result = self.request(self.path, obj)
            meta = result["metadata"]
            labels = meta["labels"]
            spec = result.get("spec", {})
            if not isinstance(spec, dict):
                raise ValueError("Invalid Lease spec")
            holder = spec.get("holderIdentity")
            transition = spec.get("leaseTransitions", 0)
            if (result["apiVersion"], result["kind"], meta["name"], meta["namespace"], meta["uid"]) != (
                "coordination.k8s.io/v1", "Lease", NAME, self.lane.namespace, self.uid
            ) or (labels[MANAGED_LABEL], labels[CARD_LABEL], labels[LANE_LABEL]) != ("true", "k656", self.lane.name):
                raise LeaseReplaced("Lease metadata differs from the provisioned lane")
            if (not isinstance(meta["resourceVersion"], str) or not meta["resourceVersion"]
                    or (holder is not None and not isinstance(holder, str))
                    or type(transition) is not int or transition < 0
                    or (holder and (not IDENTITY.fullmatch(holder) or spec["leaseDurationSeconds"] != DURATION))):
                raise ValueError("Invalid Lease fields")
            return result, spec, holder, transition
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
            raise LeaseUnavailable("Lease response could not be verified") from error

    def get_status(self):
        try:
            _, spec, holder, transition = self._request()
            if not holder:
                return LeaseStatus("idle", transition=transition)
            renewed = datetime.fromisoformat(spec["renewTime"])
            if renewed.utcoffset() is None:
                raise ValueError("Lease renewal stamp has no timezone")
            expired = self.utc() >= renewed.timestamp() + DURATION
            return LeaseStatus("recovery_required" if expired else "busy", holder, transition)
        except (KeyError, TypeError, ValueError, LeaseUnavailable):
            return LeaseStatus("unavailable")

    def _stamp(self):
        return datetime.fromtimestamp(self.utc(), timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def _claim(self, role, run_id, owner_uuid, previous):
        identity = f"{role}.{run_id}.{owner_uuid}"
        if not IDENTITY.fullmatch(identity):
            raise ValueError("Lease identity requires a role and two lowercase UUID hex strings")
        for _ in range(3):
            obj, _, holder, transition = self._request()
            if previous is None and holder:
                raise LeaseBusy("Lane already has a holder")
            if previous is not None and (holder, transition) != previous:
                raise LeaseBusy("The original Lease holder changed")
            started = self.monotonic()
            stamp = self._stamp()
            obj["spec"] = {"holderIdentity": identity, "leaseTransitions": transition + 1,
                           "leaseDurationSeconds": DURATION, "acquireTime": stamp, "renewTime": stamp}
            try:
                _, _, accepted, accepted_transition = self._request(obj)
            except LeaseConflict:
                continue
            if (accepted, accepted_transition) != (identity, transition + 1):
                raise LeaseUnavailable("Lease claim was not acknowledged")
            return LeaseHandle(self, identity, transition + 1, started, recovery=previous is not None)
        raise LeaseUnavailable("Lease claim repeatedly conflicted")

    def acquire(self, role, run_id, owner_uuid):
        if role == "recovery":
            raise ValueError("Use resume for recovery")
        return self._claim(role, run_id, owner_uuid, previous=None)

    def resume(self, run_id, owner_uuid, *, previous_holder, previous_transition, previous_writer_stopped):
        original = IDENTITY.fullmatch(previous_holder)
        if (previous_writer_stopped is not True or not original or original[2] != run_id
                or original[3] == owner_uuid):
            raise ValueError("Recovery requires confirmed termination and the original run identity")
        return self._claim("recovery", run_id, owner_uuid, (previous_holder, previous_transition))


class LeaseHandle:
    def __init__(self, lease, holder_identity, transition, acknowledged_since, *, recovery):
        self.lease = lease
        self.namespace = lease.lane.namespace
        self.name = NAME
        self.uid = lease.uid
        self.holder_identity = holder_identity
        self.transition = transition
        self.recovery = recovery
        self._acknowledged_since = acknowledged_since
        self._stopped = False
        self._lock = Lock()

    @property
    def stopped(self):
        return self._stopped

    def _check_deadline(self):
        if self._stopped or self.lease.monotonic() - self._acknowledged_since >= RENEW_DEADLINE:
            self._stopped = True
            raise LeaseUnavailable("Local Lease renewal deadline exceeded")

    def _read(self):
        self._check_deadline()
        try:
            obj, spec, holder, transition = self.lease._request()
        except LeaseReplaced:
            self._stopped = True
            raise
        except LeaseUnavailable:
            self._check_deadline()
            raise
        if (holder, transition) != (self.holder_identity, self.transition):
            self._stopped = True
            raise LeaseUnavailable("Lease ownership changed")
        self._check_deadline()
        return obj, spec

    def assert_owned(self, *, restoring=False):
        with self._lock:
            if self.recovery and not restoring:
                raise LeaseUnavailable("Recovery holder can only perform restoration")
            self._read()

    def renew(self):
        with self._lock:
            obj, spec = self._read()
            started = self.lease.monotonic()
            spec["renewTime"] = self.lease._stamp()
            try:
                _, _, holder, transition = self.lease._request(obj)
            except LeaseReplaced:
                self._stopped = True
                raise
            if (holder, transition) != (self.holder_identity, self.transition):
                self._stopped = True
                raise LeaseUnavailable("Lease renewal could not be verified")
            self._check_deadline()
            self._acknowledged_since = started

    def release(self):
        """Release only after the caller has verified restoration and archived evidence."""
        with self._lock:
            obj, spec = self._read()
            self._stopped = True
            spec.pop("holderIdentity")
            _, _, holder, transition = self.lease._request(obj)
            if holder or transition != self.transition:
                raise LeaseUnavailable("Lease release could not be verified")
