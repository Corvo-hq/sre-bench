"""Render the shared observation backends and namespace-scoped OTLP collectors."""

import ipaddress
import json
import os

import yaml

from cadvisor import CPU_METRICS, SCRAPER, receiver as cadvisor_receiver
from render import (LANES, OBS, ROOT, MOCK_IMAGE, config_map, config_volume,
                    deployment, dns_rule, mount, namespace_selector, network_policy,
                    resource, secured_namespace, service, storage_claim, volume_claim)
from telemetry_redaction import PRIVATE_KEYS, PUBLIC_SPAN_FIELDS, collector_scrub

DIRECTORY = ROOT / "observability"
COLLECTOR = "otel/opentelemetry-collector-contrib:0.149.0"


def ports(named_ports):
    return [{"name": name, "port": number} for name, number in named_ports.items()]


def config_deployment(name, namespace, image, named_ports, filenames, command,
                      args, cpu, memory, storage=None, fs_group=None, memory_limit="1Gi", env=()):
    volume_mounts = [mount("config", "/config", readOnly=True)]
    volumes = [config_volume("config", name)]
    yield config_map(name, namespace, {filename: (DIRECTORY / filename).read_text()
                                     for filename in filenames})
    if storage:
        yield storage_claim(name, namespace, storage)
        volumes.append(volume_claim("data", name))
        volume_mounts.append(mount("data", "/data"))
    container = {"image": image, "args": args, "volumeMounts": volume_mounts,
                 "ports": [{"name": port, "containerPort": number}
                           for port, number in named_ports.items()],
                 "resources": {"requests": {"cpu": cpu, "memory": memory},
                               "limits": {"memory": memory_limit}}}
    if env:
        container["env"] = [{"name": name, "value": value} for name, value in env]
    if command:
        container["command"] = command
    workload = deployment(name, namespace, container, volumes)
    if fs_group is not None:
        workload["spec"]["template"]["spec"]["securityContext"] = {"fsGroup": fs_group}
    yield workload
    yield service(name, namespace, ports(named_ports))


def otlp_configuration(lane):
    redact_attributes = f"delete_matching_keys(attributes, {json.dumps(PRIVATE_KEYS)})"
    scrub_attributes = collector_scrub("attributes", "replace_all_patterns", '"value", ')
    lane_shadows = ['delete_key(attributes, "srebench_lane")',
                    'delete_key(attributes, "srebench.lane")']
    span_fields = f"keep_keys(attributes, {json.dumps(PUBLIC_SPAN_FIELDS)})"
    statements = {
        "trace_statements": [
            {"context": "span", "statements": [
                span_fields, *scrub_attributes, *collector_scrub("name"), *collector_scrub("status.message"),
            ]},
            {"context": "spanevent", "statements": [span_fields, *scrub_attributes, *collector_scrub("name")]},
        ],
        "metric_statements": [{"context": "datapoint", "statements": [redact_attributes, *lane_shadows]}],
        "log_statements": [{"context": "log", "statements": [
            redact_attributes, *lane_shadows, *scrub_attributes,
            'set(body, body["message"]) where IsMap(body) and IsString(body["message"])',
            'set(body, body["msg"]) where IsMap(body) and IsString(body["msg"])',
            'set(body, "structured log") where not IsString(body)',
            *collector_scrub("body"),
        ]}],
    }
    return {
        "receivers": {"otlp": {"protocols": {
            "grpc": {"endpoint": "0.0.0.0:4317"}, "http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {
            "memory_limiter": {"check_interval": "1s", "limit_mib": 400, "spike_limit_mib": 80},
            "resource/lane": {"attributes": [
                {"key": "srebench_lane", "action": "delete"},
                {"key": "srebench.lane", "value": lane, "action": "upsert"},
                {"key": "service.namespace", "value": f"sre-bench-{lane}", "action": "upsert"},
            ]},
            "transform/redact": {"error_mode": "ignore", **statements},
            "batch": {"timeout": "2s", "send_batch_size": 512},
        },
        "exporters": {
            "otlp_grpc/signoz": {"endpoint": f"signoz-otel-collector.{OBS}:4317",
                                 "tls": {"insecure": True}},
            "otlp_grpc/tempo": {"endpoint": f"tempo.{OBS}:4317", "tls": {"insecure": True}},
            "otlp_http/prometheus": {"metrics_endpoint": f"http://prometheus.{OBS}:9090/api/v1/otlp/v1/metrics"},
            "otlp_http/loki": {"endpoint": f"http://loki.{OBS}:3100/otlp"},
        },
        "service": {"pipelines": {
            signal: {"receivers": ["otlp"],
                     "processors": ["memory_limiter", "resource/lane", "transform/redact", "batch"],
                     "exporters": ["otlp_grpc/signoz", exporter]}
            for signal, exporter in (("traces", "otlp_grpc/tempo"), ("metrics", "otlp_http/prometheus"),
                                     ("logs", "otlp_http/loki"))
        }},
    }


def collector(name, namespace, config):
    otlp_ports = {"grpc": 4317, "http": 4318}
    yield config_map(name, namespace, {"collector.yaml": yaml.safe_dump(config)})
    deployment_obj = deployment(name, namespace, {
        "image": COLLECTOR, "args": ["--config=/config/collector.yaml"],
        "ports": [{"name": port, "containerPort": number} for port, number in otlp_ports.items()],
        "volumeMounts": [mount("config", "/config", readOnly=True)],
        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                      "limits": {"memory": "512Mi"}},
    }, [config_volume("config", name)])
    relay_label = {"sre-bench-collector-role": "receiver"}
    deployment_obj["spec"]["template"]["metadata"]["labels"].update(relay_label)
    yield deployment_obj
    service_obj = service(name, namespace, ports(otlp_ports))
    service_obj["spec"]["selector"].update(relay_label)
    yield service_obj


def collector_documents(lane):
    ns = f"sre-bench-{lane}"
    name = "otel-collector"
    fanout = f"otel-fanout-{lane}"
    config = otlp_configuration(lane)
    relay = {
        "receivers": config["receivers"],
        "processors": {"memory_limiter": config["processors"]["memory_limiter"]},
        "exporters": {"otlp_grpc": {"endpoint": f"{fanout}.{OBS}:4317", "tls": {"insecure": True}}},
        "service": {"pipelines": {
            signal: {"receivers": ["otlp"], "processors": ["memory_limiter"], "exporters": ["otlp_grpc"]}
            for signal in config["service"]["pipelines"]
        }},
    }
    yield from collector(name, ns, relay)
    yield from collector(fanout, OBS, config)
    ingest = [{"port": port, "protocol": "TCP"} for port in (4317, 4318)]
    yield network_policy(ns, "collector-fanout", {"sre-bench-app": name}, [], [
        {"to": [{"namespaceSelector": namespace_selector(OBS),
                 "podSelector": {"matchLabels": {"sre-bench-app": fanout}}}], "ports": ingest},
    ])
    yield network_policy(OBS, fanout, {"sre-bench-app": fanout}, [
        {"from": [{"namespaceSelector": namespace_selector(ns),
                   "podSelector": {"matchLabels": {"sre-bench-app": name}}}], "ports": ingest},
    ], [])


def private_api_rule():
    api_ips = sorted({ipaddress.IPv4Address(ip) for ip in os.environ["SRE_BENCH_API_IPS"].split()})
    if not api_ips or any(not ip.is_private for ip in api_ips):
        raise ValueError("K656 requires private Kubernetes API addresses")
    return {"to": [{"ipBlock": {"cidr": f"{ip}/32"}} for ip in api_ips], "ports": [{"port": 443}]}


def cadvisor_documents():
    rbac = "rbac.authorization.k8s.io/v1"
    yield resource("v1", "ServiceAccount", SCRAPER, OBS, automountServiceAccountToken=False)
    yield resource(rbac, "ClusterRole", SCRAPER, rules=[
        {"apiGroups": [""], "resources": ["nodes"], "verbs": ["list", "watch"]},
        {"apiGroups": [""], "resources": ["nodes/metrics"], "verbs": ["get"]},
    ])
    yield resource(rbac, "ClusterRoleBinding", SCRAPER,
                   subjects=[{"kind": "ServiceAccount", "name": SCRAPER, "namespace": OBS}],
                   roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": SCRAPER})
    yield network_policy(OBS, SCRAPER, {"sre-bench-app": SCRAPER}, [], [
        private_api_rule(), {"to": [{"ipBlock": {"cidr": "10.187.0.0/24"}}], "ports": [{"port": 10250}]},
    ])
    exporters = otlp_configuration(LANES[0])["exporters"]
    config = {
        "receivers": {"prometheus": cadvisor_receiver()},
        "processors": {
            "memory_limiter": {"check_interval": "1s", "limit_mib": 96, "spike_limit_mib": 24},
            # The Prometheus receiver also generates its own scrape health metrics.
            "filter/catalog": {"error_mode": "propagate", "metrics": {"metric": [
                " and ".join(f"name != {json.dumps(name)}" for name in CPU_METRICS),
            ]}},
        },
        "exporters": {name: exporters[name] for name in ("otlp_http/prometheus", "otlp_grpc/signoz")},
        "service": {"pipelines": {"metrics": {
            "receivers": ["prometheus"], "processors": ["memory_limiter", "filter/catalog"],
            "exporters": ["otlp_http/prometheus", "otlp_grpc/signoz"],
        }}},
    }
    yield config_map(SCRAPER, OBS, {"collector.yaml": yaml.safe_dump(config)})
    workload = deployment(SCRAPER, OBS, {
        "image": COLLECTOR, "args": ["--config=/config/collector.yaml"],
        "volumeMounts": [mount("config", "/config", readOnly=True)],
        "resources": {"requests": {"cpu": "5m", "memory": "64Mi"},
                      "limits": {"cpu": "100m", "memory": "128Mi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
    }, [config_volume("config", SCRAPER)])
    spec = workload["spec"]["template"]["spec"]
    spec.update(serviceAccountName=SCRAPER, automountServiceAccountToken=True)
    spec["securityContext"] = {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                               "seccompProfile": {"type": "RuntimeDefault"}}
    yield workload


def observability_documents():
    yield secured_namespace(OBS, "baseline")
    yield network_policy(OBS, "backend-ingress", {}, [{"from": [{"podSelector": {}}]}], [])
    yield network_policy(OBS, "backend-egress", {}, [], [{"to": [{"podSelector": {}}]}, dns_rule()])
    api = private_api_rule()
    yield network_policy(OBS, "operator-api", {
        "app.kubernetes.io/instance": "signoz", "app.kubernetes.io/name": "clickhouse-operator"},
        [], [api])
    yield network_policy(OBS, "operator-upgrade-api", {
        "batch.kubernetes.io/job-name": "signoz-clickhouse-operator-upgrade"}, [], [api])
    yield network_policy(OBS, "signoz-uninstall-api", {
        "batch.kubernetes.io/job-name": "signoz-uninstall"}, [], [api])
    yield network_policy(OBS, "cpu-observer-api", {"sre-bench-app": "cpu-observer"}, [], [
        api, {"to": [{"ipBlock": {"cidr": "10.187.0.0/24"}}], "ports": [{"port": 10250}]},
    ])
    yield from config_deployment(
        "prometheus", OBS, "prom/prometheus:v3.5.0", {"http": 9090},
        ["prometheus.yaml", "rules.yaml"], None,
        ["--config.file=/config/prometheus.yaml", "--storage.tsdb.path=/data",
         "--storage.tsdb.retention.time=2d", "--web.enable-otlp-receiver"],
        "175m", "256Mi", "8Gi", 65534,
    )
    yield from config_deployment(
        "loki", OBS, "grafana/loki:3.5.5", {"http": 3100}, ["loki.yaml"], None,
        ["-config.file=/config/loki.yaml"], "150m", "256Mi", "8Gi", 10001,
    )
    yield from config_deployment(
        "tempo", OBS, "grafana/tempo:2.8.2", {"http": 3200, "otlp": 4317},
        ["tempo.yaml"], None, ["-config.file=/config/tempo.yaml"], "150m", "512Mi", "8Gi", 10001,
        memory_limit="2Gi", env=[("GOMEMLIMIT", "1400MiB")],
    )
    yield from config_deployment(
        "alertmanager", OBS, "prom/alertmanager:v0.28.1", {"http": 9093},
        ["alertmanager.yaml"], None, ["--config.file=/config/alertmanager.yaml"],
        "25m", "48Mi",
    )
    yield from config_deployment(
        "alert-receiver", OBS, MOCK_IMAGE, {"http": 8080}, ["receiver.py"],
        ["python", "-u"], ["/config/receiver.py"], "20m", "48Mi",
    )
    for lane in LANES:
        yield from collector_documents(lane)
    yield from cadvisor_documents()
