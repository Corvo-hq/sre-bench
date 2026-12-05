#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
case "$1" in sre-bench-lane-01|sre-bench-lane-02) ;; *) exit 2 ;; esac
kube() { kubectl --context="$SRE_BENCH_CONTEXT" -n "$1" "${@:2}"; }
role=$(kube "$1" get role sre-bench-lifecycle --ignore-not-found -o json)
if [[ -n $role ]]; then
    jq '{labels:.metadata.labels}' <<<"$role" | owned
fi
if [[ -n $role ]] && jq -e 'any(.rules[]?.resources[]?; . == "pods" or . == "deployments")' <<<"$role" >/dev/null; then
    # Include resourceVersion so a concurrent harness update cannot lose its changes.
    jq '{metadata:{resourceVersion:.metadata.resourceVersion},rules:[.rules[] |
        .resources -= ["pods","deployments"] | select(.resources | length > 0)]}' <<<"$role" |
        kube "$1" patch role sre-bench-lifecycle --type=merge --patch-file=/dev/stdin
fi
