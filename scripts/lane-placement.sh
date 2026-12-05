#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh

kube() { kubectl --context="$SRE_BENCH_CONTEXT" "$@"; }

mode=${1:---plan}
case "$mode" in
    --plan|--apply|--verify) ;;
    *) printf 'Usage: %s --plan|--apply|--verify\n' "$0" >&2; exit 2 ;;
esac

lane_label=sre-bench.node-restriction.kubernetes.io/lane
policy=infra/lane/node-placement.yaml
nodes=$(kube get nodes -l cloud.google.com/gke-nodepool=default-pool -o json)
if ! assignments=$(jq -er --arg key "$lane_label" '
    [.items[] | {
        name: .metadata.name,
        version: .metadata.resourceVersion,
        lane: .metadata.labels[$key],
        ready: (
            .metadata.labels["sre-bench"] == "true" and
            .metadata.labels["sre-bench-card"] == "k656" and
            .metadata.deletionTimestamp == null and
            (.spec.unschedulable | not) and
            any(.status.conditions[]; .type == "Ready" and .status == "True")
        )
    }] | sort_by(.name) as $nodes |
    ["sre-bench-lane-01", "sre-bench-lane-02"] as $lanes |
    ($nodes | map(.lane | select(. != null))) as $assigned |
    if ($nodes | length) != 2 or any($nodes[]; .ready | not) then
        error("Expected exactly two Ready, schedulable K656 lane nodes")
    elif ($assigned | unique | length) != ($assigned | length) or ($assigned - $lanes | length) != 0 then
        error("Duplicate or unrecognized lane assignments")
    else
        ($lanes - $assigned) as $unused |
        reduce $nodes[] as $node (
            {next: 0, rows: []};
            if $node.lane == null then
                .rows += [[$unused[.next], $node.name, $node.version, "assign"]] | .next += 1
            else
                .rows += [[$node.lane, $node.name, $node.version, "keep"]]
            end
        ) | .rows[] | @tsv
    end
' <<<"$nodes"); then
    exit 1
fi

if [[ $mode == --apply ]]; then
    kube apply --server-side --dry-run=server --field-manager=k656-lane-placement -f "$policy" >/dev/null
fi

while IFS=$'\t' read -r namespace node version action; do
    printf '%s %s %s\n' "$namespace" "$node" "$action"
    if [[ $mode == --apply && $action == assign ]]; then
        kube label "node/$node" --resource-version="$version" "$lane_label=$namespace"
    elif [[ $mode == --verify ]]; then
        if [[ $action != keep ]]; then
            printf 'Lane %s has no labelled node.\n' "$namespace" >&2
            exit 1
        fi
        kube -n "$namespace" get pods -o json | jq -e --arg key "$lane_label" --arg node "$node" --arg ns "$namespace" '
            [.items[] | select(.status.phase != "Succeeded" and .status.phase != "Failed")] |
            (length > 0) and all(.[]; .spec.nodeName == $node and .spec.nodeSelector[$key] == $ns)
        ' >/dev/null || { printf 'Lane %s has missing or misplaced active Pods.\n' "$namespace" >&2; exit 1; }
    fi
done <<<"$assignments"

if [[ $mode == --apply ]]; then
    kube apply --server-side --field-manager=k656-lane-placement -f "$policy"
fi
