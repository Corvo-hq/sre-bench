#!/usr/bin/env bash

gke_pool_label=cloud.google.com/gke-nodepool
lane_node_label=node-restriction.kubernetes.io/sre-bench-lane
lane_taint=sre-bench-lane

verify_pool() {
    local pool=$1 machine=$2
    jq -e --arg pool "$pool" --arg machine "$machine" --arg account "$node_account" \
        --arg zone "$zone" --arg key "$lane_node_label" --arg taint "$lane_taint" '
        .name == $pool and .status == "RUNNING" and .locations == [$zone] and
        .initialNodeCount == 1 and (.autoscaling.enabled | not) and
        .management.autoRepair and .management.autoUpgrade and
        (.config | .machineType == $machine and .serviceAccount == $account and
            .resourceLabels["sre-bench"] == "true" and .resourceLabels["sre-bench-card"] == "k656" and
            (if $pool == "sre-bench-system" then
                (.taints // []) == [] and .labels[$key] == null
            else
                .labels[$key] == $pool and (.taints // []) == [
                    {key: $taint, value: $pool, effect: "NO_SCHEDULE"}
                ]
            end))
    ' >/dev/null || { printf 'Unexpected GKE node pool configuration for %s.\n' "$pool" >&2; return 1; }
}
