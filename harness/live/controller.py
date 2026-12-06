"""Publish idempotent lifecycle requests for the synthetic workload generation."""
from http.client import HTTPException, HTTPSConnection
import json
from pathlib import Path
import re
import socket
import ssl
import time
from urllib.request import urlopen
from uuid import uuid4

if __package__:
    from .api import CONTROL, NAMESPACE, REQUEST, STATUS, read, resource, update
else:
    from api import CONTROL, NAMESPACE, REQUEST, STATUS, read, resource, update

WORKLOADS = ("frontend-proxy", "checkout", "product-catalog", "shipping", "quote", "payment",
             "payment-mock", "accounting", "astronomy-db", "kafka", "valkey-cart")
SERVICES = {"kafka": 9092, "valkey-cart": 6379, "frontend-proxy": 8080,
            "quote": 8080, "payment-mock": 8080}
STATUS_HOST = "sre-bench-cpu.sre-bench-observability.svc"
STATUS_CA = Path("/workload-status/ca/ca.pem")
STATUS_TOKEN = Path("/workload-status/identity/token")
REQUEST_ID = re.compile(r"[a-zA-Z0-9:_-]{1,160}")
GENERATION = re.compile(r"[0-9a-f]{32}")


def verify():
    checks = {}
    connection = HTTPSConnection(STATUS_HOST, 8443, timeout=3, context=ssl.create_default_context(cafile=STATUS_CA))
    try:
        for workload in WORKLOADS:
            connection.request("GET", f"/v1/workloads/{workload}",
                               headers={"Authorization": "Bearer " + STATUS_TOKEN.read_text().strip()})
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Workload status unavailable: {workload} ({response.status})")
            obj = json.load(response)
            metadata, spec, status = obj["metadata"], obj["spec"], obj["status"]
            if (metadata["namespace"], metadata["name"]) != (NAMESPACE, workload):
                raise RuntimeError(f"Unexpected workload identity: {workload}")
            desired = spec["replicas"]
            if not desired or status.get("observedGeneration") != metadata["generation"] or (
                status.get("readyReplicas") != desired or status.get("updatedReplicas") != desired
            ):
                raise RuntimeError(f"Unready workload: {workload}")
            checks[workload] = {container["name"]: container["image"]
                                for container in spec["template"]["spec"]["containers"]}
    finally:
        connection.close()
    for service, port in SERVICES.items():
        try:
            with socket.create_connection((service, port), timeout=2):
                pass
        except OSError as error:
            raise RuntimeError(f"Unreachable lane Service: {service}:{port}") from error
    return checks


def verify_mocks():
    for service in ("payment-mock", "quote"):
        with urlopen(f"http://{service}:8080/ready", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError(f"Unready fixture: {service}")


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
        if previous.get("key") != key or previous.get("deadline") != expires or previous.get("state") != "failed":
            update(status_obj, "status.json",
                   {"key": key, "state": "failed", "reason": "deadline", "deadline": expires})
        return
    if read(resource(CONTROL), "profile.json") is not None:
        raise RuntimeError("A fault profile still owns the lane")
    images = verify()
    generation = (request.get("generation") or uuid4().hex) if operation == "reset" else None
    checks = ["manifest", "probe_namespace", "service_connectivity"]
    if generation:
        if GENERATION.fullmatch(generation) is None:
            raise ValueError("Invalid generation")
        verify_mocks()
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
        except (OSError, RuntimeError, HTTPException, ValueError, KeyError) as error:
            print(f"Waiting for lifecycle prerequisites: {error}", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    main()
