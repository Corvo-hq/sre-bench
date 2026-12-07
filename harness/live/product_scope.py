"""Lease-fenced production observation window and read-only upstream identity."""
from contextlib import contextmanager, ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile
import time
from urllib.parse import urlencode, urlsplit

from .product_kube import KubeError, KubernetesScope, MAX_BODY

ROOT = Path(__file__).resolve().parents[2]
OBSERVER_NS = "sre-bench-product-observation"
OBSERVER = "lane-01-observer"


@contextmanager
def forward(kube, namespace, target, port):
    with TemporaryFile() as output:
        child = subprocess.Popen([*kube, "-n", namespace, "port-forward", "--address", "127.0.0.1",
                                  target, f":{port}"], stdout=output, stderr=output)
        try:
            until = time.monotonic() + 15
            while time.monotonic() < until and child.poll() is None:
                data = os.pread(output.fileno(), 16384, 0)
                match = re.search(rb"Forwarding from 127\.0\.0\.1:(\d+) -> ", data)
                if match:
                    yield int(match[1])
                    return
                time.sleep(0.2)
            raise RuntimeError(f"Could not open the {target} port-forward")
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def request(kube, *args, body=None):
    result = subprocess.run([*kube, *args], capture_output=True, text=True, input=body, timeout=100)
    if result.returncode:
        raise RuntimeError(f"Kubernetes {args[args.index('-n') + 2] if '-n' in args else args[0]} failed")
    return result.stdout


class KubectlReader:
    """Use the GKE DNS endpoint with an explicitly impersonated lane reader."""

    def __init__(self, kube, namespace, name):
        self.command = (*kube, f"--as=system:serviceaccount:{namespace}:{name}")
        self.namespace = namespace

    def __call__(self, path, params, *, watch=False, text=False):
        if f"/namespaces/{self.namespace}/" not in path:
            raise KubeError(404)
        target = path + ("?" + urlencode(params) if params else "")
        try:
            result = subprocess.run([*self.command, "get", "--raw", target, "--request-timeout=10s"],
                                    capture_output=True, timeout=13)
        except subprocess.TimeoutExpired:
            raise KubeError(502) from None
        if result.returncode:
            codes = {b"(NotFound)": 404, b"(Gone)": 410, b"(TooManyRequests)": 429}
            raise KubeError(next((code for phrase, code in codes.items() if phrase in result.stderr), 502))
        if len(result.stdout) > MAX_BODY:
            raise KubeError(502)
        if text:
            return result.stdout.decode()
        if watch:
            return [json.loads(line) for line in result.stdout.splitlines()[:200]]
        return json.loads(result.stdout)


def window(kube, bounds, check, *, prior=None):
    args = (*kube, "-n", OBSERVER_NS)
    target = "deployment/" + OBSERVER
    state = json.loads(request(args, "get", target, "-o", "json"))
    pod = state["spec"]["template"]["spec"]
    source = ROOT / "infra/product-observation"
    files = [source / "server.py", source / "scope.py", source.parent / "telemetry_redaction.py"]
    digest = sha256("\0".join(file.read_text() for file in files).encode()).hexdigest()[:16]
    if {volume.get("configMap", {}).get("name") for volume in pod["volumes"]} != {f"{OBSERVER}-{digest}"}:
        raise RuntimeError("Live observer source differs from the merged lane-01 observer")
    env = pod["containers"][0]["env"]
    indexes = {entry["name"]: index for index, entry in enumerate(env)}
    names = ("RUN_START", "RUN_END")
    old = tuple(int(env[indexes[name]]["value"]) for name in names)
    if prior is not None and old != prior:
        raise RuntimeError("Observer window changed during the formal run")
    if bounds != old:
        patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": state["metadata"]["resourceVersion"]}]
        for name, value in zip(names, bounds, strict=True):
            patch.append({"op": "replace", "path": f"/spec/template/spec/containers/0/env/{indexes[name]}/value",
                          "value": str(value)})
        check()
        request(args, "patch", target, "--type=json", "-p", json.dumps(patch))
    return old


@contextmanager
def reader(kube, lane, run, check):
    namespace = lane.namespace
    name = "sre-bench-product-" + run[:16]
    args = (*kube, "-n", namespace)
    meta = {"namespace": namespace, "name": name, "labels": {"sre-bench": "true"}}
    read = ["get", "list", "watch"]
    rules = [
        {"apiGroups": [""], "resources": ["pods", "services", "endpoints", "events"], "verbs": read},
        {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
        {"apiGroups": ["apps"], "resources": ["deployments", "replicasets", "statefulsets", "daemonsets"],
         "verbs": read},
        {"apiGroups": ["events.k8s.io"], "resources": ["events"], "verbs": read},
        {"apiGroups": ["autoscaling"], "resources": ["horizontalpodautoscalers"], "verbs": read},
        {"apiGroups": ["discovery.k8s.io"], "resources": ["endpointslices"], "verbs": read},
    ]
    documents = [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": meta, "automountServiceAccountToken": False},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": meta, "rules": rules},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": meta,
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name},
         "subjects": [{"kind": "ServiceAccount", "namespace": namespace, "name": name}]},
    ]
    with ExitStack() as stack:
        for obj in documents:
            check()
            request(args, "create", "-f", "-", body=json.dumps(obj))

            def delete(kind=obj["kind"]):
                check()
                request(args, "delete", kind, name, "--ignore-not-found", "--wait=false")

            stack.callback(delete)
        yield KubectlReader(kube, namespace, name)


@contextmanager
def product_scope(kube, lane, run, journal, check):
    if lane.name != "lane-01":
        raise ValueError("The deployed observer currently isolates lane-01 only")
    start = int(time.time()) - 30
    bounds = (start, start + 3600)
    with ExitStack() as stack:
        fetch = stack.enter_context(reader(kube, lane, run, check))
        old = window(kube, bounds, check)
        stack.callback(window, kube, old, check, prior=bounds)
        journal.append(run, "product_observer_window", start=bounds[0], end=bounds[1], previous=old)
        request((*kube, "-n", OBSERVER_NS), "rollout", "status", "deployment/" + OBSERVER, "--timeout=90s")
        port = stack.enter_context(forward(kube, OBSERVER_NS, "deployment/" + OBSERVER, 8080))
        scope = KubernetesScope(lane, start=bounds[0], end=bounds[1], fetch=fetch, check=check)
        selector = f"/apis/apps/v1/namespaces/{lane.namespace}/deployments/product-catalog"
        _, data = scope.query(urlsplit(selector))
        if json.loads(data)["metadata"]["name"] != "product-catalog":
            raise RuntimeError("Live Catalog deployment did not pass the read-only projection")
        yield port, scope
