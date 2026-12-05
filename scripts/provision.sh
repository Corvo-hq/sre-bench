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

ensure_lane_capacity() {
    local pool deadline=$((SECONDS + 600))
    pool=$(gc container node-pools describe default-pool --cluster="$cluster" --zone="$zone" --format=json)
    jq -e --arg account "$node_account" '
        .config | .serviceAccount == $account and
        .resourceLabels["sre-bench"] == "true" and .resourceLabels["sre-bench-card"] == "k656"
    ' <<<"$pool" >/dev/null
    if ! jq -e '.autoscaling | .enabled and .minNodeCount == 2 and .maxNodeCount == 2' <<<"$pool" >/dev/null; then
        gc container clusters update "$cluster" --zone="$zone" --node-pool=default-pool \
            --enable-autoscaling --min-nodes=2 --max-nodes=2
    fi

    until kubectl --context="$SRE_BENCH_CONTEXT" get nodes -l cloud.google.com/gke-nodepool=default-pool -o json |
        jq -e '[.items[] | select(.metadata.deletionTimestamp == null and (.spec.unschedulable | not) and
            any(.status.conditions[]; .type == "Ready" and .status == "True"))] | length >= 2' >/dev/null; do
        if (( SECONDS >= deadline )); then
            printf 'Timed out waiting for two schedulable K656 lane nodes.\n' >&2
            return 1
        fi
        sleep 10
    done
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
            --machine-type=n2-standard-4 --num-nodes=2 --enable-autoscaling --min-nodes=2 --max-nodes=2 \
            --disk-type=pd-standard --disk-size=30 --labels="$labels" --node-labels="$labels" \
            --logging=SYSTEM --monitoring=SYSTEM --no-enable-managed-prometheus
    else
        owned <<<"$existing"
    fi

    umask 077
    gc container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
    ensure_lane_capacity
    kubectl --context="gke_${project}_${zone}_${cluster}" wait nodes --all --for=condition=Ready --timeout=10m
}

create_observability_pool() {
    local existing pool=sre-bench-obs
    existing=$(gc container clusters describe "$cluster" --zone="$zone" --format=json)
    owned <<<"$existing"
    ensure_lane_capacity
    existing=$(lookup container node-pools describe "$pool" --cluster="$cluster" --zone="$zone")
    if [[ -z $existing ]]; then
        gc container node-pools create "$pool" --cluster="$cluster" --zone="$zone" \
            --machine-type=n2-standard-4 --num-nodes=1 --disk-type=pd-standard --disk-size=30 \
            --enable-private-nodes --workload-metadata=GKE_METADATA --service-account="$node_account" \
            --enable-autorepair --enable-autoupgrade --labels="$labels" --node-labels="$labels" \
            --node-taints=sre-bench-role=observability:NoSchedule
        existing=$(gc container node-pools describe "$pool" --cluster="$cluster" --zone="$zone" --format=json)
    fi
    jq -e --arg account "$node_account" '
        .config | (.resourceLabels["sre-bench"] == "true" and .resourceLabels["sre-bench-card"] == "k656") and
        .serviceAccount == $account and .machineType == "n2-standard-4" and
        any(.taints[]?; .key == "sre-bench-role" and .value == "observability" and .effect == "NO_SCHEDULE")
    ' <<<"$existing" >/dev/null
    kubectl --context="$SRE_BENCH_CONTEXT" wait nodes -l "cloud.google.com/gke-nodepool=$pool" \
        --for=condition=Ready --timeout=10m
}

case "${1:-}" in
    prepare) prepare ;;
    cluster) create_cluster ;;
    observability-pool) create_observability_pool ;;
    *) printf 'Usage: %s prepare|cluster|observability-pool\n' "$0" >&2; exit 2 ;;
esac
