#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
source scripts/lane-pools.sh

kube() { kubectl --context="$SRE_BENCH_CONTEXT" "$@"; }

system_pool=sre-bench-system
lanes=(sre-bench-lane-01 sre-bench-lane-02)
policy=infra/lane/node-placement.yaml
policy_name=sre-bench-k656-lane-placement
field_manager=k656-lane-placement

pool_node() {
    local pool=$1 machine=n2-standard-4 config
    [[ $pool != "$system_pool" ]] || machine=e2-standard-2
    config=$(gc container node-pools describe "$pool" --cluster="$cluster" --zone="$zone" --format=json) || return 1
    verify_pool "$pool" "$machine" <<<"$config" || return 1
    kube get nodes -l "$gke_pool_label=$pool" -o json |
        jq -er --arg pool "$pool" --arg key "$lane_node_label" --arg taint "$lane_taint" '
            .items | if length == 1 then .[0] else error("Expected one node in " + $pool) end |
            select(.metadata.labels["sre-bench"] == "true" and .metadata.labels["sre-bench-card"] == "k656" and
                .metadata.deletionTimestamp == null and (.spec.unschedulable | not) and
                any(.status.conditions[]; .type == "Ready" and .status == "True") and
                (if $pool == "sre-bench-system" then
                    .metadata.labels[$key] == null and (.spec.taints // []) == []
                else
                    .metadata.labels[$key] == $pool and
                    any(.spec.taints[]?; .key == $taint and .value == $pool and .effect == "NoSchedule")
                end)) |
            .metadata.name'
}

pod_placement() {
    jq -e --arg pool "$1" --arg key "$lane_node_label" --arg taint "$lane_taint" '
        .spec.nodeSelector[$key] == $pool and .spec.nodeSelector["cloud.google.com/gke-nodepool"] == $pool and
        any(.spec.tolerations[]?; .key == $taint and .operator == "Equal" and .value == $pool and .effect == "NoSchedule")
    ' >/dev/null
}

probe_admission() {
    local lane pod denied attempt
    for lane in "${lanes[@]}"; do
        for ((attempt = 1; attempt <= 15; attempt++)); do
            if pod=$(kube -n "$lane" run k656-placement-check --image=registry.k8s.io/pause:3.10                 --restart=Never --dry-run=server -o json) && pod_placement "$lane" <<<"$pod"; then
                break
            fi
            sleep 2
        done
        (( attempt <= 15 )) || return 1
        if denied=$(kube -n "$lane" run k656-placement-check --image=registry.k8s.io/pause:3.10             --restart=Never --dry-run=server --overrides='{"spec":{"nodeName":"k656-placement-check"}}' 2>&1); then
            return 1
        fi
        [[ $denied == *"K656 lane Pods must use their dedicated lane pool"* ]] || return 1
    done
}

apply_policy() {
    local binding existing
    local -a new_bindings=()
    for binding in mutatingadmissionpolicybinding validatingadmissionpolicybinding; do
        existing=$(kube get "$binding" "$policy_name" --ignore-not-found -o name)
        [[ -n $existing ]] || new_bindings+=("$binding")
    done
    kube apply --server-side --dry-run=server --field-manager="$field_manager" -f "$policy" >/dev/null
    if ! kube apply --server-side --field-manager="$field_manager" -f "$policy" || ! probe_admission; then
        for binding in "${new_bindings[@]}"; do
            kube delete "$binding" "$policy_name" --ignore-not-found
        done
        printf 'Lane admission failed its Pod dry-run. Pause rollouts and inspect %s.\n' "$policy" >&2
        return 1
    fi
}

verify_lane_pods() {
    local lane=$1 node=$2 active pod
    active=$(kube -n "$lane" get pods -o json | jq -ce '
        [.items[] | select(.status.phase != "Succeeded" and .status.phase != "Failed")] | select(length > 0)
    ') || return 1
    while IFS= read -r pod; do
        pod_placement "$lane" <<<"$pod" &&
            jq -e --arg node "$node" '
                .spec.nodeName == $node and .metadata.deletionTimestamp == null and
                any(.status.conditions[]?; .type == "Ready" and .status == "True")
            ' <<<"$pod" >/dev/null || return 1
    done < <(jq -c '.[]' <<<"$active")
}

verify_system_pods() {
    local node=$1
    kube -n kube-system get deployment kube-dns -o json | jq -e '
        .spec.replicas > 0 and .status.readyReplicas == .spec.replicas and
        .status.observedGeneration >= .metadata.generation
    ' >/dev/null || return 1
    kube -n kube-system get pods -o json | jq -e --arg node "$node" '
        [.items[] | select(.metadata.deletionTimestamp == null and .status.phase != "Succeeded" and
            .status.phase != "Failed" and any(.metadata.ownerReferences[]?; .kind == "ReplicaSet"))] |
        any(.[]; .metadata.labels["k8s-app"] == "kube-dns") and
        all(.[]; .spec.nodeName == $node and any(.status.conditions[]?; .type == "Ready" and .status == "True"))
    ' >/dev/null
}

retire_default_pool() {
    local system_node=$1 pool old_nodes node pods
    pool=$(lookup container node-pools describe default-pool --cluster="$cluster" --zone="$zone")
    if [[ -n $pool ]]; then
        jq -e --arg account "$node_account" '
            .config.serviceAccount == $account and .config.resourceLabels["sre-bench"] == "true" and
            .config.resourceLabels["sre-bench-card"] == "k656"
        ' <<<"$pool" >/dev/null
        old_nodes=$(kube get nodes -l "$gke_pool_label=default-pool" -o json | jq -r '.items[].metadata.name')
        if [[ -n $old_nodes ]]; then
            while IFS= read -r node; do
                pods=$(kube get pods -A --field-selector="spec.nodeName=$node" -o json)
                if ! jq -e '
                    all(.items[]; .status.phase == "Succeeded" or .status.phase == "Failed" or
                        any(.metadata.ownerReferences[]?; .kind == "DaemonSet") or
                        (.metadata.namespace == "kube-system" and
                            any(.metadata.ownerReferences[]?; .kind == "ReplicaSet")))
                ' <<<"$pods" >/dev/null; then
                    printf 'Move active workload Pods off %s before retiring default-pool.\n' "$node" >&2
                    return 1
                fi
            done <<<"$old_nodes"
            while IFS= read -r node; do
                kube cordon "$node"
            done <<<"$old_nodes"
            while IFS= read -r node; do
                kube drain "$node" --ignore-daemonsets --delete-emptydir-data --timeout=5m
            done <<<"$old_nodes"
        fi
    fi
    local attempt
    for ((attempt = 1; attempt <= 30; attempt++)); do
        if verify_system_pods "$system_node"; then
            break
        fi
        sleep 5
    done
    if (( attempt > 30 )); then
        printf 'Shared system Pods are not Ready on %s. Keep default-pool and inspect kube-system.\n' "$system_node" >&2
        return 1
    fi
    if [[ -n $pool ]]; then
        gc container node-pools delete default-pool --cluster="$cluster" --zone="$zone"
    fi
}

mode=${1:---plan}
case "$mode" in
    --plan|--apply|--verify|--retire-default) ;;
    *) printf 'Usage: %s --plan|--apply|--verify|--retire-default\n' "$0" >&2; exit 2 ;;
esac
gc container clusters describe "$cluster" --zone="$zone" --format=json | owned

if [[ $mode == --plan ]]; then
    gc container node-pools list --cluster="$cluster" --zone="$zone" \
        --format='table(name,config.machineType,status,autoscaling.enabled,config.labels,config.taints)'
    kube get nodes -L "$gke_pool_label,$lane_node_label"
    exit 0
fi

system_node=$(pool_node "$system_pool")
for lane in "${lanes[@]}"; do
    node=$(pool_node "$lane")
    printf '%s %s\n' "$lane" "$node"
    if [[ $mode == --verify ]] && ! verify_lane_pods "$lane" "$node"; then
        printf 'Lane %s has missing, unready, or misplaced active Pods.\n' "$lane" >&2
        exit 1
    fi
done

case "$mode" in
    --apply) apply_policy ;;
    --verify)
        probe_admission
        verify_system_pods "$system_node"
        ;;
    --retire-default) retire_default_pool "$system_node" ;;
esac
