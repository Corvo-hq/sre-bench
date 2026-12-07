"""Apply and restore the R06 CPU limit on the actual K656 Catalog deployment."""
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
import subprocess

from .control import CONTEXT_PREFIX, Lane


@dataclass(frozen=True)
class CatalogCPU:
    uid: str
    revision: str
    ready: int
    cpu_request: str
    cpu_limit: str
    has_limits: bool
    container_index: int


def millicores(quantity: str) -> Decimal:
    if quantity.endswith("m"):
        return Decimal(quantity[:-1])
    return Decimal(quantity) * 1000


def same_limit(left, right):
    return left == right or bool(left and right and millicores(left) == millicores(right))


class CatalogCPUClient:
    def __init__(self, kubeconfig: Path, context: str, dry_run=False):
        if not kubeconfig.is_absolute() or not context.startswith(CONTEXT_PREFIX) or not (
            context.endswith("_sre-bench-k656")
        ):
            raise ValueError("Expected the explicit K656 corvo-qa kubeconfig and context")
        self.command = ["kubectl", "--kubeconfig", str(kubeconfig), "--context", context, "--request-timeout=15s"]
        self.dry_run = dry_run

    def _run(self, *args) -> str:
        argv = [*self.command, *args]
        if "patch" in args:
            from .fence import run_write

            lane = Lane(args[args.index("--namespace") + 1].removeprefix("sre-bench-"))
            result = run_write(lane, argv, timeout=20)
        else:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        if result.returncode:
            raise RuntimeError("K656 Catalog endpoint rejected the operation")
        return result.stdout

    def read(self, lane: Lane) -> CatalogCPU:
        owner = self._run("get", "namespace", lane.namespace, "-o",
                          'jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}{.metadata.labels.sre-bench-lane}')
        if owner != f"true|k656|{lane.name}":
            raise PermissionError("Namespace is not owned by K656")
        # Project only fields relevant to the Catalog fault.
        fields = self._run("--namespace", lane.namespace, "get", "deployment", "product-catalog", "-o",
                           'jsonpath={.metadata.namespace}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
                           '{.metadata.uid}{"|"}{.metadata.resourceVersion}{"|"}{.status.readyReplicas}{"|"}'
                           '{range .spec.template.spec.containers[*]}{.name}{","}{.resources.requests.cpu}{","}'
                           '{.resources.limits.cpu}{","}{.resources.limits}{"\\n"}{end}')
        namespace, card, uid, revision, ready, rows = fields.split("|", 5)
        if namespace != lane.namespace or card != "k656":
            raise PermissionError("Catalog deployment is not owned by K656")
        for index, row in enumerate(rows.splitlines()):
            name, requested, limit, limits = row.split(",", 3)
            if name == "product-catalog":
                return CatalogCPU(uid, revision, int(ready or 0), requested, limit, bool(limits), index)
        raise RuntimeError("Catalog container not found")

    def change(self, lane: Lane, state: CatalogCPU, new_limit: str):
        prefix = f"/spec/template/spec/containers/{state.container_index}/resources/limits"
        operations = [
            {"op": "test", "path": "/metadata/uid", "value": state.uid},
            {"op": "test", "path": "/metadata/resourceVersion", "value": state.revision},
        ]
        if state.cpu_limit:
            operations.append({"op": "test", "path": prefix + "/cpu", "value": state.cpu_limit})
        if new_limit and not state.has_limits:
            operations.append({"op": "add", "path": prefix, "value": {"cpu": new_limit}})
        elif new_limit:
            operations.append({"op": "add", "path": prefix + "/cpu", "value": new_limit})
        elif state.cpu_limit:
            operations.append({"op": "remove", "path": prefix + "/cpu"})
        else:
            return
        args = ["--namespace", lane.namespace, "patch", "deployment", "product-catalog", "--type=json",
                "--patch", json.dumps(operations), "-o", "name"]
        if self.dry_run:
            args.append("--dry-run=server")
        self._run(*args)


def restore_candidate(client, journal, lane, run_id):
    """Reverse an interrupted candidate before the ordinary R06 fault restore."""
    facts = {event["kind"]: event["payload"] for event in journal.events(run_id)}
    intent = facts.get("candidate_cpu_intent")
    if intent is None or "candidate_cpu_restored" in facts:
        return
    active = client.read(lane)
    if (intent["lane"] != lane.name or active.uid != intent["uid"]
            or active.cpu_request != intent["request"]):
        raise RuntimeError("Catalog identity or CPU request changed during candidate validation")
    if active.cpu_limit != intent["previous"]:
        if not (active.cpu_limit == intent["target"] or (
            active.cpu_limit and intent["target"]
            and millicores(active.cpu_limit) == millicores(intent["target"])
        )):
            raise RuntimeError("Catalog CPU limit changed outside the candidate")
        client.change(lane, active, intent["previous"])
    journal.append(run_id, "candidate_cpu_restored", lane=lane.name)


class CatalogCPUFault:
    def __init__(self, client: CatalogCPUClient, journal):
        self.client = client
        self.journal = journal

    def _stored(self, run_id, lane):
        return next((event["payload"] for event in self.journal.events(run_id)
                     if event["kind"] == "catalog_cpu_saved" and event["payload"]["lane"] == lane.name), None)

    def prepare_healthy(self, lane: Lane, run_id: str, cap: int):
        active = self.client.read(lane)
        if (type(cap) is not int or cap <= 0 or not active.ready or not active.cpu_request
                or cap < millicores(active.cpu_request)):
            raise ValueError("A ready Catalog and a finite healthy CPU cap are required")
        if any(event["kind"] == "catalog_healthy_cpu_intent" for event in self.journal.events(run_id)):
            raise RuntimeError("This run already set up its healthy Catalog cap")
        target = f"{cap}m"
        self.journal.append(run_id, "catalog_healthy_cpu_intent", lane=lane.name, uid=active.uid,
                            previous=active.cpu_limit, target=target, request=active.cpu_request)
        if not same_limit(active.cpu_limit, target):
            self.client.change(lane, active, target)

    def confirm_healthy_cap(self, lane: Lane, run_id: str):
        intent = self._healthy_intent(run_id)
        if intent is None:
            raise RuntimeError("Healthy Catalog cap has not been recorded")
        active = self._healthy_state(lane, intent)
        if not active.ready or not same_limit(active.cpu_limit, intent["target"]):
            raise RuntimeError("Catalog is not ready under the declared healthy CPU cap")
        self.journal.append(run_id, "catalog_healthy_cpu_confirmed", lane=lane.name,
                            cap=active.cpu_limit, uid=active.uid)

    def restore_healthy(self, lane: Lane, run_id: str):
        intent = self._healthy_intent(run_id)
        if intent is None:
            return
        active = self._healthy_state(lane, intent)
        original = intent["previous"]
        if not same_limit(active.cpu_limit, original):
            if not same_limit(active.cpu_limit, intent["target"]):
                raise RuntimeError("Catalog CPU limit changed outside the healthy setup")
            self.client.change(lane, active, original)
            active = self._healthy_state(lane, intent)
        if not same_limit(active.cpu_limit, original):
            raise RuntimeError("Catalog CPU limit did not return to its pre-run value")
        self.journal.append(run_id, "catalog_healthy_cpu_restored", lane=lane.name, uid=active.uid,
                            cap=intent["target"], previous=original or None, observed=active.cpu_limit or None)

    def _healthy_intent(self, run_id):
        return next((event["payload"] for event in self.journal.events(run_id)
                     if event["kind"] == "catalog_healthy_cpu_intent"), None)

    def _healthy_state(self, lane, intent):
        active = self.client.read(lane)
        if (lane.name, active.uid, active.cpu_request) != (intent["lane"], intent["uid"], intent["request"]):
            raise RuntimeError("Catalog identity or CPU request changed during healthy setup")
        return active

    def inject(self, lane: Lane, run_id: str, intensity: int):
        if type(intensity) is not int or intensity not in {60, 150, 200, 300}:
            raise ValueError("CPU limit is outside the allowed R06 variant")
        active = self.client.read(lane)
        if not active.ready and not self.client.dry_run:
            raise RuntimeError("A ready Catalog baseline is required")
        if not active.cpu_request or millicores(active.cpu_request) >= intensity:
            raise RuntimeError("R06 cap must be higher than the Catalog CPU request")
        saved = self._stored(run_id, lane)
        target = f"{intensity}m"
        if saved is None:
            healthy = self._healthy_intent(run_id)
            if healthy is not None and (
                (lane.name, active.uid, active.cpu_request) != (healthy["lane"], healthy["uid"], healthy["request"])
                or not same_limit(active.cpu_limit, healthy["target"])
            ):
                raise RuntimeError("Catalog no longer has the declared healthy CPU cap")
            if active.cpu_limit and millicores(active.cpu_limit) <= intensity:
                raise ValueError("R06 must lower the Catalog CPU cap")
            saved = {"lane": lane.name, "previous": asdict(active), "target": target}
            self.journal.append(run_id, "catalog_cpu_saved", **saved)
        self._expected(active, saved, target)
        if active.cpu_limit != target:
            self.client.change(lane, active, target)
        self.journal.append(run_id, "catalog_cpu_applied", lane=lane.name, dry_run=self.client.dry_run)

    def restore(self, lane: Lane, run_id: str):
        saved = self._stored(run_id, lane)
        if saved is None:
            return
        restore_candidate(self.client, self.journal, lane, run_id)
        active = self.client.read(lane)
        self._expected(active, saved, saved["target"])
        original = saved["previous"]["cpu_limit"]
        if active.cpu_limit != original:
            self.client.change(lane, active, original)
        self.journal.append(run_id, "catalog_cpu_restored", lane=lane.name, dry_run=self.client.dry_run)

    @staticmethod
    def _expected(active, saved, target):
        if active.uid != saved["previous"]["uid"] or target != saved["target"] or (
            active.cpu_limit not in {saved["previous"]["cpu_limit"], target}
        ):
            raise RuntimeError("Catalog ownership or CPU limit changed outside this fault")
