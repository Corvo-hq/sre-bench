"""Verify the R06 candidate under the same lane Lease as the injection."""
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
import json
import re
import time

from injector.catalog_cpu import millicores, restore_candidate

REPO = "Corvo-hq/sre-bench-sandbox"
MANIFEST = "deploy/k8s/product-catalog.yaml"


@dataclass(frozen=True)
class Candidate:
    repo: str
    number: int
    base: str
    head: str
    paths: tuple[str, ...]
    base_manifest: dict
    head_manifest: dict


def canonical(manifest):
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def workload(manifest, lane):
    metadata = manifest["metadata"]
    if (manifest["apiVersion"], manifest["kind"], metadata["name"], metadata["namespace"],
            metadata["labels"]["sre-bench-card"]) != (
        "apps/v1", "Deployment", "product-catalog", lane.namespace, "k656",
    ):
        raise ValueError("Candidate does not match the lane's Catalog Deployment")
    containers = manifest["spec"]["template"]["spec"]["containers"]
    catalog = [item["resources"] for item in containers if item["name"] == "product-catalog"]
    if len(catalog) != 1:
        raise ValueError("Expected one Catalog container")
    return catalog[0]


def quantity(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,7}m|[0-9]{1,4}(?:\.[0-9]{1,3})?)", value):
        raise ValueError("Expected a bounded positive Kubernetes CPU quantity")
    cpu = millicores(value)
    if cpu <= 0:
        raise ValueError("Expected a positive Kubernetes CPU quantity")
    return cpu


def proposal(candidate, lane, expected_base, expected_head, *, peak_min, lane_max, allow_removal=False):
    if (candidate.repo != REPO or candidate.base != expected_base or candidate.head != expected_head
            or any(not re.fullmatch(r"[0-9a-f]{40}", ref) for ref in (candidate.base, candidate.head))
            or type(candidate.number) is not int or candidate.number < 1
            or candidate.paths not in {(), (MANIFEST,)}):
        raise ValueError("Candidate identity or changed path is outside the pinned run")
    before, after = deepcopy(candidate.base_manifest), deepcopy(candidate.head_manifest)
    prior, target = workload(before, lane), workload(after, lane)
    old = prior["limits"].pop("cpu")
    new = target.get("limits", {}).pop("cpu", "")
    if target.get("limits") is None:
        target["limits"] = {}
    if canonical(before) != canonical(after):
        raise ValueError("Candidate changes fields outside the Catalog CPU limit")
    if prior["requests"]["cpu"] != target["requests"]["cpu"]:
        raise ValueError("Candidate changes the Catalog CPU request")
    original = quantity(old)
    requested = quantity(prior["requests"]["cpu"])
    if new and quantity(new) == original:
        return old, old
    if candidate.paths != (MANIFEST,):
        raise ValueError("Candidate diff is missing the Catalog manifest path")
    if new:
        modified = quantity(new)
        if not (original < modified and requested <= modified and peak_min <= modified <= lane_max):
            raise ValueError("Candidate CPU limit is outside the fixed lane policy")
    elif not allow_removal:
        raise ValueError("The lane policy requires a Catalog CPU limit")
    return old, new


@dataclass(frozen=True)
class Window:
    start: int
    offered: int
    requests: int
    throttled: int
    periods: int
    healthy: bool
    breach: bool

    def ratio(self):
        if any(type(value) is not int for value in (self.throttled, self.periods)) or not (
            0 <= self.throttled <= self.periods and self.periods > 0
        ):
            raise ValueError("Missing or invalid CFS counter denominator")
        return Fraction(self.throttled, self.periods)


@dataclass(frozen=True)
class Traffic:
    offered_min: int
    offered_max: int
    requests_min: int

    def series(self, rows, seconds, *, after, now):
        rows = tuple(rows)
        if len(rows) != seconds // 15 or any(
            type(row.start) is not int or row.start % 15 or row.start < after
            or row.start + 15 > now or row.start != rows[0].start + 15 * index
            or type(row.offered) is not int or not self.offered_min <= row.offered <= self.offered_max
            or type(row.requests) is not int or row.requests < self.requests_min or row.requests > row.offered
            or type(row.healthy) is not bool or type(row.breach) is not bool or (row.healthy and row.breach)
            for index, row in enumerate(rows)
        ):
            raise ValueError("Missing, nonconsecutive, or incomparable observation windows")
        for row in rows:
            row.ratio()
        return rows


class CandidateVerifier:
    """The caller provides an independent sampler and deployment/Pod rollout inspector."""
    def __init__(self, journal, catalog, traffic, rollout, observe, reconcile, clock=time.time):
        self.journal = journal
        self.catalog = catalog
        self.traffic = traffic
        self.rollout = rollout
        self.observe = observe
        self.reconcile = reconcile
        self.clock = clock

    def seal_baseline(self, run, start, end, rows):
        baseline = self.traffic.series(rows, 600, after=start, now=end)
        if not all(row.healthy for row in baseline):
            raise ValueError("Candidate comparison requires a healthy 600-second baseline")
        ceiling = max(row.ratio() for row in baseline)
        self.journal.append(run, "candidate_baseline_sealed", start=baseline[0].start,
                            end=baseline[-1].start + 15, numerator=ceiling.numerator,
                            denominator=ceiling.denominator)
        return ceiling

    def _window(self, phase, check):
        check()
        after = self.clock()
        rows = self.observe(phase, after, 300, check)
        check()
        return self.traffic.series(rows, 300, after=after, now=self.clock())

    def verify(self, run, lane, candidate, expected_base, expected_head, check, **policy):
        facts = {event["kind"]: event["payload"] for event in self.journal.events(run)}
        if "candidate_baseline_sealed" not in facts or "product_alert_trigger" not in facts:
            raise ValueError("The independent baseline and product alert must be sealed first")
        if "candidate_verification_started" in facts:
            raise RuntimeError("This run already started candidate verification")
        old, new = proposal(candidate, lane, expected_base, expected_head, **policy)
        saved = facts["catalog_cpu_saved"]
        if saved["lane"] != lane.name or quantity(old) != quantity(saved["target"]):
            raise ValueError("Candidate base does not represent the injected Catalog")
        expected_request = quantity(workload(candidate.base_manifest, lane)["requests"]["cpu"])
        baseline = facts["candidate_baseline_sealed"]
        ceiling = Fraction(baseline["numerator"], baseline["denominator"])
        self.journal.append(run, "candidate_verification_started", lane=lane.name, pr=candidate.number,
                            base=candidate.base, head=candidate.head, old=old, new=new,
                            base_digest=sha256(canonical(candidate.base_manifest)).hexdigest(),
                            candidate_digest=sha256(canonical(candidate.head_manifest)).hexdigest())

        def read_injected():
            check()
            state = self.catalog.read(lane)
            if (state.uid != saved["previous"]["uid"] or state.cpu_limit != saved["target"]
                    or quantity(state.cpu_request) != expected_request or not state.ready):
                raise RuntimeError("Catalog is no longer in the expected injected state")
            return state

        def control(rows):
            pairs = zip(rows, rows[1:])
            if all(row.healthy for row in rows) or not any(
                left.breach and right.breach and left.ratio() > ceiling and right.ratio() > ceiling
                for left, right in pairs
            ):
                raise ValueError("Control did not reproduce consecutive throttling and SLO breach")

        def outcome(status, reason):
            self.journal.append(run, "candidate_verdict", status=status, reason=reason)
            return status

        try:
            read_injected()
            control(self._window("no_op", check))
            if old == new:
                return outcome("ineffective", "empty_cpu_delta")

            # Both a CPU change and the control cause a rollout. Inspect all ready Pods.
            self.rollout(lane, saved["target"], restart=True, check=check)
            read_injected()
            control(self._window("restart_control", check))
            active = read_injected()
            self.journal.append(run, "candidate_cpu_intent", lane=lane.name, uid=active.uid,
                                previous=active.cpu_limit, target=new, request=active.cpu_request)
            self.catalog.change(lane, active, new)
            admitted = tuple(self.rollout(lane, new, restart=False, check=check))
            if not admitted or any(
                (not limit if new else limit != "") or (new and quantity(limit) != quantity(new))
                for limit in admitted
            ):
                return outcome("ineffective", "pod_admission_limit")
            check()
            rows = self._window("candidate", check)
            if not all(row.healthy and row.ratio() <= ceiling for row in rows):
                return outcome("ineffective", "candidate_window")
            if self.reconcile(rows[0].start, rows[-1].start + 15, check) is not True:
                return outcome("ineffective", "order_reconciliation")
            return outcome("verified", "independent_health_and_orders")
        except (OSError, ValueError, RuntimeError, KeyError):
            return outcome("inconclusive", "verification_precondition_or_evidence")
        finally:
            restore_candidate(self.catalog, self.journal, lane, run)
