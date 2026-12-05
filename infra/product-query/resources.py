"""Render the private product telemetry endpoint with the pilot workload helpers."""

from pathlib import Path
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from render import (MOCK_IMAGE, OBS, config_map, config_volume, deployment, dns_rule,
                    mount, namespace_selector, network_policy, pin_documents,
                    place_on_observability_pool, resource, secured_namespace, service)

NAMESPACE = "sre-bench-product-query"
RUNNER_NAMESPACE = "sre-bench-product-runner"
NAME = "telemetry-reader"
API_SECRET = "sre-bench-product-query"
DB_SECRET = "sre-bench-product-clickhouse"
TLS_SECRET = "sre-bench-product-query-tls"
CA_SECRET = "sre-bench-product-query-issuer"
ROTATOR = "telemetry-reader-renew"
POLICY = "product-query-clickhouse"
CA = "telemetry-reader-ca"
HOST = f"{NAME}.{NAMESPACE}.svc.cluster.local"
RUNNER_LABELS = {"sre-bench-app": "product-runner"}
READER_LABELS = {"sre-bench-app": NAME}
SECURITY = {
    "runAsNonRoot": True, "runAsUser": 65534, "readOnlyRootFilesystem": True,
    "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}


def namespaces():
    yield secured_namespace(NAMESPACE, "restricted")
    yield secured_namespace(RUNNER_NAMESPACE, "restricted")


def documents(api_endpoints=()):
    yield config_map(NAME, NAMESPACE, {"server.py": Path(__file__).with_name("server.py").read_text()})
    yield service(NAME, NAMESPACE, [{"name": "https", "port": 443, "targetPort": 8443}])
    clickhouse_pods = {"clickhouse.altinity.com/chi": "signoz-clickhouse"}
    yield network_policy(NAMESPACE, "default-deny", {}, [], [dns_rule()])
    yield network_policy(RUNNER_NAMESPACE, "default-deny", {}, [], [dns_rule()])
    yield network_policy(NAMESPACE, NAME, READER_LABELS, [
        {"from": [{"namespaceSelector": namespace_selector(RUNNER_NAMESPACE),
                   "podSelector": {"matchLabels": RUNNER_LABELS}}],
         "ports": [{"port": 8443}]},
    ], [
        {"to": [{"namespaceSelector": namespace_selector(OBS),
                 "podSelector": {"matchLabels": clickhouse_pods}}],
         "ports": [{"port": 8123}]},
    ])
    yield resource("networking.k8s.io/v1", "NetworkPolicy", POLICY, OBS, spec={
        "podSelector": {"matchLabels": clickhouse_pods}, "policyTypes": ["Ingress"], "ingress": [
            {"from": [{"namespaceSelector": namespace_selector(NAMESPACE),
                       "podSelector": {"matchLabels": READER_LABELS}}], "ports": [{"port": 8123}]},
        ],
    })
    yield network_policy(RUNNER_NAMESPACE, "product-runner", RUNNER_LABELS, [], [
        {"to": [{"namespaceSelector": namespace_selector(NAMESPACE),
                 "podSelector": {"matchLabels": READER_LABELS}}], "ports": [{"port": 8443}]},
    ])
    probe = {"httpGet": {"path": "/healthz", "port": 8443, "scheme": "HTTPS"}}
    container = {
        "image": MOCK_IMAGE,
        "command": ["python", "-B", "-u", "/app/server.py"],
        "env": [{"name": "CLICKHOUSE_HOST", "value": f"signoz-clickhouse.{OBS}.svc.cluster.local"}],
        "ports": [{"name": "https", "containerPort": 8443}],
        "securityContext": SECURITY,
        "resources": {"requests": {"cpu": "25m", "memory": "48Mi"}, "limits": {"memory": "96Mi"}},
        "livenessProbe": probe, "readinessProbe": probe,
        "volumeMounts": [mount("code", "/app", readOnly=True), mount("db", "/run/db", readOnly=True),
                         mount("api", "/run/api", readOnly=True), mount("tls", "/run/tls", readOnly=True)],
    }
    volumes = [config_volume("code", NAME)] + [
        {"name": volume, "secret": {"secretName": secret, "defaultMode": 0o440}}
        for volume, secret in (("db", DB_SECRET), ("api", API_SECRET), ("tls", TLS_SECRET))
    ]
    # Keep the current pod running while the new code and trust material become ready.
    workload = deployment(NAME, NAMESPACE, container, volumes, strategy="RollingUpdate")
    workload["spec"]["strategy"]["rollingUpdate"] = {"maxSurge": 1, "maxUnavailable": 0}
    spec = workload["spec"]["template"]["spec"]
    spec["securityContext"] = {"fsGroup": 65534}
    place_on_observability_pool(spec)
    yield workload
    yield from renewal_documents(api_endpoints)


def renewal_documents(api_endpoints):
    labels = {"sre-bench-app": ROTATOR}
    yield config_map(ROTATOR, NAMESPACE, {"tls.py": Path(__file__).with_name("tls.py").read_text()})
    yield resource("v1", "ServiceAccount", ROTATOR, NAMESPACE)
    yield resource("rbac.authorization.k8s.io/v1", "Role", ROTATOR, NAMESPACE, rules=[
        {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "patch"],
         "resourceNames": [TLS_SECRET]},
    ])
    yield resource("rbac.authorization.k8s.io/v1", "RoleBinding", ROTATOR, NAMESPACE,
                   roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": ROTATOR},
                   subjects=[{"kind": "ServiceAccount", "name": ROTATOR, "namespace": NAMESPACE}])
    yield network_policy(NAMESPACE, ROTATOR, labels, [], [
        {"to": [{"ipBlock": {"cidr": cidr}}], "ports": [{"port": port}]}
        for cidr, port in api_endpoints
    ])
    spec = {
        "restartPolicy": "Never", "serviceAccountName": ROTATOR, "securityContext": {"fsGroup": 65534},
        "containers": [{
            "name": ROTATOR, "image": "python:3.13.9-slim-bookworm",
            "command": ["python", "-B", "-u", "/app/tls.py"],
            "env": [{"name": "READER_TLS_SECRET", "value": TLS_SECRET}, {"name": "READER_HOST", "value": HOST}],
            "securityContext": SECURITY,
            "resources": {"requests": {"cpu": "25m", "memory": "32Mi"}, "limits": {"memory": "96Mi"}},
            "volumeMounts": [
                mount("code", "/app", readOnly=True), mount("issuer", "/run/issuer", readOnly=True),
                mount("tmp", "/tmp"),
            ],
        }],
        "volumes": [
            config_volume("code", ROTATOR),
            {"name": "issuer", "secret": {"secretName": CA_SECRET, "defaultMode": 0o440}},
            {"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "8Mi"}},
        ],
    }
    place_on_observability_pool(spec)
    yield resource("batch/v1", "CronJob", ROTATOR, NAMESPACE, spec={
        "schedule": "17 3 * * *", "timeZone": "Etc/UTC", "concurrencyPolicy": "Forbid",
        "startingDeadlineSeconds": 3600, "successfulJobsHistoryLimit": 1, "failedJobsHistoryLimit": 2,
        "jobTemplate": {"spec": {"activeDeadlineSeconds": 120, "backoffLimit": 1,
                                 "template": {"metadata": {"labels": labels}, "spec": spec}}},
    })


if __name__ == "__main__":
    yaml.safe_dump_all(pin_documents([*namespaces(), *documents()]), sys.stdout, sort_keys=False)
