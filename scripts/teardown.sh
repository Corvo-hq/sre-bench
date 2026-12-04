#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

if [[ ${1:-} != --confirm-k656 ]]; then
    printf 'Usage: %s --confirm-k656 [--delete-registry]\n' "$0" >&2
    exit 2
fi
if [[ ${2:-} != '' && ${2:-} != --delete-registry ]]; then
    printf 'Unknown option: %s\n' "$2" >&2
    exit 2
fi

existing=$(lookup container clusters describe "$cluster" --zone="$zone")
if [[ -n $existing ]]; then
    owned <<<"$existing"
    # Delete Gateway first and let its controller remove the managed load balancer.
    umask 077
    gc container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
    context="gke_${project}_${zone}_${cluster}"
    gateway_crd=$(kubectl --context="$context" get crd gateways.gateway.networking.k8s.io --ignore-not-found -o name)
    if [[ -n $gateway_crd ]]; then
        kubectl --context="$context" -n sre-bench-edge delete gateway \
            -l "$labels" --ignore-not-found --timeout=15m
    fi
    gc container clusters delete "$cluster" --zone="$zone"
fi

disks=$(gc compute disks list --filter="zone:($zone) AND labels.sre-bench=true AND labels.sre-bench-card=k656" \
    --format=json)
leftovers=$(jq -r '.[] | select(.name | startswith("pvc-")) | .name' <<<"$disks")
while IFS= read -r disk; do
    [[ -n $disk ]] || continue
    existing=$(lookup compute disks describe "$disk" --zone="$zone")
    [[ -n $existing ]] || continue
    owned <<<"$existing"
    if jq -e '(.users // []) | length == 0' <<<"$existing" >/dev/null; then
        gc compute disks delete "$disk" --zone="$zone"
    else
        printf 'K656 disk still attached: %s\n' "$disk" >&2
        exit 1
    fi
done <<<"$leftovers"

if [[ ${2:-} == --delete-registry ]]; then
    existing=$(lookup artifacts repositories describe "$registry" --location="$region")
    if [[ -n $existing ]]; then
        owned <<<"$existing"
        gc artifacts repositories delete "$registry" --location="$region"
    fi
fi

printf 'The dedicated network, router and NAT have no GCP label field and are retained.\n'
