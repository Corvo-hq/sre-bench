#!/usr/bin/env bash
set -euo pipefail
script_dir=$(dirname "${BASH_SOURCE[0]}")
source "$script_dir/gcp.env.sh"
source "$script_dir/project-effects.sh"
source "$script_dir/lane-pools.sh"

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

create_lane_pools() {
    local existing pool machine pool_label
    local -a placement

    existing=$(gc container clusters describe "$cluster" --zone="$zone" --format=json)
    owned <<<"$existing"
    if ! jq -e '
        (.autoscaling.autoscalingProfile // "BALANCED") == "BALANCED" and .releaseChannel.channel == "REGULAR"
    ' <<<"$existing" >/dev/null; then
        printf 'K656 lane admission requires BALANCED scheduling and REGULAR release channel.\n' >&2
        return 1
    fi
    bash "$script_dir/maintenance.sh" window

    for pool in sre-bench-system sre-bench-lane-01 sre-bench-lane-02; do
        machine=n2-standard-4
        pool_label="$labels,$lane_node_label=$pool"
        placement=(--node-taints="$lane_taint=$pool:NoSchedule")
        if [[ $pool == sre-bench-system ]]; then
            machine=e2-standard-2
            pool_label="$labels"
            placement=()
        fi
        existing=$(lookup container node-pools describe "$pool" --cluster="$cluster" --zone="$zone")
        if [[ -z $existing ]]; then
            gc container node-pools create "$pool" --cluster="$cluster" --zone="$zone" --node-locations="$zone" \
                --machine-type="$machine" --num-nodes=1 --disk-type=pd-standard --disk-size=30 \
                --enable-private-nodes --workload-metadata=GKE_METADATA --service-account="$node_account" \
                --enable-autorepair --enable-autoupgrade --labels="$labels" --node-labels="$pool_label" \
                "${placement[@]}"
            existing=$(gc container node-pools describe "$pool" --cluster="$cluster" --zone="$zone" --format=json)
        fi
        verify_pool "$pool" "$machine" <<<"$existing"
        kubectl --context="$SRE_BENCH_CONTEXT" wait nodes -l "$gke_pool_label=$pool" \
            --for=condition=Ready --timeout=10m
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
            --machine-type=e2-standard-2 --num-nodes=1 \
            --disk-type=pd-standard --disk-size=30 --labels="$labels" --node-labels="$labels" \
            --logging=SYSTEM --monitoring=SYSTEM --no-enable-managed-prometheus
    else
        owned <<<"$existing"
    fi

    umask 077
    gc container clusters get-credentials "$cluster" --zone="$zone" --dns-endpoint
    create_lane_pools
}

create_observability_pool() {
    local existing pool=sre-bench-obs
    existing=$(gc container clusters describe "$cluster" --zone="$zone" --format=json)
    owned <<<"$existing"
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
    lane-pools) create_lane_pools ;;
    observability-pool) create_observability_pool ;;
    *) printf 'Usage: %s prepare|cluster|lane-pools|observability-pool\n' "$0" >&2; exit 2 ;;
esac
