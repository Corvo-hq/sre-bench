"""Serve the pinned Shipping baseline alongside the V24 candidate."""
from .deploy import MANAGER, command, labels, wait_ready
from .transport import LEGACY_ORIGIN
from .variant_rollout import BASE_IMAGES

SELECTOR = {"app": LEGACY_ORIGIN}


def manifests(lane):
    metadata = {"name": LEGACY_ORIGIN, "namespace": lane.namespace, "labels": labels(lane)}
    environment = {"SHIPPING_PORT": "8080", "QUOTE_ADDR": "http://quote:8080", "FLAGD_HOST": "flagd",
                   "FLAGD_PORT": "8013", "IPV6_ENABLED": "false", "OTEL_SERVICE_NAME": "shipping-legacy",
                   "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318",
                   "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}
    container = {
        "name": LEGACY_ORIGIN, "image": BASE_IMAGES["shipping"],
        "ports": [{"containerPort": 8080}],
        "env": [{"name": name, "value": value} for name, value in environment.items()],
        "readinessProbe": {"tcpSocket": {"port": 8080}, "periodSeconds": 3},
        "resources": {"requests": {"cpu": "50m", "memory": "20Mi"}, "limits": {"memory": "64Mi"}},
        "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]}},
    }
    return [
        {"apiVersion": "v1", "kind": "Service", "metadata": metadata, "spec": {
            "selector": SELECTOR, "ports": [{"port": 8080, "targetPort": 8080}],
        }},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": metadata, "spec": {
            "replicas": 1, "selector": {"matchLabels": SELECTOR}, "template": {
                "metadata": {"labels": labels(lane) | SELECTOR}, "spec": {
                    "automountServiceAccountToken": False, "enableServiceLinks": False,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [container], "volumes": [{"name": "tmp", "emptyDir": {}}],
                },
            },
        }},
    ]


def check(client, lane):
    fields = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
              '{.metadata.labels.sre-bench-lane}{"|"}{.metadata.labels.app\\.kubernetes\\.io/managed-by}')
    for kind in ("deployment", "service"):
        owner = command(client, lane, ["get", kind, LEGACY_ORIGIN, "--ignore-not-found", "-o", fields])
        if owner and owner != f"true|k656|{lane.name}|{MANAGER}":
            raise PermissionError("Legacy Shipping fixture belongs to another owner")


def install(client, lane):
    check(client, lane)
    command(client, lane, ["apply", "-f", "-", "-o", "name"], {
        "apiVersion": "v1", "kind": "List", "items": manifests(lane),
    })
    wait_ready(client, lane, LEGACY_ORIGIN)
    # Use the same application endpoint and response contract as the lane publisher.
    smoke = """import json
from urllib.request import Request, urlopen
body = {"address": {"streetAddress": "1 Benchmark Way", "city": "Taipei", "state": "Taipei",
                    "country": "TWN", "zipCode": "100"},
        "items": [{"productId": "0PUK6V6EV0", "quantity": 1}]}
request = Request("http://sre-bench-shipping-legacy:8080/get-quote", data=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json"})
with urlopen(request, timeout=4) as response:
    cost = json.load(response)["cost_usd"]
    if response.status != 200 or cost["currency_code"] != "USD":
        raise RuntimeError("Unexpected Shipping baseline response")
"""
    command(client, lane, ["exec", "deploy/sre-bench-publisher", "--", "python", "-c", smoke])


def remove(client, lane):
    check(client, lane)
    command(client, lane, ["delete", f"deployment/{LEGACY_ORIGIN}", f"service/{LEGACY_ORIGIN}",
                           "--ignore-not-found", "--wait", "--timeout=20s"])
