"""Render the shared observation backends and namespace-scoped OTLP collectors."""

import yaml

from render import (LANES, OBS, ROOT, MOCK_IMAGE, config_map, config_volume,
                    deployment, mount, namespace_selector, network_policy,
                    resource, service, storage_claim, volume_claim)

DIRECTORY = ROOT / "observability"
COLLECTOR = "otel/opentelemetry-collector-contrib:0.149.0"


def ports(named_ports):
    return [{"name": name, "port": number} for name, number in named_ports.items()]


def config_deployment(name, namespace, image, named_ports, filenames, command,
                      args, cpu, memory, storage=None, fs_group=None):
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
                               "limits": {"memory": "1Gi"}}}
    if command:
        container["command"] = command
    workload = deployment(name, namespace, container, volumes)
    if fs_group is not None:
        workload["spec"]["template"]["spec"]["securityContext"] = {"fsGroup": fs_group}
    yield workload
    yield service(name, namespace, ports(named_ports))


def otlp_configuration(lane):
    redact_attributes = r'''delete_matching_keys(attributes, "(?i)(password|secret|credential|authorization|credit.?card|cvv|lastfourdigit|email|street.?address)")'''
    statements = {
        "trace_statements": [{"context": "span", "statements": [redact_attributes]}],
        "metric_statements": [{"context": "datapoint", "statements": [redact_attributes]}],
        "log_statements": [{"context": "log", "statements": [
            redact_attributes,
            r'''replace_pattern(body, "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.][A-Za-z]{2,}", "[email]") where IsString(body)''',
            r'''replace_pattern(body, "[0-9]{13,19}", "[number]") where IsString(body)''',
        ]}],
    }
    return {
        "receivers": {"otlp": {"protocols": {
            "grpc": {"endpoint": "0.0.0.0:4317"}, "http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {
            "memory_limiter": {"check_interval": "1s", "limit_mib": 400, "spike_limit_mib": 80},
            "resource/lane": {"attributes": [
                {"key": key, "value": value, "action": "upsert"}
                for key, value in (("srebench.lane", lane), ("service.namespace", f"sre-bench-{lane}"))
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


def collector_documents(lane):
    ns = f"sre-bench-{lane}"
    name = "otel-collector"
    yield config_map(name, ns, {"collector.yaml": yaml.safe_dump(otlp_configuration(lane))})
    yield deployment(name, ns, {
        "image": COLLECTOR, "args": ["--config=/config/collector.yaml"],
        "ports": [{"name": port["name"], "containerPort": port["port"]}
                  for port in ports({"grpc": 4317, "http": 4318})],
        "volumeMounts": [mount("config", "/config", readOnly=True)],
        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                      "limits": {"memory": "512Mi"}},
    }, [config_volume("config", name)])
    yield service(name, ns, ports({"grpc": 4317, "http": 4318}))
    # Only collectors are allowed to contact the shared backends.
    yield network_policy(
        ns, "collector-fanout", {"sre-bench-app": name}, [],
        [{"to": [{"namespaceSelector": namespace_selector(OBS)}],
          "ports": [{"port": port} for port in (4317, 9090, 3100)]}],
    )


def observability_documents():
    yield resource("v1", "Namespace", OBS)
    collector_source = {"namespaceSelector": {"matchExpressions": [
        {"key": "sre-bench-lane", "operator": "In", "values": list(LANES)}]},
        "podSelector": {"matchLabels": {"sre-bench-app": "otel-collector"}}}
    yield network_policy(OBS, "backend-ingress", {}, [
        {"from": [{"podSelector": {}}]},
        {"from": [collector_source], "ports": [{"port": port} for port in (4317, 9090, 3100)]},
    ], [])
    # The shared operator needs the API server. Ingress stays restricted independently.
    yield network_policy(OBS, "backend-egress", {}, [], [{}])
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
        ["tempo.yaml"], None, ["-config.file=/config/tempo.yaml"], "150m", "256Mi", "8Gi", 10001,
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
