#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
mode=${1:---plan}
if (( $# > 2 )) || [[ "$mode" != --plan && "$mode" != --build ]] \
    || [[ $mode == --plan && $# -gt 1 ]]; then
    printf 'Usage: %s [--plan | --build [manifest.json]]\n' "$0" >&2
    exit 2
fi
manifest=${2:-products-v2-images.json}
if [[ $mode == --build ]]; then
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
else
    scratch='<temp>'
fi

run() {
    if [[ $mode == --build ]]; then
        "$@"
    else
        printf '%q ' "$@"
        printf '\n'
    fi
}

record_image() {
    local product=$1 image=$2 revision=$3 image_id actual_revision
    local format='{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
    if [[ $mode == --plan ]]; then
        run docker image inspect --format "$format" "$image"
        return
    fi
    read -r image_id actual_revision < <(docker image inspect --format "$format" "$image")
    if [[ ! $image_id =~ ^sha256:[0-9a-f]{64}$ || $actual_revision != "$revision" ]]; then
        printf 'Build identity mismatch for %s\n' "$product" >&2
        return 1
    fi
    printf '%s %s %s %s\n' "$product" "$image" "$image_id" "$revision" >> "$scratch/images"
}

for product in opensre signoz-agent holmesgpt; do
    read -r source revision <<< "$(python3 "$repo_root/demo_products/versions.py" "$product")"
    tag="sre-bench-products-v2/$product:${revision:0:12}"
    run docker build \
        --file "$repo_root/infra/products-v2/Dockerfile" \
        --build-arg "PRODUCT=$product" \
        --build-arg "PRODUCT_SOURCE=$source" \
        --build-arg "PRODUCT_REVISION=$revision" \
        --tag "$tag" "$repo_root"
    record_image "$product" "$tag" "$revision"
done

read -r nuphos_source nuphos_revision <<< "$(python3 "$repo_root/demo_products/versions.py" nuphos-claude)"
nuphos_tag="sre-bench-products-v2/nuphos-backend:${nuphos_revision:0:12}"
checkout="$scratch/nuphos"
run git init --quiet "$checkout"
run git -C "$checkout" fetch --depth=1 "$nuphos_source" "$nuphos_revision"
run git -C "$checkout" checkout --quiet --detach FETCH_HEAD
dockerfile="$scratch/backend.Dockerfile"
bun_digest="sha256:629e17411f1f129dbec3af78d5af9c9f2a937435c80349437206c6b0b7422373"
if [[ $mode == --build ]]; then
    [[ $(git -C "$checkout" rev-parse HEAD) == "$nuphos_revision" ]]
    [[ $(grep -c '^FROM oven/bun:1[.]4[.]3-alpine AS ' "$checkout/apps/backend/Dockerfile") == 2 ]]
    sed "s#^FROM oven/bun:1.4.3-alpine AS #FROM oven/bun:1.4.3-alpine@$bun_digest AS #" \
        "$checkout/apps/backend/Dockerfile" > "$dockerfile"
else
    printf 'Pin both Bun stages in %s to %s in %s\n' "$checkout/apps/backend/Dockerfile" "$bun_digest" "$dockerfile"
fi

run docker build --file "$dockerfile" --tag "$nuphos_tag" \
    --label "org.opencontainers.image.source=$nuphos_source" \
    --label "org.opencontainers.image.revision=$nuphos_revision" "$checkout"
record_image nuphos-claude "$nuphos_tag" "$nuphos_revision"
read -r runtime < <(sed -n 's/^    image: \(ghcr[.]io\/nuphos\/runtime:[^ ]*\)$/\1/p' \
    "$repo_root/infra/products-v2/nuphos.compose.yml")
if [[ $mode == --plan ]]; then
    run docker image inspect --format '{{.Id}}' "$runtime"
    printf 'Write verified image manifest after successful builds.\n'
    exit 0
fi
if ! docker image inspect "$runtime" >/dev/null 2>&1; then
    docker pull "$runtime"
fi
runtime_id="$(docker image inspect --format '{{.Id}}' "$runtime")"
[[ $runtime_id =~ ^sha256:[0-9a-f]{64}$ ]]

python3 - "$scratch/images" "$manifest" "$runtime" "$runtime_id" <<'PYTHON'
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

records, destination = map(Path, sys.argv[1:3])
images = {}
for line in records.read_text().splitlines():
    product, image, image_id, revision = line.split()
    images[product] = dict(image=image, image_id=image_id, revision=revision)
images["nuphos-claude"]["runtime"] = dict(image=sys.argv[3], image_id=sys.argv[4])
with NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as report:
    try:
        json.dump({"schema": 1, "products": images}, report, indent=2, sort_keys=True)
        report.write("\n")
        report.close()
        os.replace(report.name, destination)
    finally:
        Path(report.name).unlink(missing_ok=True)
print(f"Image manifest: {destination}")
PYTHON
