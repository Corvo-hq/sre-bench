#!/usr/bin/env python3
"""Render the pinned pilot workloads for kubectl apply."""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
LANES = ("lane-01", "lane-02")
EDGE = "sre-bench-edge"
OBS = "sre-bench-observability"
LABELS = {"sre-bench": "true", "sre-bench-card": "k656"}
GKE_POOL_LABEL = "cloud.google.com/gke-nodepool"
LANE_POOL = "default-pool"
OBSERVABILITY_POOL = "sre-bench-obs"
MOCK_IMAGE = "python:3.13.9-alpine"
LOCUST_IMAGE = "ghcr.io/open-telemetry/demo:3.1.0-load-generator"


def resource(api, kind, name, namespace=None, **fields):
    metadata = {"name": name, "labels": LABELS.copy()}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def namespace_selector(namespace):
    return {"matchLabels": {"kubernetes.io/metadata.name": namespace}}


def secured_namespace(name, level):
    obj = resource("v1", "Namespace", name)
    obj["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] = level
    return obj


def network_policy(namespace, name, pods, ingress, egress):
    return resource(
        "networking.k8s.io/v1", "NetworkPolicy", name, namespace,
        spec={"podSelector": {"matchLabels": pods}, "policyTypes": ["Ingress", "Egress"],
              "ingress": ingress, "egress": egress},
    )


def dns_rule():
    return {
        "to": [{"namespaceSelector": namespace_selector("kube-system"),
                "podSelector": {"matchExpressions": [{"key": "k8s-app", "operator": "In",
                                                       "values": ["kube-dns", "node-local-dns"]}]}},
               {"ipBlock": {"cidr": "10.189.0.10/32"}}],
        "ports": [{"port": 53, "protocol": p} for p in ("UDP", "TCP")],
    }


def config_map(name, namespace, data):
    return resource("v1", "ConfigMap", name, namespace, data=data)


def service(name, namespace, ports):
    return resource("v1", "Service", name, namespace,
                    spec={"selector": {"sre-bench-app": name}, "ports": ports})


def deployment(name, namespace, container, volumes=(), strategy="Recreate"):
    return resource(
        "apps/v1", "Deployment", name, namespace,
        spec={"replicas": 1, "strategy": {"type": strategy},
              "selector": {"matchLabels": {"sre-bench-app": name}},
              "template": {"metadata": {"labels": {"sre-bench-app": name}},
                           "spec": {"automountServiceAccountToken": False,
                                    "containers": [dict(name=name, **container)],
                                    "volumes": list(volumes)}}},
    )


def storage_claim(name, namespace, size):
    return resource(
        "v1", "PersistentVolumeClaim", name, namespace,
        spec={"storageClassName": "sre-bench-pd", "accessModes": ["ReadWriteOnce"],
              "resources": {"requests": {"storage": size}}},
    )


def volume_claim(name, claim):
    return {"name": name, "persistentVolumeClaim": {"claimName": claim}}


def config_volume(name, config):
    return {"name": name, "configMap": {"name": config}}


def mount(name, path, **options):
    return {"name": name, "mountPath": path, **options}


def workload_spec(document):
    if document["kind"] == "CronJob":
        return document["spec"]["jobTemplate"]["spec"]["template"]
    if document["kind"] in ("Deployment", "StatefulSet", "Job", "DaemonSet"):
        return document["spec"]["template"]
    if document["kind"] == "Pod":
        return document


def place_on_observability_pool(spec):
    spec.setdefault("tolerations", []).append({
        "key": "sre-bench-role", "operator": "Equal", "value": "observability", "effect": "NoSchedule",
    })
    affinity = spec.setdefault("affinity", {}).setdefault("nodeAffinity", {})
    required = affinity.setdefault("requiredDuringSchedulingIgnoredDuringExecution", {})
    # Required terms are ORed, so every existing term must require the observation pool.
    terms = required.get("nodeSelectorTerms") or [{}]
    required["nodeSelectorTerms"] = terms
    for term in terms:
        term.setdefault("matchExpressions", []).append({
            "key": GKE_POOL_LABEL, "operator": "In", "values": [OBSERVABILITY_POOL],
        })


def pin_documents(documents):
    images = json.loads((ROOT / "images.json").read_text())
    documents = list(documents)
    configs = {(doc["metadata"].get("namespace"), doc["metadata"]["name"]): doc.get("data", {})
               for doc in documents if doc["kind"] == "ConfigMap"}
    for document in documents:
        metadata = document["metadata"]
        labels = metadata.setdefault("labels", {})
        labels.update(LABELS)
        ns = metadata.get("namespace")
        if ns and ns.removeprefix("sre-bench-") in LANES:
            labels["sre-bench-lane"] = ns.removeprefix("sre-bench-")
        template = workload_spec(document)
        if template is not None:
            template.setdefault("metadata", {}).setdefault("labels", {}).update(LABELS)
            spec = template["spec"]
            if ns and ns.removeprefix("sre-bench-") in LANES:
                spec.setdefault("nodeSelector", {})[GKE_POOL_LABEL] = LANE_POOL
            if ns == OBS:
                place_on_observability_pool(spec)
            names = [vol["configMap"]["name"] for vol in (spec.get("volumes") or []) if "configMap" in vol]
            mounted = {name: configs[ns, name] for name in names if (ns, name) in configs}
            if mounted:
                digest = hashlib.sha256(json.dumps(mounted, sort_keys=True).encode()).hexdigest()
                template["metadata"].setdefault("annotations", {})["sre-bench/config-hash"] = digest
            for container in (spec.get("containers") or []) + (spec.get("initContainers") or []):
                image = container["image"]
                if "@sha256:" not in image:
                    container["image"] = images[image]
        yield document


def from_helm(chart, release, namespace, values):
    rendered = subprocess.check_output(
        ["helm", "template", release, str(chart), "--namespace", namespace, "-f", str(values)],
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(rendered) if doc]


def mock(namespace, name, mode):
    container = {
        "image": MOCK_IMAGE,
        "command": ["python", "-u", "/config/mock.py"],
        "env": [{"name": "MOCK_MODE", "value": mode}],
        "ports": [{"name": "http", "containerPort": 8080}],
        "volumeMounts": [mount("config", "/config", readOnly=True)],
        "readinessProbe": {"httpGet": {"path": "/ready", "port": 8080}},
        "resources": {"requests": {"cpu": "20m", "memory": "32Mi"},
                      "limits": {"memory": "64Mi"}},
    }
    volumes = [config_volume("config", "sre-bench-mocks")]
    if mode == "payment":
        yield storage_claim("payment-data", namespace, "1Gi")
        volumes.append(volume_claim("data", "payment-data"))
        container["volumeMounts"].append(mount("data", "/data"))
    yield deployment(name, namespace, container, volumes)
    yield service(name, namespace, [{"name": "http", "port": 8080}])


def lane_documents(lane, chart):
    ns = f"sre-bench-{lane}"
    namespace = secured_namespace(ns, "baseline")
    namespace["metadata"]["labels"]["sre-bench-lane"] = lane
    yield namespace
    db_component = "app.kubernetes.io/component"
    non_db = {"podSelector": {"matchExpressions": [
        {"key": db_component, "operator": "NotIn", "values": ["astronomy-db"]}]}}
    isolated = network_policy(ns, "lane-boundary", {}, [{"from": [{"podSelector": {}}]}],
                              [{"to": [non_db]}, dns_rule()])
    isolated["spec"]["podSelector"] = non_db["podSelector"]
    yield isolated
    db = {"podSelector": {"matchLabels": {db_component: "astronomy-db"}}}
    app = {"podSelector": {"matchLabels": {"sre-bench-db-client": "true"}}}
    observer = {"podSelector": {"matchLabels": {"sre-bench-observer-client": "true"}}}
    postgres = [{"port": 5432, "protocol": "TCP"}]
    yield network_policy(ns, "db-boundary", db["podSelector"]["matchLabels"],
                         [{"from": [app, observer], "ports": postgres}], [dns_rule()])
    for name, peer in (("app", app), ("observer", observer)):
        yield network_policy(ns, f"db-client-{name}", peer["podSelector"]["matchLabels"], [],
                             [{"to": [db], "ports": postgres}])
    # The ALB proxy and health checkers can reach only the lane's frontend.
    yield network_policy(
        ns, "gateway-frontend", {"app.kubernetes.io/component": "frontend-proxy"},
        [{"from": [{"ipBlock": {"cidr": cidr}} for cidr in
                   ("10.187.4.0/23", "35.191.0.0/16", "130.211.0.0/22")],
          "ports": [{"protocol": "TCP", "port": 8080}]}], [],
    )
    yield config_map("sre-bench-mocks", ns, {
        filename: (ROOT / "lane" / filename).read_text()
        for filename in ("mock.py", "payment-hook.cjs")
    })
    yield config_map("sre-bench-frontend-proxy", ns, {
        "start.sh": (ROOT / "lane" / "frontend-proxy.sh").read_text(),
    })
    db_config = {
        filename: (ROOT / "lane" / filename).read_text()
        for filename in ("pg_hba.conf", "db-install.sh", "db-health.sql")
    }
    db_config["observer.sql"] = (ROOT / "terraform" / "observer.sql").read_text()
    yield config_map("sre-bench-db-config", ns, db_config)
    yield from_frontend_route(lane, ns)
    yield resource(
        "networking.gke.io/v1", "HealthCheckPolicy", "frontend-proxy", ns,
        spec={"default": {"config": {"type": "HTTP", "httpHealthCheck": {
            "portSpecification": "USE_SERVING_PORT", "requestPath": "/api/products"}}},
              "targetRef": {"group": "", "kind": "Service", "name": "frontend-proxy"}},
    )
    yield from mock(ns, "payment-mock", "payment")
    yield from mock(ns, "quote", "carrier")

    yield storage_claim("accounting-db", ns, "8Gi")
    yield storage_claim("orders-kafka", ns, "8Gi")
    for doc in from_helm(chart, "demo", ns, ROOT / "lane" / "values.yaml"):
        doc["metadata"]["namespace"] = ns
        name = doc["metadata"]["name"]
        if doc["kind"] == "ConfigMap" and name == "postgresql-init":
            # The official entrypoint processes init files in name order, after upstream init.sql.
            doc["data"]["zz-sre-bench.sh"] = "/bin/sh /sre-bench-db/db-install.sh\n"
        if doc["kind"] == "Service" and name == "kafka":
            # The single KRaft controller must resolve itself before the broker is ready.
            doc["spec"]["publishNotReadyAddresses"] = True
        if doc["kind"] == "Deployment":
            template = doc["spec"]["template"]
            spec = template["spec"]
            spec["automountServiceAccountToken"] = False
            container = spec["containers"][0]
            if name in ("accounting", "product-catalog"):
                template["metadata"]["labels"]["sre-bench-db-client"] = "true"
            container.setdefault("resources", {}).setdefault("requests", {}).setdefault("cpu", "50m")
            if name == "frontend-proxy":
                spec["volumes"] = (spec.get("volumes") or []) + [
                    config_volume("proxy-start", "sre-bench-frontend-proxy"),
                ]
                container["volumeMounts"] = (container.get("volumeMounts") or []) + [
                    mount("proxy-start", "/sre-bench-proxy", readOnly=True),
                ]
                container["command"] = ["/bin/sh", "/sre-bench-proxy/start.sh"]
            if name in ("astronomy-db", "kafka"):
                doc["spec"]["strategy"] = {"type": "Recreate"}
                claim, path = {"astronomy-db": ("accounting-db", "/var/lib/postgresql"),
                               "kafka": ("orders-kafka", "/var/lib/kafka/data")}[name]
                spec["volumes"] = (spec.get("volumes") or []) + [volume_claim("persistent-data", claim)]
                container["volumeMounts"] = (container.get("volumeMounts") or []) + [mount("persistent-data", path)]
                if name == "astronomy-db":
                    template["metadata"].setdefault("annotations", {})["sre-bench/db-config-sha256"] = (
                        hashlib.sha256(json.dumps(db_config, sort_keys=True).encode()).hexdigest())
                    spec["volumes"] += [config_volume("db-config", "sre-bench-db-config"), {
                        "name": "observer-dsn", "secret": {
                            "secretName": "sre-bench-observer-db", "optional": True,
                            "items": [{"key": "dsn", "path": "dsn"}],
                        },
                    }]
                    container["volumeMounts"] += [
                        mount("db-config", "/sre-bench-db", readOnly=True),
                        mount("observer-dsn", "/sre-bench-observer-db", readOnly=True),
                    ]
                    container["command"] += ["-c", "hba_file=/sre-bench-db/pg_hba.conf"]
                    container["readinessProbe"] = {
                        "exec": {"command": ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "astronomy_db"]},
                        "periodSeconds": 5,
                    }
                if name == "kafka":
                    spec.setdefault("securityContext", {})["fsGroup"] = 1000
                    container["resources"]["requests"]["memory"] = "600Mi"
                    container["resources"].setdefault("limits", {})["memory"] = "1Gi"
                    # ext4 places lost+found in the volume root, which Kafka rejects.
                    container.setdefault("env", []).append({"name": "KAFKA_LOG_DIRS", "value": f"{path}/logs"})
                    container["readinessProbe"] = {"tcpSocket": {"port": 9092}, "periodSeconds": 5}
            if name == "payment":
                spec["volumes"] = (spec.get("volumes") or []) + [config_volume("payment-hook", "sre-bench-mocks")]
                container["volumeMounts"] = (container.get("volumeMounts") or []) + [
                    mount("payment-hook", "/sre-bench", readOnly=True)]
                container.setdefault("env", []).append({
                    "name": "NODE_OPTIONS",
                    "value": "--require /otel-auto-instrumentation-nodejs/autoinstrumentation.js "
                             "--require /sre-bench/payment-hook.cjs",
                })
        yield doc


def from_frontend_route(lane, ns):
    return resource(
        "gateway.networking.k8s.io/v1", "HTTPRoute", "frontend", ns,
        spec={"parentRefs": [{"name": "sre-bench", "namespace": EDGE}],
              "hostnames": [f"{lane}.sre-bench.test"],
              "rules": [{"matches": [
                  {"path": {"type": "Exact", "value": "/"}},
                  *[{"path": {"type": "PathPrefix", "value": path}}
                    for path in ("/api", "/_next", "/images", "/cart", "/product", "/checkout")]],
                         "backendRefs": [{"name": "frontend-proxy", "port": 8080}]}]},
    )


def edge_documents():
    yield secured_namespace(EDGE, "baseline")
    yield resource(
        "storage.k8s.io/v1", "StorageClass", "sre-bench-pd",
        provisioner="pd.csi.storage.gke.io", volumeBindingMode="WaitForFirstConsumer",
        reclaimPolicy="Delete", allowVolumeExpansion=True,
        parameters={"type": "pd-balanced", "labels": "sre-bench=true,sre-bench-card=k656"},
    )
    yield resource(
        "gateway.networking.k8s.io/v1", "Gateway", "sre-bench", EDGE,
        spec={"gatewayClassName": "gke-l7-rilb",
              "listeners": [{"name": "http", "protocol": "HTTP", "port": 80,
                             "allowedRoutes": {"namespaces": {"from": "Selector",
                                                             "selector": {"matchExpressions": [{
                                                                 "key": "sre-bench-lane", "operator": "In",
                                                                 "values": list(LANES)}]}}}}]},
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("scope", choices=["edge", "lane", "observability", "cadvisor", "partition"])
    parser.add_argument("--chart", type=Path)
    parser.add_argument("--lane", choices=LANES)
    parser.add_argument("--group", choices=["namespace", "infrastructure", "db-clients"])
    args = parser.parse_args()
    if args.scope == "partition":
        if not args.group:
            parser.error("partition requires --group")
        docs = []
        for doc in yaml.safe_load_all(sys.stdin):
            if not doc:
                continue
            group = "infrastructure"
            if doc["kind"] == "Namespace":
                group = "namespace"
            elif doc["kind"] == "Deployment" and doc["metadata"]["name"] in ("accounting", "product-catalog"):
                group = "db-clients"
            if group == args.group:
                docs.append(doc)
        yaml.safe_dump_all(docs, sys.stdout, sort_keys=False)
        return
    if args.scope == "edge":
        docs = edge_documents()
    elif args.scope == "lane" and args.chart and args.lane:
        docs = lane_documents(args.lane, args.chart)
    elif args.scope == "observability":
        from observability import observability_documents
        docs = observability_documents()
    elif args.scope == "cadvisor":
        from observability import cadvisor_documents
        docs = cadvisor_documents()
    else:
        parser.error("lane requires --chart and --lane")
    print(yaml.safe_dump_all(pin_documents(docs), sort_keys=False), end="")


if __name__ == "__main__":
    main()
