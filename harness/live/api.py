"""Small in-cluster client for lane-owned named objects."""
import json
import os
from pathlib import Path
import ssl
import urllib.request

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")
LANE = os.environ.get("LANE")
NAMESPACE = f"sre-bench-{LANE}"
CONTROL = "sre-bench-fault-control"
REQUEST = "sre-bench-lifecycle-request"
STATUS = "sre-bench-lifecycle-status"
OBSERVATIONS = "sre-bench-observations"
LEGACY_EVIDENCE = "sre-bench-ledger-evidence"
OBSERVER_EVIDENCE = "sre-bench-observer-evidence"
LEDGER = os.environ.get("EVIDENCE_CONFIGMAP", LEGACY_EVIDENCE)


def resource(name, *, deployment=False, obj=None):
    if (SA / "namespace").read_text() != NAMESPACE:
        raise RuntimeError("Service account namespace does not match the lane")
    base = ("apis/apps/v1" if deployment else "api/v1") + f"/namespaces/{NAMESPACE}"
    kind = "deployments" if deployment else "configmaps"
    request = urllib.request.Request(
        f"https://kubernetes.default.svc/{base}/{kind}/{name}",
        data=json.dumps(obj).encode() if obj is not None else None,
        headers={"Authorization": "Bearer " + (SA / "token").read_text(),
                 "Content-Type": "application/json"},
        method="PUT" if obj is not None else "GET",
    )
    with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=SA / "ca.crt"),
                                timeout=5) as response:
        value = json.load(response)
    metadata = value["metadata"]
    labels = metadata.get("labels", {})
    if (metadata["namespace"], metadata["name"]) != (NAMESPACE, name) or (
        labels.get("sre-bench"), labels.get("sre-bench-card"), labels.get("sre-bench-lane")
    ) != ("true", "k656", LANE):
        raise RuntimeError("Resource is outside controller ownership")
    return value


def read(obj, field, default=None):
    return json.loads(obj.get("data", {}).get(field, json.dumps(default)))


def update(obj, field, value):
    obj.setdefault("data", {})[field] = json.dumps(value, separators=(",", ":"), sort_keys=True)
    return resource(obj["metadata"]["name"], obj=obj)
