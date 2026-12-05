#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

cat <<'RATES'
K656 pilot, asia-east1, USD/day (planning estimate, before credits)
Google Cloud public pricing checked 2026-12-05
One n2-standard-4 at $0.224904/hour                         $5.40
Two n2-standard-4 at $0.224904/hour                        $10.80
Dedicated observability node with 30 GiB standard PD       $5.45
One zonal GKE control plane                               $2.40
One regional internal L7 Gateway allowance            $1.80–2.64
NAT, disk and registry allowance                      $0.50–2.00
S01 (one node, no Gateway)                            $8.30–9.80
S02 (one to two lane nodes, one Gateway)             $10.10–17.84
S03 (S02 plus observability node)                    $15.55–23.29
Pilot (two lane nodes, observability, two Gateways)  $22.75–25.93
At the upper pilot estimate, 14 days are ~$363.
Billing reports: select corvo-qa and label sre-bench=true.
Some network SKUs do not carry the label. Reconcile those separately.
Rates: https://cloud.google.com/products/compute/pricing/general-purpose
       https://cloud.google.com/compute/disks-image-pricing
       https://cloud.google.com/kubernetes-engine/pricing
       https://cloud.google.com/vpc/pricing#lb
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
