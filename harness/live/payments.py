"""Install and route the D16 payment dependency proxy after a healthy smoke."""
import argparse
import json
from pathlib import Path

from injector.control import CONTROL, KubeConfigMaps, Lane

from .deploy import IMAGE, command, labels

APP = "sre-bench-payment-proxy"
ORIGIN = "sre-bench-payment-origin"
CODE = "sre-bench-payment-proxy-code"
PAYMENT = "payment-mock"
OLD = {"sre-bench-app": PAYMENT}
NEW = {"app": APP}


def payment_service(client, lane):
    fields = command(client, lane, ["get", "service", PAYMENT, "-o", "json"])
    obj = json.loads(fields)
    # The source Service selector is checked before proxy installation or route changes.
    retained = obj["metadata"]["labels"]
    if any(retained.get(key) != value for key, value in labels(lane).items()
           if key.startswith("sre-bench")) or obj["spec"]["selector"] not in [OLD, NEW]:
        raise PermissionError("Unexpected payment Service ownership or selector")
    return obj


def manifests(lane):
    def obj(version, kind, name, **body):
        return {"apiVersion": version, "kind": kind, "metadata": {
            "name": name, "namespace": lane.namespace, "labels": labels(lane),
        }, **body}

    ports = [{"port": 8080, "targetPort": 8080}]
    return [
        obj("v1", "ConfigMap", CODE, data={
            "payment_proxy.py": Path(__file__).with_name("payment_proxy.py").read_text(),
        }),
        obj("v1", "Service", ORIGIN, spec={"selector": OLD, "ports": ports}),
        obj("v1", "Service", APP, spec={"selector": NEW, "ports": ports}),
        obj("apps/v1", "Deployment", APP, spec={
            "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": NEW},
            "template": {
                "metadata": {"labels": labels(lane) | NEW},
                "spec": {
                    "automountServiceAccountToken": False, "enableServiceLinks": False,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [{
                        "name": APP, "image": IMAGE, "command": ["python", "-Bu", "/app/payment_proxy.py"],
                        "readinessProbe": {"httpGet": {"port": 8080, "path": "/ready"}, "periodSeconds": 3},
                        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]}},
                        "volumeMounts": [{"name": "code", "mountPath": "/app", "readOnly": True},
                                         {"name": "fault", "mountPath": "/fault", "readOnly": True}],
                        "resources": {"requests": {"cpu": "25m", "memory": "32Mi"},
                                      "limits": {"cpu": "200m", "memory": "96Mi"}},
                    }],
                    "volumes": [{"name": "code", "configMap": {"name": CODE}},
                                {"name": "fault", "configMap": {"name": CONTROL,
                                 "items": [{"key": "profile.json", "path": "profile.json"}]}}],
                },
            },
        }),
    ]


def route(client, lane, target):
    svc = payment_service(client, lane)
    current = svc["spec"]["selector"]
    if current != target:
        patch = [
            {"op": "test", "path": "/metadata/resourceVersion", "value": svc["metadata"]["resourceVersion"]},
            {"op": "test", "path": "/spec/selector", "value": current},
            {"op": "replace", "path": "/spec/selector", "value": target},
        ]
        command(client, lane, ["patch", "service", PAYMENT, "--type=json", "-p", json.dumps(patch), "-o", "name"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("operation", choices=["install", "connect", "disconnect"])
    args = parser.parse_args()
    client = KubeConfigMaps(args.kubeconfig, args.context, writable=True)
    payment_service(client, args.lane)
    if args.operation == "install":
        for item in manifests(args.lane):
            current = command(client, args.lane, ["get", item["kind"], item["metadata"]["name"],
                "--ignore-not-found", "-o", 'jsonpath={.metadata.labels.app\\.kubernetes\\.io/managed-by}'])
            if current and current != labels(args.lane)["app.kubernetes.io/managed-by"]:
                raise PermissionError("Unexpected existing resource")
        print(command(client, args.lane, ["apply", "-f", "-", "-o", "name"],
            {"apiVersion": "v1", "kind": "List", "items": manifests(args.lane)}))
    elif args.operation == "connect":
        command(client, args.lane, ["rollout", "status", f"deploy/{APP}", "--timeout=20s"])
        if client.read(args.lane)[1] is not None:
            raise RuntimeError("Clear the fault profile before connecting the proxy")
        route(client, args.lane, NEW)
    else:
        route(client, args.lane, OLD)


if __name__ == "__main__":
    main()
