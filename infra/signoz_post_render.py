#!/usr/bin/env python3
"""Use the chart's checked-in collector configuration for the pilot."""

import sys

import yaml

from render import LABELS, place_on_observability_pool, workload_spec

docs = []
for doc in yaml.safe_load_all(sys.stdin):
    if not doc:
        continue
    metadata = doc["metadata"]
    metadata.setdefault("labels", {}).update(LABELS)
    template = workload_spec(doc)
    if template is not None:
        place_on_observability_pool(template["spec"])
    if doc["kind"] in ("ClickHouseInstallation", "ClickHouseKeeperInstallation"):
        for pod in doc["spec"]["templates"]["podTemplates"]:
            place_on_observability_pool(pod["spec"])
    if doc["kind"] == "Deployment" and metadata["name"] == "signoz-otel-collector":
        collector = next(container for container in doc["spec"]["template"]["spec"]["containers"]
                         if container["name"] == "collector")
        collector["args"] = [arg for arg in collector["args"]
                             if not arg.startswith(("--manager-config=", "--copy-path="))]
    docs.append(doc)

yaml.safe_dump_all(docs, sys.stdout, sort_keys=False)
