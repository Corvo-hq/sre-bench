#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
if (( $# < 1 )); then
    printf 'Usage: %s IMAGE_MANIFEST.json [product ...]\n' "$0" >&2
    exit 2
fi
manifest=$1
shift
if (( $# == 0 )); then
    set -- opensre nuphos-claude signoz-agent holmesgpt
fi
context=$(mktemp -d)
trap 'rm -rf -- "$context"' EXIT
mkdir "$context/demo_products"
install -m 644 "$repo"/demo_products/{__init__,holmes_entry,isolation_worker,process,versions,wire}.py "$context/demo_products/"
install -m 644 "$repo"/infra/product-runtimes/{Dockerfile,product-worker.py} "$context/"
products=()
for product in "$@"; do
    case "$product" in
        opensre|nuphos-claude|signoz-agent|holmesgpt) ;;
        *) printf 'Unknown product %s\n' "$product" >&2; exit 2 ;;
    esac
    docker --host unix:///var/run/docker.sock build --build-arg "PRODUCT=$product" --iidfile "$context/$product.id" "$context"
    products+=("$product")
done
python3 - "$context" "$manifest" "${products[@]}" <<'PY'
import json
from pathlib import Path
import sys

context, destination = map(Path, sys.argv[1:3])
images = {product: (context / (product + ".id")).read_text().strip() for product in sys.argv[3:]}
destination.write_text(json.dumps(images, indent=2) + "\n")
PY
