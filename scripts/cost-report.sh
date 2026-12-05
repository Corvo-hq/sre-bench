#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

cat <<'RATES'
K656 pilot, asia-east1, USD/day (planning estimate, before credits)
One n2-standard-4 at $0.20/hour                             $4.80
Two n2-standard-4 at $0.20/hour                             $9.60
One zonal GKE control plane                               $2.40
One regional internal L7 Gateway                      $1.80–2.64
NAT, disk and registry allowance                      $0.50–2.00
S01 (one node, no Gateway)                            $7.70–9.20
S02–S03 (one to two nodes)                           $9.50–16.64
S02–S03 with two nodes                              $14.30–16.64
At maximum estimated daily cost, 14 days are ~$233.
Billing reports: select corvo-qa and label sre-bench=true.
Some network SKUs do not carry the label. Reconcile those separately.
RATES

if [[ ${1:-} == --inventory ]]; then
    existing=$(lookup container clusters describe "$cluster" --zone="$zone")
    if [[ -n $existing ]]; then
        owned <<<"$existing"
        jq '{name, status, location, currentNodeCount}' <<<"$existing"
    fi
    existing=$(lookup artifacts repositories describe "$registry" --location="$region")
    if [[ -n $existing ]]; then
        owned <<<"$existing"
        jq '{name, sizeBytes}' <<<"$existing"
    fi
fi
