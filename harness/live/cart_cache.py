"""Provision the two bounded Valkey version caches for the Cart fixture."""
import argparse
from pathlib import Path

from injector.control import KubeConfigMaps, Lane

from .deploy import MANAGER, command, labels, wait_ready

IMAGE = "ghcr.io/valkey-io/valkey:9.0.4-alpine3.23@sha256:107b203169a20ef7c87548c157f4e4a833dbbbd20fefd3a26740b7f98ac80216"
NAMES = {tenant: f"sre-bench-cart-version-{tenant}" for tenant in ("a", "b")}


def objects(lane, name):
    def obj(version, kind, spec):
        return {"apiVersion": version, "kind": kind, "metadata": {
            "name": name, "namespace": lane.namespace, "labels": labels(lane),
        }, "spec": spec}

    selector = {"app": name}
    return [
        obj("v1", "Service", {"selector": selector, "ports": [{"port": 6379}]}),
        obj("apps/v1", "Deployment", {
            "replicas": 1, "selector": {"matchLabels": selector}, "strategy": {"type": "Recreate"},
            "template": {
                "metadata": {"labels": labels(lane) | selector},
                "spec": {
                    "automountServiceAccountToken": False, "enableServiceLinks": False,
                    "securityContext": {"runAsUser": 65534, "runAsNonRoot": True,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [{
                        "name": name, "image": IMAGE,
                        "command": ["valkey-server", "--save", "", "--appendonly", "no", "--maxmemory", "8mb",
                                    "--maxmemory-policy", "volatile-lru", "--protected-mode", "no"],
                        "readinessProbe": {"exec": {"command": ["valkey-cli", "ping"]}, "periodSeconds": 3},
                        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]}},
                        "resources": {"requests": {"cpu": "10m", "memory": "12Mi"},
                                      "limits": {"cpu": "150m", "memory": "32Mi"}},
                    }],
                },
            },
        }),
    ]


def install(client, lane):
    if client.read(lane)[1] is not None:
        raise RuntimeError("Clear the fault profile before adding fixture caches")
    path = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
            r'{.metadata.labels.sre-bench-lane}{"|"}{.metadata.labels.app\.kubernetes\.io/managed-by}')
    resources = [obj for name in NAMES.values() for obj in objects(lane, name)]
    for obj in resources:
        owner = command(client, lane, ["get", obj["kind"], obj["metadata"]["name"],
                                      "--ignore-not-found", "-o", path])
        if owner and owner != f"true|k656|{lane.name}|{MANAGER}":
            raise PermissionError("Unexpected Cart version cache owner")
    command(client, lane, ["apply", "-f", "-", "-o", "name"],
            {"apiVersion": "v1", "kind": "List", "items": resources})
    for name in NAMES.values():
        wait_ready(client, lane, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    args = parser.parse_args()
    install(KubeConfigMaps(args.kubeconfig, args.context, writable=True), args.lane)


if __name__ == "__main__":
    main()
