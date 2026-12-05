"""Stage a built K656 image digest for healthy-traffic smoke, or restore the base image."""
import argparse
import json
from pathlib import Path
import re

from injector.control import CONTROL, KubeConfigMaps, Lane

from .deploy import IMAGE, command, wait_ready
from .variant import REPOSITORY, VARIANTS

BASE_IMAGES = {
    "checkout": "ghcr.io/open-telemetry/demo:3.1.0-checkout@sha256:d4448ff541290fc57cca71d4bfd35d522959edf62a8bb55158467583f9fad4e2",
    "shipping": "ghcr.io/open-telemetry/demo:3.1.0-shipping@sha256:7130dba0e77e90575b3f04fa8be39182cffe05f39df586a6620e9d221ee31e77",
    "product-catalog": "ghcr.io/open-telemetry/demo:3.1.0-product-catalog@sha256:7578cbf65fa4f0fc68e077e4f299ecccaa31d9778d407e41ab5973d247fd4b8e",
    "accounting": "ghcr.io/open-telemetry/demo:3.1.0-accounting@sha256:bfd9d13ac58a4eb5eb5130aa9ac1920686e2214030f4f2ab8bf178121879fcd9",
    "cart": "ghcr.io/open-telemetry/demo:3.1.0-cart@sha256:17c881cf29af5032e47d3dbd677afb132cbde66aad6355c7c2af8a6dbfc80581",
}
VOLUME = "sre-bench-variant-profile"
READER = "sre-bench-profile-reader"


def profile_reader(volume, directory):
    return {
        "name": READER,
        "image": IMAGE,
        "command": ["sleep", "infinity"],
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "readOnlyRootFilesystem": True,
                            "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "resources": {"requests": {"cpu": "1m", "memory": "12Mi"}, "limits": {"memory": "32Mi"}},
        "volumeMounts": [{"name": volume, "mountPath": directory, "readOnly": True}],
    }


def profile_cleared(client, lane, workload, directory, container):
    value = command(client, lane, ["exec", f"deploy/{workload}", "-c", container, "--",
                                   "cat", f"{directory}/profile.json"])
    return json.loads(value) is None


def matches(image, workload):
    return re.fullmatch(re.escape(f"{REPOSITORY}/{VARIANTS[workload]}@sha256:") + r"[0-9a-f]{64}", image) is not None


def stageable(image, workload):
    return matches(image, workload) or (workload == "product-catalog" and matches(image, "catalog-cpu-observer"))


def state(client, lane, workload, *, restoring=False):
    path = ('jsonpath={.metadata.namespace}{"|"}{.metadata.labels.sre-bench}{"|"}'
            '{.metadata.labels.sre-bench-card}{"|"}{.metadata.labels.sre-bench-lane}{"|"}'
            '{.metadata.resourceVersion}{"|"}{.spec.replicas}{"|"}{.spec.template.spec.containers[*].name}{"|"}'
            '{.spec.template.spec.containers[0].image}{"|"}{.spec.template.spec.volumes}{"|"}'
            '{.spec.template.spec.containers[0].volumeMounts}{"|"}'
            '{.spec.template.spec.containers[?(@.name=="sre-bench-profile-reader")].image}')
    namespace, owned, card, lane_name, version, replicas, names, image, volumes, mounts, reader_image = command(
        client, lane, ["get", "deployment", workload, "-o", path]
    ).split("|")
    has_reader = names.split() == [workload, READER] and reader_image == IMAGE
    parsed_volumes = json.loads(volumes) if volumes else None
    partial_restore = (restoring and image == BASE_IMAGES[workload] and has_reader
                       and any(item["name"] == VOLUME for item in parsed_volumes or []))
    expected = [workload, READER] if stageable(image, workload) or partial_restore else [workload]
    if (namespace, owned, card, lane_name, replicas, names.split()) != (
        lane.namespace, "true", "k656", lane.name, "1", expected
    ) or (len(expected) == 2 and not has_reader):
        raise PermissionError("Unexpected lane deployment or container")
    return version, image, parsed_volumes, json.loads(mounts) if mounts else None


def rollout(client, lane, workload, image=None):
    if client.read(lane)[1] is not None:
        raise RuntimeError("Clear the active profile before changing workload images")
    base = BASE_IMAGES[workload]
    if image and not stageable(image, workload):
        raise ValueError("Use a built digest from the owned variant repository")
    version, current, volumes, mounts = state(client, lane, workload, restoring=image is None)
    if current != base and not stageable(current, workload):
        raise RuntimeError("Unexpected current image")
    desired = image or base
    if current == desired and (image or not any(item["name"] == VOLUME for item in volumes or [])):
        return
    if current != base and desired != base:
        raise RuntimeError("Restore the base image before staging another variant")
    pod = "/spec/template/spec"
    patch = [
        {"op": "test", "path": "/metadata/resourceVersion", "value": version},
        {"op": "replace", "path": f"{pod}/containers/0/image", "value": desired},
    ]
    if image:
        patch.append({"op": "add", "path": f"{pod}/containers/-", "value": profile_reader(VOLUME, "/sre-bench")})
    else:
        patch.append({"op": "remove", "path": f"{pod}/containers/1"})
    resources = (
        (f"{pod}/volumes", volumes, {"name": VOLUME, "configMap": {"name": CONTROL,
            "defaultMode": 420, "items": [{"key": "profile.json", "path": "profile.json"}]}}),
        (f"{pod}/containers/0/volumeMounts", mounts, {"name": VOLUME,
            "mountPath": "/sre-bench", "readOnly": True}),
    )
    for path, items, item in resources:
        matching = [index for index, value in enumerate(items or []) if value["name"] == VOLUME]
        if image:
            if matching or any(value.get("mountPath") == "/sre-bench" for value in items or []):
                raise RuntimeError("The fault mount is already occupied")
            patch.append({"op": "add", "path": path if items is None else path + "/-",
                          "value": [item] if items is None else item})
        else:
            if len(matching) != 1 or items[matching[0]] != item:
                raise RuntimeError("The fault mount changed outside this rollout")
            patch.append({"op": "remove", "path": path if len(items) == 1 else f"{path}/{matching[0]}"})
    command(client, lane, ["patch", "deployment", workload, "--type=json", "--patch", json.dumps(patch),
                           "-o", "name"])
    wait_ready(client, lane, workload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("workload", choices=sorted(BASE_IMAGES))
    parser.add_argument("--image", help="Built registry digest. Omit to restore the base image")
    args = parser.parse_args()
    rollout(KubeConfigMaps(args.kubeconfig, args.context, writable=True), args.lane, args.workload, args.image)


if __name__ == "__main__":
    main()
