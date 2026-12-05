#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"

# Four hours daily, from 02:00 to 06:00 in Asia/Taipei.
window_start=2020-01-01T18:00:00Z
window_end=2020-01-01T22:00:00Z
recurrence=FREQ=DAILY

describe_cluster() {
    cluster_info=$(gc container clusters describe "$cluster" --zone="$zone" --format=json)
    owned <<<"$cluster_info"
}

verify_window() {
    jq -e --arg recurrence "$recurrence" '
        .maintenancePolicy.window.recurringWindow |
        .recurrence == $recurrence and
        (.window.startTime | endswith("T18:00:00Z")) and
        (.window.endTime | endswith("T22:00:00Z"))
    ' <<<"$cluster_info" >/dev/null
}

usage() {
    printf 'Usage: %s window | set|verify pilot|official START_UTC END_UTC\n' "$0" >&2
    exit 2
}

case "${1:-}" in
    window)
        [[ $# == 1 ]] || usage
        describe_cluster
        if ! verify_window; then
            gc container clusters update "$cluster" --zone="$zone" \
                --maintenance-window-start="$window_start" --maintenance-window-end="$window_end" \
                --maintenance-window-recurrence="$recurrence"
            describe_cluster
        fi
        verify_window
        ;;
    set|verify)
        [[ $# == 4 && ( $2 == pilot || $2 == official ) ]] || usage
        time_pattern='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
        for timestamp in "$3" "$4"; do
            [[ $timestamp =~ $time_pattern && $(date -u -d "$timestamp" +%Y-%m-%dT%H:%M:%SZ) == "$timestamp" ]] || usage
        done
        [[ $3 < $4 && $(date -u +%Y-%m-%dT%H:%M:%SZ) < $4 ]] || usage
        describe_cluster
        verify_window || { printf 'Configure the recurring maintenance window first.\n' >&2; exit 1; }
        exclusion="$prefix-$2"
        current_exclusion() {
            jq -c --arg key "$exclusion" '.maintenancePolicy.window.maintenanceExclusions[$key]' <<<"$cluster_info"
        }
        exclusion_covers_run() {
            current_exclusion | jq -e --arg start "$3" --arg end "$4" '
                .maintenanceExclusionOptions.scope == "NO_MINOR_OR_NODE_UPGRADES" and
                (.startTime | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601) <= ($start | fromdateiso8601) and
                (.endTime | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601) >= ($end | fromdateiso8601)
            ' >/dev/null
        }
        if [[ $1 == set && $(current_exclusion) == null ]]; then
            gc container clusters update "$cluster" --zone="$zone" \
                --add-maintenance-exclusion-name="$exclusion" --add-maintenance-exclusion-start="$3" \
                --add-maintenance-exclusion-end="$4" --add-maintenance-exclusion-scope=no_minor_or_node_upgrades
            describe_cluster
        fi
        if ! exclusion_covers_run "$@"; then
            printf 'Maintenance exclusion %s does not cover %s through %s.\n' "$exclusion" "$3" "$4" >&2
            exit 1
        fi
        printf 'Maintenance exclusion %s covers %s through %s.\n' "$exclusion" "$3" "$4"
        ;;
    *) usage ;;
esac
