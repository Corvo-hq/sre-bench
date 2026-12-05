"""Render the private product telemetry endpoint with the pilot workload helpers."""

from pathlib import Path
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from render import (MOCK_IMAGE, OBS, config_map, config_volume, deployment, dns_rule,
                    mount, namespace_selector, network_policy, pin_documents,
                    place_on_observability_pool, secured_namespace, service)

NAMESPACE = "sre-bench-product-query"
NAME = "telemetry-reader"
API_SECRET = "sre-bench-product-query"
DB_SECRET = "sre-bench-product-clickhouse"
TLS_SECRET = "sre-bench-product-query-tls"
POLICY = "product-query-clickhouse"
CA = "telemetry-reader-ca"
HOST = f"{NAME}.{NAMESPACE}.svc.cluster.local"


def documents():
    yield secured_namespace(NAMESPACE, "restricted")
    yield config_map(NAME, NAMESPACE, {"server.py": Path(__file__).with_name("server.py").read_text()})
    yield service(NAME, NAMESPACE, [{"name": "https", "port": 443, "targetPort": 8443}])
    labels = {"sre-bench-app": NAME}
    clickhouse_pods = {"clickhouse.altinity.com/chi": "signoz-clickhouse"}
    yield network_policy(NAMESPACE, "default-deny", {}, [], [dns_rule()])
    yield network_policy(NAMESPACE, NAME, labels, [
        {"from": [{"podSelector": {"matchLabels": {"sre-bench-app": "product-runner"}}}],
         "ports": [{"port": 8443}]},
    ], [
        {"to": [{"namespaceSelector": namespace_selector(OBS),
                 "podSelector": {"matchLabels": clickhouse_pods}}],
         "ports": [{"port": 8123}]},
    ])
    yield network_policy(OBS, POLICY, clickhouse_pods, [
        {"from": [{"namespaceSelector": namespace_selector(NAMESPACE),
                   "podSelector": {"matchLabels": labels}}],
         "ports": [{"port": 8123}]},
    ], [])
    yield network_policy(NAMESPACE, "product-runner", {"sre-bench-app": "product-runner"}, [], [
        {"to": [{"podSelector": {"matchLabels": labels}}], "ports": [{"port": 8443}]},
    ])
    probe = {"httpGet": {"path": "/healthz", "port": 8443, "scheme": "HTTPS"}}
    container = {
        "image": MOCK_IMAGE,
        "command": ["python", "-B", "-u", "/app/server.py"],
        "env": [{"name": "CLICKHOUSE_HOST", "value": f"signoz-clickhouse.{OBS}.svc.cluster.local"}],
        "ports": [{"name": "https", "containerPort": 8443}],
        "securityContext": {
            "runAsNonRoot": True, "runAsUser": 65534, "readOnlyRootFilesystem": True,
            "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "resources": {"requests": {"cpu": "25m", "memory": "48Mi"}, "limits": {"memory": "96Mi"}},
        "livenessProbe": probe, "readinessProbe": probe,
        "volumeMounts": [mount("code", "/app", readOnly=True), mount("db", "/run/db", readOnly=True),
                         mount("api", "/run/api", readOnly=True), mount("tls", "/run/tls", readOnly=True)],
    }
    volumes = [config_volume("code", NAME)] + [
        {"name": volume, "secret": {"secretName": secret, "defaultMode": 0o440}}
        for volume, secret in (("db", DB_SECRET), ("api", API_SECRET), ("tls", TLS_SECRET))
    ]
    workload = deployment(NAME, NAMESPACE, container, volumes)
    spec = workload["spec"]["template"]["spec"]
    spec["securityContext"] = {"fsGroup": 65534}
    place_on_observability_pool(spec)
    yield workload


if __name__ == "__main__":
    yaml.safe_dump_all(pin_documents(documents()), sys.stdout, sort_keys=False)
