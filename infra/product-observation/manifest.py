#!/usr/bin/env python3
"""Render one lane-01 product observation window without contacting the cluster."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import yaml

from scope import Window
from server import BACKENDS

# Reuse the K656 manifest helpers when invoked directly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from render import (MOCK_IMAGE, OBS, config_map, config_volume, deployment, dns_rule, mount,
                    namespace_selector, network_policy, place_on_observability_pool,
                    secured_namespace)

NS = "sre-bench-product-observation"
NAME = "lane-01-observer"
POLICY = "products-lane-01-reader"
SOURCE = Path(__file__).resolve().parent


def destination(namespace, app):
    return {"namespaceSelector": namespace_selector(namespace),
            "podSelector": {"matchLabels": {"sre-bench-app": app}}}


def documents(window):
    yield secured_namespace(NS, "restricted")
    yield network_policy(NS, "default-deny", {}, [], [])
    shape = {"sre-bench-app": NAME}
    egress = [dns_rule()]
    for backend, port in BACKENDS.items():
        ports = [{"port": port, "protocol": "TCP"}]
        egress.append({"to": [destination(OBS, backend)], "ports": ports})
        ingress = network_policy(OBS, f"{POLICY}-{backend}", {"sre-bench-app": backend},
                                 [{"from": [destination(NS, NAME)], "ports": ports}], [])
        ingress["spec"]["policyTypes"] = ["Ingress"]
        del ingress["spec"]["egress"]
        yield ingress
    yield network_policy(NS, "query-egress", shape, [], egress)
    sources = {filename: (SOURCE / filename).read_text() for filename in ("server.py", "scope.py")}
    sources["telemetry_redaction.py"] = (SOURCE.parent / "telemetry_redaction.py").read_text()
    digest = hashlib.sha256("\0".join(sources.values()).encode()).hexdigest()[:16]
    config_name = f"{NAME}-{digest}"
    yield {**config_map(config_name, NS, sources), "immutable": True}
    image = json.loads((SOURCE.parent / "images.json").read_text())[MOCK_IMAGE]
    workload = deployment(NAME, NS, {
        "image": image, "command": ["python", "-B", "/app/server.py"],
        "env": [{"name": name, "value": str(value)}
                for name, value in (("RUN_START", window.start), ("RUN_END", window.end))],
        "resources": {"requests": {"cpu": "10m", "memory": "48Mi"},
                      "limits": {"cpu": "50m", "memory": "128Mi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [mount("app", "/app", readOnly=True)],
    }, [config_volume("app", config_name)])
    spec = workload["spec"]["template"]["spec"]
    spec["securityContext"] = {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                               "seccompProfile": {"type": "RuntimeDefault"}}
    place_on_observability_pool(spec)
    yield workload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int, required=True, help="trusted run start in UTC Unix seconds")
    parser.add_argument("--end", type=int, required=True, help="trusted run expiry in UTC Unix seconds")
    options = parser.parse_args()
    try:
        window = Window(options.start, options.end)
    except ValueError as error:
        parser.error(str(error))
    yaml.safe_dump_all(documents(window), sys.stdout, sort_keys=False)


if __name__ == "__main__":
    main()
