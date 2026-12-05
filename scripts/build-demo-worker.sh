#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 || ! $1 =~ ^[0-9a-f]{40}$ || -z $2 ]]; then
  echo 'Usage: build-demo-worker.sh <reviewed harness commit SHA> <image tag>' >&2
  exit 2
fi

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
harness_commit="$1"
image="$2"
git -C "$repo" cat-file -e "$harness_commit^{commit}"
git -C "$repo" cat-file -e "$harness_commit:harness/live/lane_lease.py"

umask 077
context="$(mktemp -d)"
trap 'rm -rf -- "$context"' EXIT
mkdir "$context/runtime"
git -C "$repo" archive "$harness_commit" catalog harness injector | tar -x -C "$context/runtime"
cp "$repo/infra/demo/worker.Dockerfile" "$repo/infra/demo/worker-requirements.txt" \
  "$repo/scripts/demo-worker.py" "$context/"

docker build --file "$context/worker.Dockerfile" --tag "$image" \
  --build-arg "HARNESS_COMMIT=$harness_commit" "$context"
