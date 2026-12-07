"""Allowlisted object fields for the native Kubernetes investigation tools."""
from datetime import datetime
import hmac
import re


DNS_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
QUANTITY = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,9})?(?:[numkKMGTPE]|[KMGTPE]i)?")
WORKLOADS = frozenset({
    "accounting", "ad", "astronomy-db", "cart", "checkout", "currency", "email",
    "frontend", "frontend-proxy", "fraud-detection", "image-provider", "kafka", "payment",
    "payment-mock", "product-catalog", "quote", "recommendation", "shipping", "valkey-cart",
})
APP_LABELS = ("app", "app.kubernetes.io/name", "app.kubernetes.io/component")
STABLE_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Service", "Endpoints"}
OPAQUE_KINDS = {"Pod", "ReplicaSet", "EndpointSlice", "Event", "HorizontalPodAutoscaler"}
CONDITION_TYPES = {"Available", "ContainersReady", "Initialized", "PodScheduled", "Progressing", "Ready",
                   "ReplicaFailure", "ScalingActive", "ScalingLimited", "AbleToScale"}
REASONS = {"BackOff", "CrashLoopBackOff", "ErrImagePull", "Failed", "FailedMount",
           "FailedScheduling", "ImagePullBackOff", "Killing", "OOMKilled", "Pulled", "ScalingReplicaSet",
           "Scheduled", "Started", "SuccessfulCreate", "SuccessfulDelete", "Unhealthy"}


def utc_stamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", value
    ):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except (ValueError, OverflowError):
        return None


def counts(source, names):
    return {name: source[name] for name in names
            if type(source.get(name)) is int and 0 <= source[name] <= 2**31 - 1}


def conditions(source):
    return [{"type": item["type"], "status": item["status"]}
            for item in source.get("conditions", [])[:24]
            if item.get("type") in CONDITION_TYPES and item.get("status") in {"True", "False", "Unknown"}]


def containers(source, owner):
    projected = []
    for entry in source.get("containers", [])[:32]:
        if entry.get("name") != owner:
            continue
        resources = {}
        for mode in ("requests", "limits"):
            quantities = entry.get("resources", {}).get(mode, {})
            resources[mode] = {key: value for key, value in quantities.items()
                               if key in {"cpu", "memory"} and isinstance(value, str) and QUANTITY.fullmatch(value)}
        # The typed Pod client requires image and name. The actual tag and digest stay private.
        projected.append({"name": owner, "image": "workload/" + owner, "resources": resources})
    return projected


class KubeProjection:
    def __init__(self, namespace, start, alias_key, allowed_workloads=WORKLOADS):
        if not allowed_workloads <= WORKLOADS:
            raise ValueError("Unknown workload in product inventory")
        self.namespace = namespace
        self.start = start
        self.alias_key = alias_key
        self.workloads = allowed_workloads

    def alias(self, kind, name):
        if kind in STABLE_KINDS:
            return name if name in self.workloads else None
        digest = hmac.digest(self.alias_key, f"{self.namespace}/{kind}/{name}".encode(), "sha256").hex()
        return f"{kind.lower()}-{digest[:24]}"

    def workload(self, kind, obj):
        meta = obj.get("metadata", {})
        name = meta.get("name", "")
        if meta.get("namespace") != self.namespace or not isinstance(name, str) or not DNS_NAME.fullmatch(name):
            return None
        if kind in STABLE_KINDS:
            return name if name in self.workloads else None
        if kind == "HorizontalPodAutoscaler":
            target = obj.get("spec", {}).get("scaleTargetRef", {})
            name = target.get("name")
            return name if target.get("kind") in STABLE_KINDS and name in self.workloads else None
        if kind == "EndpointSlice":
            service = meta.get("labels", {}).get("kubernetes.io/service-name")
            return service if service in self.workloads and name.startswith(service + "-") else None
        accepted = {"Pod": {"ReplicaSet", "StatefulSet", "DaemonSet"}, "ReplicaSet": {"Deployment"}}
        if kind in accepted:
            for ref in meta.get("ownerReferences", [])[:12]:
                owner = ref.get("name", "")
                if ref.get("controller") is not True or ref.get("kind") not in accepted[kind]:
                    continue
                if not isinstance(owner, str) or not DNS_NAME.fullmatch(owner) or not name.startswith(owner + "-"):
                    continue
                for workload in sorted(self.workloads, key=len, reverse=True):
                    if owner == workload or (kind == "Pod" and ref["kind"] == "ReplicaSet"
                                              and owner.startswith(workload + "-")):
                        return workload
        return None

    def object(self, api_version, kind, obj, now, resolve):
        meta = obj.get("metadata", {})
        raw_name = meta.get("name", "")
        spec, status = obj.get("spec", {}), obj.get("status", {})
        if meta.get("namespace") != self.namespace or not isinstance(raw_name, str) or not DNS_NAME.fullmatch(raw_name):
            return None
        projected = {"kind": kind, "apiVersion": api_version, "metadata": {
            "name": self.alias(kind, raw_name), "namespace": self.namespace}}
        if kind == "Event":
            return self.event(projected, obj, now, resolve)
        workload = self.workload(kind, obj)
        if workload is None:
            return None
        projected["metadata"].update(counts(meta, ("generation",)))
        projected["metadata"]["labels"] = dict.fromkeys(APP_LABELS, workload)
        if kind == "EndpointSlice":
            projected["metadata"]["labels"]["kubernetes.io/service-name"] = workload
        references = []
        for ref in meta.get("ownerReferences", [])[:12]:
            if ref.get("kind") in STABLE_KINDS | OPAQUE_KINDS:
                name = resolve(ref.get("kind"), ref.get("name"))
                if name and ref.get("controller") is True:
                    version = "apps/v1" if ref["kind"] in {"Deployment", "ReplicaSet", "StatefulSet", "DaemonSet"} else "v1"
                    uid = hmac.digest(self.alias_key, f"owner/{ref['kind']}/{name}".encode(), "sha256").hex()
                    references.append({"apiVersion": version, "kind": ref["kind"], "name": name,
                                       "uid": uid[:32], "controller": True})
        if references:
            projected["metadata"]["ownerReferences"] = references

        if kind == "Pod":
            projected["spec"] = {"containers": containers(spec, workload)}
            projected["status"] = {"conditions": conditions(status)}
            if status.get("phase") in {"Pending", "Running", "Succeeded", "Failed", "Unknown"}:
                projected["status"]["phase"] = status["phase"]
            projected["status"]["containerStatuses"] = []
            for item in status.get("containerStatuses", [])[:32]:
                if item.get("name") == workload:
                    container = {"name": workload, "image": "workload/" + workload,
                                 "imageID": "", "ready": item.get("ready") is True,
                                 "restartCount": counts(item, ("restartCount",)).get("restartCount", 0)}
                    for key in ("state", "lastState"):
                        states = item.get(key, {})
                        for state in ("running", "waiting", "terminated"):
                            if state in states:
                                entry = states[state]
                                facts = counts(entry, ("exitCode", "signal"))
                                if entry.get("reason") in REASONS:
                                    facts["reason"] = entry["reason"]
                                container[key] = {state: facts}
                    projected["status"]["containerStatuses"].append(container)
        elif kind in {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}:
            projected["spec"] = counts(spec, ("replicas",))
            projected["spec"]["selector"] = {"matchLabels": {"app": workload}}
            projected["spec"]["template"] = {"spec": {
                "containers": containers(spec.get("template", {}).get("spec", {}), workload)}}
            projected["status"] = counts(status, ("replicas", "readyReplicas", "availableReplicas",
                "unavailableReplicas", "updatedReplicas", "observedGeneration", "numberReady",
                "desiredNumberScheduled", "currentNumberScheduled", "numberAvailable"))
            projected["status"]["conditions"] = conditions(status)
        elif kind == "HorizontalPodAutoscaler":
            projected["spec"] = counts(spec, ("minReplicas", "maxReplicas"))
            projected["spec"]["scaleTargetRef"] = {
                "kind": spec["scaleTargetRef"]["kind"], "name": workload}
            projected["status"] = counts(status, ("currentReplicas", "desiredReplicas"))
        elif kind == "Service":
            projected["spec"] = {"selector": {"app": workload}, "ports": [
                counts(port, ("port", "targetPort")) for port in spec.get("ports", [])[:16]
                if counts(port, ("port",))]}
        elif kind == "Endpoints":
            projected["subsets"] = []
        elif kind == "EndpointSlice":
            projected["addressType"] = "IPv4"
            projected["endpoints"] = [{"addresses": [], "conditions": {"ready": endpoint.get(
                "conditions", {}).get("ready") is True}} for endpoint in obj.get("endpoints", [])[:128]]
        return projected

    def event(self, projected, obj, now, resolve):
        ref_field = "involvedObject" if projected["apiVersion"] == "v1" else "regarding"
        reference = obj.get(ref_field, {})
        stamp = obj.get("series", {}).get("lastObservedTime") or obj.get("lastTimestamp") or (
            obj.get("deprecatedLastTimestamp") or obj.get("eventTime") or obj["metadata"].get("creationTimestamp"))
        seen = utc_stamp(stamp)
        if seen is None or not self.start <= seen <= now or reference.get("namespace") != self.namespace:
            return None
        kind = reference.get("kind")
        name = resolve(kind, reference.get("name"))
        if name is None:
            return None
        reason = obj.get("reason") if obj.get("reason") in REASONS else "Observed"
        projected[ref_field] = {"kind": kind, "name": name, "namespace": self.namespace}
        projected["reason"] = reason
        projected["type"] = obj.get("type") if obj.get("type") in {"Normal", "Warning"} else "Normal"
        if ref_field == "involvedObject":
            projected["lastTimestamp"], projected["message"] = stamp, reason
            projected.update(counts(obj, ("count",)))
        else:
            projected["eventTime"], projected["note"] = stamp, reason
            projected["action"] = reason
            projected["reportingController"] = "sre-bench/observed"
            projected["reportingInstance"] = "sre-bench"
        return projected
