"""Install owned, namespaced K656 lifecycle and observation components."""
import argparse
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import subprocess

from harness.lanes import LIFECYCLE_REQUEST, LIFECYCLE_STATUS
from injector.control import CONTROL, OBSERVATIONS

from .api import LEGACY_EVIDENCE, OBSERVER_EVIDENCE

SOURCE = Path(__file__).parent
MANAGER = "sre-bench-harness"
CODE = "sre-bench-harness-runtime"
IMAGE = "docker.io/library/python:3.13.9-alpine@sha256:e5fa639e49b85986c4481e28faa2564b45aa8021413f31026c3856e5911618b1"
DATA = {
    CONTROL: {"profile.json": "null"}, OBSERVATIONS: {"windows.json": "[]"},
    LIFECYCLE_REQUEST: {"request.json": "null"}, LIFECYCLE_STATUS: {"status.json": "null"},
}


def labels(lane):
    return {"sre-bench": "true", "sre-bench-card": "k656", "sre-bench-lane": lane.name,
            "app.kubernetes.io/managed-by": MANAGER}


def runtime_code():
    code = {name: (SOURCE / name).read_text() for name in ("api.py", "controller.py", "probe.py")}
    code["otlp.py"] = (SOURCE.parents[1] / "infra" / "otlp.py").read_text()
    return code


def runtime_digest(code):
    return sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()


def manifest(lane, api_networks, *, observer=False):
    def obj(version, kind, name, **body):
        return {"apiVersion": version, "kind": kind, "metadata": {
            "name": name, "namespace": lane.namespace, "labels": labels(lane),
        }, **body}

    code = runtime_code()
    digest = runtime_digest(code)
    output = [obj("v1", "ConfigMap", CODE, data=code)]
    evidence = OBSERVER_EVIDENCE if observer else LEGACY_EVIDENCE
    for name, script, reads, writes in (
        ("sre-bench-lifecycle", "controller.py", [CONTROL, LIFECYCLE_REQUEST], [LIFECYCLE_STATUS]),
        ("sre-bench-publisher", "probe.py", [LIFECYCLE_STATUS, evidence], [OBSERVATIONS]),
    ):
        selector = {"app": name}
        env = [{"name": "LANE", "value": lane.name}]
        mounts = [{"name": "code", "mountPath": "/app", "readOnly": True}]
        volumes = [{"name": "code", "configMap": {"name": CODE}}]
        if script == "probe.py":
            env.append({"name": "EVIDENCE_CONFIGMAP", "value": evidence})
        else:
            mounts.extend([
                {"name": "workload-status-ca", "mountPath": "/workload-status/ca", "readOnly": True},
                {"name": "workload-status-identity", "mountPath": "/workload-status/identity", "readOnly": True},
            ])
            volumes.extend([
                {"name": "workload-status-ca", "configMap": {"name": "sre-bench-gateway-ca",
                                                            "items": [{"key": "ca.pem", "path": "ca.pem"}]}},
                {"name": "workload-status-identity", "projected": {"sources": [{"serviceAccountToken": {
                    "audience": "sre-bench-observer", "expirationSeconds": 3600, "path": "token",
                }}]}},
            ])
        output.extend([
            obj("v1", "ServiceAccount", name),
            obj("rbac.authorization.k8s.io/v1", "Role", name, rules=[
                {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get"], "resourceNames": reads},
                {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "update"],
                 "resourceNames": writes},
            ]),
            obj("rbac.authorization.k8s.io/v1", "RoleBinding", name, subjects=[
                {"kind": "ServiceAccount", "name": name, "namespace": lane.namespace},
            ], roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name}),
            obj("apps/v1", "Deployment", name, spec={
                "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": selector},
                "template": {
                    "metadata": {"labels": labels(lane) | selector,
                                 "annotations": {"sre-bench-runtime-sha256": digest}},
                    "spec": {
                        "serviceAccountName": name, "enableServiceLinks": False,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                            "seccompProfile": {"type": "RuntimeDefault"}},
                        "containers": [{
                            "name": name, "image": IMAGE, "command": ["python", "-Bu", f"/app/{script}"],
                            "env": env,
                            "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                                "capabilities": {"drop": ["ALL"]}},
                            "volumeMounts": mounts,
                            "resources": {"requests": {"cpu": "20m", "memory": "32Mi"},
                                          "limits": {"cpu": "250m", "memory": "128Mi"}},
                        }],
                        "volumes": volumes,
                    },
                },
            }),
        ])
    output.append(obj("networking.k8s.io/v1", "NetworkPolicy", "sre-bench-harness-api", spec={
        "podSelector": {"matchExpressions": [{"key": "app", "operator": "In",
                                                "values": ["sre-bench-lifecycle", "sre-bench-publisher"]}]},
        "policyTypes": ["Egress"],
        "egress": [{"to": [{"ipBlock": {"cidr": str(network)}} for network in api_networks],
                    "ports": [{"protocol": "TCP", "port": 443}]}],
    }))
    return output


def command(client, lane, args, obj=None, *, timeout=30):
    from injector.fence import run_write

    argv = [*client.command, "--namespace", lane.namespace, *args]
    if args[0] in {"get", "logs"} or args[:2] == ["rollout", "status"]:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    else:
        result = run_write(lane, argv, input=json.dumps(obj) if obj is not None else None, timeout=timeout)
    if result.returncode:
        raise RuntimeError("K656 deployment command failed for " + " ".join(args[:3]) + ": " + result.stderr.strip())
    return result.stdout


def wait_ready(client, lane, workload):
    for attempt in range(6):
        try:
            command(client, lane, ["rollout", "status", f"deploy/{workload}", "--timeout=12s"])
            return
        except RuntimeError:
            if attempt == 5:
                raise


def refresh_publisher(client, lane):
    """Update only the owned publisher code and restart its deployment under the lane fence."""
    def owned(kind, name):
        item = json.loads(command(client, lane, ["get", kind, name, "-o", "json"]))
        current = item["metadata"]["labels"]
        if any(current.get(key) != value for key, value in labels(lane).items()):
            raise PermissionError(f"Unexpected owner for {kind}/{name}")
        return item

    config = owned("configmap", CODE)
    deployment = owned("deployment", "sre-bench-publisher")
    original = dict(config["data"])
    annotations = deployment["spec"]["template"]["metadata"]["annotations"]
    key = "sre-bench-runtime-sha256"
    previous_digest = annotations[key]
    source = runtime_code()
    desired = original | {name: source[name] for name in ("probe.py", "otlp.py")}
    digest = runtime_digest(desired)

    def update_code(data, expected):
        item = owned("configmap", CODE)
        if item["data"] != expected:
            raise RuntimeError("Publisher ConfigMap changed during update")
        item["data"] = data
        command(client, lane, ["replace", "-f", "-", "-o", "name"], item)

    def restart(value, expected):
        item = owned("deployment", "sre-bench-publisher")
        metadata = item["metadata"]
        checks = [{"op": "test", "path": f"/metadata/{key}", "value": metadata[key]}
                  for key in ("uid", "resourceVersion")]
        path = f"/spec/template/metadata/annotations/{key}"
        checks.extend([{"op": "test", "path": path, "value": expected},
                       {"op": "replace", "path": path, "value": value}])
        command(client, lane, ["patch", "deployment", "sre-bench-publisher", "--type=json",
                               "-p", json.dumps(checks), "-o", "name"])

    if desired == original and previous_digest == digest:
        return digest
    update_code(desired, original)
    try:
        restart(digest, previous_digest)
        wait_ready(client, lane, "sre-bench-publisher")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        update_code(original, desired)
        current = owned("deployment", "sre-bench-publisher")["spec"]["template"]["metadata"]["annotations"][key]
        if current != previous_digest:
            restart(previous_digest, digest)
        wait_ready(client, lane, "sre-bench-publisher")
        raise
    return digest


def install(client, lane, api_networks, *, observer=False):
    selector = "jsonpath={.metadata.labels.sre-bench}{'|'}{.metadata.labels.sre-bench-card}{'|'}{.metadata.labels.sre-bench-lane}"
    selector = selector.replace("'", '"')
    namespace = command(client, lane, ["get", "namespace", lane.namespace, "-o", selector])
    if namespace != f"true|k656|{lane.name}":
        raise PermissionError("Namespace does not belong to the K656 lane")
    resources = manifest(lane, api_networks, observer=observer)
    evidence = OBSERVER_EVIDENCE if observer else LEGACY_EVIDENCE
    for name, data in (DATA | {evidence: {"evidence.json": "{}"}}).items():
        previous = command(client, lane, ["get", "configmap", name, "--ignore-not-found", "-o",
            selector + '{"|"}{.metadata.labels.sre-bench\\.corvo\\.dev/lane}'])
        if not previous:
            command(client, lane, ["create", "-f", "-", "-o", "name"], {
                "apiVersion": "v1", "kind": "ConfigMap",
                "metadata": {"name": name, "namespace": lane.namespace, "labels": labels(lane)}, "data": data,
            })
        else:
            owned, card, current, legacy = previous.split("|")
            if (owned, card) != ("true", "k656") or (current or legacy) != lane.name:
                raise PermissionError("Refusing to adopt a ConfigMap from another owner")
            command(client, lane, ["label", "configmap", name, *[f"{k}={v}" for k, v in labels(lane).items()],
                                   "--overwrite"])
    for item in resources:
        previous = command(client, lane, ["get", item["kind"], item["metadata"]["name"], "--ignore-not-found",
                                           "-o", selector + '{"|"}{.metadata.labels.app\\.kubernetes\\.io/managed-by}'])
        if previous and previous != f"true|k656|{lane.name}|{MANAGER}":
            raise PermissionError("Refusing to replace a resource from another owner")
    print(command(client, lane, ["apply", "-f", "-", "-o", "name"],
                  {"apiVersion": "v1", "kind": "List", "items": resources}), end="")


def ip_network(value):
    address = ipaddress.IPv4Address(value)
    if not address.is_private:
        raise argparse.ArgumentTypeError("A private IPv4 API address is required")
    return ipaddress.IPv4Network(f"{address}/32")
