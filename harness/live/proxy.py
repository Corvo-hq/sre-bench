"""Install or switch a private lane Service to an owned fault proxy."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from injector.control import CONTROL

from .deploy import IMAGE, command, labels
from .variant_rollout import READER, matches, profile_reader


@dataclass(frozen=True)
class Route:
    service: str
    key: str
    original_selector: dict
    script: str | None
    readiness: dict

    @property
    def proxy(self):
        return f"sre-bench-{self.key}-proxy"

    @property
    def origin(self):
        return f"sre-bench-{self.key}-origin"

    @property
    def code(self):
        return f"{self.proxy}-code"

    @property
    def proxy_selector(self):
        return {"app": self.proxy}


ROUTES = {
    "payment": Route("payment-mock", "payment", {"sre-bench-app": "payment-mock"},
                     "payment_proxy.py", {"httpGet": {"port": 8080, "path": "/ready"}}),
    "shipping": Route("shipping", "shipping", {"opentelemetry.io/name": "shipping"},
                      "transport.py", {"tcpSocket": {"port": 8080}}),
    "quote": Route("quote", "quote", {"sre-bench-app": "quote"}, "carrier_proxy.py",
                   {"httpGet": {"port": 8080, "path": "/ready"}}),
    "payment-hop": Route("payment", "svc-d", {"opentelemetry.io/name": "payment"}, None,
                         {"tcpSocket": {"port": 8080}}),
}
LEGACY_PAYMENT = "sre-bench-payment-hop"


def service(client, lane, route, *, from_legacy=False):
    obj = json.loads(command(client, lane, ["get", "service", route.service, "-o", "json"]))
    retained = obj["metadata"]["labels"]
    selectors = [route.original_selector, route.proxy_selector]
    if from_legacy and route is ROUTES["payment-hop"]:
        selectors.append({"app": f"{LEGACY_PAYMENT}-proxy"})
    if any(retained.get(key) != value for key, value in labels(lane).items()
           if key.startswith("sre-bench")) or obj["spec"]["selector"] not in selectors:
        raise PermissionError("Unexpected Service ownership or selector")
    return obj


def image(client, lane, route):
    path = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
            '{.metadata.labels.sre-bench-lane}{"|"}{.spec.replicas}{"|"}{.spec.template.spec.containers[*].name}{"|"}'
            '{.spec.template.spec.containers[0].image}')
    benchmark, card, lane_name, replicas, containers, digest = command(
        client, lane, ["get", "deployment", route.proxy, "-o", path]).split("|")
    expected = [route.proxy] if route.script else [route.proxy, READER]
    if (benchmark, card, lane_name, replicas, containers.split()) != ("true", "k656", lane.name, "1", expected):
        raise PermissionError("Unexpected proxy deployment")
    return digest


def manifests(lane, route, image):
    def obj(version, kind, name, **body):
        return {"apiVersion": version, "kind": kind, "metadata": {
            "name": name, "namespace": lane.namespace, "labels": labels(lane),
        }, **body}

    ports = [{"port": 8080, "targetPort": 8080}]
    volumes = [{"name": "runtime-config", "configMap": {"name": CONTROL,
                "items": [{"key": "profile.json", "path": "profile.json"}]}}]
    mounts = [{"name": "runtime-config", "mountPath": "/runtime", "readOnly": True}]
    resources = []
    container = {"name": route.proxy, "image": image or IMAGE}
    digest = image
    if route.script:
        script = Path(__file__).with_name(route.script).read_text()
        digest = sha256(script.encode()).hexdigest()
        resources.append(obj("v1", "ConfigMap", route.code, data={route.script: script}))
        volumes.append({"name": "code", "configMap": {"name": route.code}})
        mounts.append({"name": "code", "mountPath": "/app", "readOnly": True})
        container["command"] = ["python", "-Bu", f"/app/{route.script}"]
    return resources + [
        obj("v1", "Service", route.origin, spec={"selector": route.original_selector, "ports": ports}),
        obj("v1", "Service", route.proxy, spec={"selector": route.proxy_selector, "ports": ports}),
        obj("apps/v1", "Deployment", route.proxy, spec={
            "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": route.proxy_selector},
            "template": {
                "metadata": {"labels": labels(lane) | route.proxy_selector,
                             "annotations": {"sre-bench-runtime-sha256": digest}},
                "spec": {
                    "automountServiceAccountToken": False, "enableServiceLinks": False,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 65534,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                        "containers": [container | {
                        "readinessProbe": route.readiness | {"periodSeconds": 3},
                        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]}},
                            "volumeMounts": mounts,
                        "resources": {"requests": {"cpu": "25m", "memory": "32Mi"},
                                      "limits": {"cpu": "200m", "memory": "96Mi"}},
                    }] + ([] if route.script else [profile_reader("runtime-config", "/runtime")]),
                        "volumes": volumes,
                },
            },
        }),
    ]


def switch(client, lane, route, target, *, from_legacy=False):
    obj = service(client, lane, route, from_legacy=from_legacy)
    current = obj["spec"]["selector"]
    if current != target:
        patch = [
            {"op": "test", "path": "/metadata/resourceVersion", "value": obj["metadata"]["resourceVersion"]},
            {"op": "test", "path": "/spec/selector", "value": current},
            {"op": "replace", "path": "/spec/selector", "value": target},
        ]
        command(client, lane, ["patch", "service", route.service, "--type=json",
                               "-p", json.dumps(patch), "-o", "name"])


def install(client, lane, route, image=None):
    if client.read(lane)[1] is not None:
        raise RuntimeError("Clear the fault profile before installing a proxy")
    if route.script and image or not route.script and (not image or not matches(image, "payment-hop")):
        raise ValueError("The Payment hop requires its own immutable registry digest")
    resources = manifests(lane, route, image)
    for item in resources:
        current = command(client, lane, ["get", item["kind"], item["metadata"]["name"],
            "--ignore-not-found", "-o", 'jsonpath={.metadata.labels.app\\.kubernetes\\.io/managed-by}'])
        if current and current != labels(lane)["app.kubernetes.io/managed-by"]:
            raise PermissionError("Unexpected existing resource")
    print(command(client, lane, ["apply", "-f", "-", "-o", "name"],
        {"apiVersion": "v1", "kind": "List", "items": resources}))
