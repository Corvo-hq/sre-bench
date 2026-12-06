#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
mode=${1:---plan}
if (( $# > 1 )) || [[ "$mode" != --plan && "$mode" != --build ]]; then
    printf 'Usage: %s [--plan|--build]\n' "$0" >&2
    exit 2
fi

run() {
    if [[ $mode == --build ]]; then
        "$@"
    else
        printf '%q ' "$@"
        printf '\n'
    fi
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
    run docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$tag"
done

read -r nuphos_source nuphos_revision <<< "$(python3 "$repo_root/demo_products/versions.py" nuphos-claude)"
nuphos_tag="sre-bench-products-v2/nuphos-backend:${nuphos_revision:0:12}"
if [[ $mode == --build ]]; then
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
else
    scratch='<temp>'
fi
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
run docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$nuphos_tag"
