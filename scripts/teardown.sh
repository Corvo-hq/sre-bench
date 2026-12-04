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
    if kubectl --context="$context" get crd gateways.gateway.networking.k8s.io --ignore-not-found -o name | grep -q .; then
        kubectl --context="$context" -n sre-bench-edge delete gateway \
            -l "$labels" --ignore-not-found --timeout=15m
    fi
    gc container clusters delete "$cluster" --zone="$zone"
fi

if [[ ${2:-} == --delete-registry ]]; then
    existing=$(lookup artifacts repositories describe "$registry" --location="$region")
    if [[ -n $existing ]]; then
        owned <<<"$existing"
        gc artifacts repositories delete "$registry" --location="$region"
    fi
fi

printf 'Verify disk retention and registry storage in cost-report.sh. The dedicated network, router and NAT have no GCP label field and are retained.\n'
