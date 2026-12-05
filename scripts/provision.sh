#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
source "$(dirname "${BASH_SOURCE[0]}")/project-effects.sh"

prepare() {
    local services enabled_at=
    services=$(gc services list --enabled --filter='config.name=compute.googleapis.com' --format='value(config.name)')
    if [[ -z $services ]]; then
        enabled_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    fi
    gc services enable compute.googleapis.com container.googleapis.com \
        artifactregistry.googleapis.com iam.googleapis.com cloudresourcemanager.googleapis.com
    remove_default_network "$enabled_at"
    gc compute regions describe "$region" --format=json |
        jq -er '.quotas | map(select(.metric as $m | ["CPUS","N2_CPUS","DISKS_TOTAL_GB","IN_USE_ADDRESSES"] | index($m))) |
            .[] | "\(.metric): \(.limit - .usage) available"'

    local existing
    existing=$(lookup compute networks describe "$network")
    if [[ -z $existing ]]; then
        gc compute networks create "$network" --subnet-mode=custom --description="$marker"
    else
        marked <<<"$existing"
    fi

    existing=$(lookup compute networks subnets describe "$subnet" --region="$region")
    if [[ -z $existing ]]; then
        gc compute networks subnets create "$subnet" --network="$network" --region="$region" \
            --range=10.187.0.0/24 --secondary-range=k656-pods=10.188.0.0/16,k656-services=10.189.0.0/20 \
            --enable-private-ip-google-access --description="$marker"
    else
        marked <<<"$existing"
    fi

    existing=$(lookup compute networks subnets describe "$proxy_subnet" --region="$region")
    if [[ -z $existing ]]; then
        gc compute networks subnets create "$proxy_subnet" --network="$network" --region="$region" \
            --range=10.187.4.0/23 --purpose=REGIONAL_MANAGED_PROXY --role=ACTIVE --description="$marker"
    else
        marked <<<"$existing"
    fi

    existing=$(lookup compute routers describe "$router" --region="$region")
    if [[ -z $existing ]]; then
        gc compute routers create "$router" --network="$network" --region="$region" --description="$marker"
        existing=$(lookup compute routers describe "$router" --region="$region")
    fi
    marked <<<"$existing"
    if ! jq -e --arg nat "$nat" 'any(.nats[]?; .name == $nat)' <<<"$existing" >/dev/null; then
        gc compute routers nats create "$nat" --router="$router" --region="$region" \
            --auto-allocate-nat-external-ips --nat-custom-subnet-ip-ranges="$subnet:ALL"
    fi

    existing=$(lookup artifacts repositories describe "$registry" --location="$region")
    if [[ -z $existing ]]; then
        gc artifacts repositories create "$registry" --location="$region" --repository-format=docker \
            --description="$marker" --labels="$labels" --immutable-tags
    else
        owned <<<"$existing"
    fi

    existing=$(lookup iam service-accounts describe "$node_account")
    if [[ -z $existing ]]; then
        gc iam service-accounts create "$prefix-node" --display-name='SRE Bench K656 GKE nodes' \
            --description="$marker; GKE node identity"
    else
        marked <<<"$existing"
    fi
    gc projects add-iam-policy-binding "$project" --role=roles/container.defaultNodeServiceAccount \
        --member="serviceAccount:$node_account" --condition=None --format=none
}

create_cluster() {
    local existing
    existing=$(lookup container clusters describe "$cluster" --zone="$zone")
    if [[ -z $existing ]]; then
        gc container clusters create "$cluster" --zone="$zone" --network="$network" --subnetwork="$subnet" \
            --enable-ip-alias --cluster-secondary-range-name=k656-pods --services-secondary-range-name=k656-services \
            --enable-private-nodes --no-enable-ip-access --enable-dns-access \
            --enable-dataplane-v2 --gateway-api=standard --release-channel=regular \
            --workload-pool="$project.svc.id.goog" --service-account="$node_account" \
            --machine-type=n2-standard-4 --num-nodes=1 --enable-autoscaling --min-nodes=1 --max-nodes=2 \
            --disk-type=pd-standard --disk-size=30 --labels="$labels" --node-labels="$labels" \
            --logging=SYSTEM --monitoring=SYSTEM --no-enable-managed-prometheus
    else
        owned <<<"$existing"
    fi

    umask 077
    gc container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
    kubectl --context="gke_${project}_${zone}_${cluster}" wait nodes --all --for=condition=Ready --timeout=10m
}

case "${1:-}" in
    prepare) prepare ;;
    cluster) create_cluster ;;
    *) printf 'Usage: %s prepare|cluster\n' "$0" >&2; exit 2 ;;
esac
