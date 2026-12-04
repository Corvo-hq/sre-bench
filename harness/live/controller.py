"""Publish idempotent lifecycle requests for the synthetic workload generation."""
import re
import socket
import time
from urllib.error import URLError
from urllib.request import urlopen
from uuid import uuid4

if __package__:
    from .api import CONTROL, REQUEST, STATUS, read, resource, update
else:
    from api import CONTROL, REQUEST, STATUS, read, resource, update

WORKLOADS = ("frontend-proxy", "checkout", "product-catalog", "shipping", "quote", "payment",
             "payment-mock", "accounting", "astronomy-db", "kafka", "valkey-cart")
SERVICES = {"astronomy-db": 5432, "kafka": 9092, "valkey-cart": 6379, "frontend-proxy": 8080,
            "quote": 8080, "payment-mock": 8080}
REQUEST_ID = re.compile(r"[a-zA-Z0-9:_-]{1,160}")
GENERATION = re.compile(r"[0-9a-f]{32}")


def verify():
    checks = {}
    for workload in WORKLOADS:
        obj = resource(workload, deployment=True)
        status = obj.get("status", {})
        desired = obj["spec"].get("replicas", 1)
        if not desired or status.get("observedGeneration") != obj["metadata"]["generation"] or (
            status.get("readyReplicas") != desired or status.get("updatedReplicas") != desired
        ):
            raise RuntimeError(f"Unready workload: {workload}")
        checks[workload] = {container["name"]: container["image"]
                            for container in obj["spec"]["template"]["spec"]["containers"]}
    for service, port in SERVICES.items():
        with socket.create_connection((service, port), timeout=2):
            pass
    return checks


def verify_mocks(generation):
    import json

    for service in ("payment-mock", "quote"):
        with urlopen(f"http://{service}:8080/ready", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError(f"Unready fixture: {service}")
    with urlopen("http://payment-mock:8080/transactions", timeout=4) as response:
        raw = response.read(8_000_001)
        if len(raw) > 8_000_000:
            raise RuntimeError("Payment fixture history exceeds the verifier bound")
        prefixes = tuple(tenant + generation[:8] for tenant in ("6546560a", "6546560b"))
        if any(receipt[0].startswith(prefixes) for receipt in json.loads(raw)):
            raise RuntimeError("The payment fixture namespace is already in use")


def reconcile():
    request = read(resource(REQUEST), "request.json")
    if not request:
        return
    status_obj = resource(STATUS)
    previous = read(status_obj, "status.json") or {}
    key = request["key"]
    expires = request["deadline"]
    operation = request["op"]
    if REQUEST_ID.fullmatch(key) is None or operation not in {"reset", "cleanup"}:
        raise ValueError("Invalid lifecycle request")
    if previous.get("key") == key and previous.get("state") == "complete":
        return
    if time.time() >= expires:
        if previous.get("key") != key or previous.get("state") != "failed":
            update(status_obj, "status.json", {"key": key, "state": "failed", "reason": "deadline"})
        return
    if read(resource(CONTROL), "profile.json") is not None:
        raise RuntimeError("A fault profile still owns the lane")
    images = verify()
    generation = (request.get("generation") or uuid4().hex) if operation == "reset" else None
    checks = ["manifest", "probe_namespace", "service_connectivity"]
    if generation:
        if GENERATION.fullmatch(generation) is None:
            raise ValueError("Invalid generation")
        verify_mocks(generation)
        checks.append("mocks")
    updated = read(resource(REQUEST), "request.json")
    if updated != request or time.time() >= expires:
        return
    update(status_obj, "status.json", {
        "key": key, "state": "complete", "op": operation, "generation": generation,
        "traffic": request.get("traffic", "steady"),
        "activated_at": time.time(), "checks": checks,
        "images": images,
    })
    print(f"Completed {operation}", flush=True)


def main():
    while True:
        try:
            reconcile()
        except (OSError, RuntimeError, URLError, ValueError, KeyError) as error:
            print(f"Waiting for lifecycle prerequisites: {type(error).__name__}", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    main()
