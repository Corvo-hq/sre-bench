#!/usr/bin/env bash

remove_default_network() {
    # Audit timestamp for the original corvo-qa activation. A new activation supplies its own timestamp.
    local enabled_at=${1:-2026-12-04T19:47:30.418553Z}
    local current rules name names
    local checker="$(dirname "${BASH_SOURCE[0]}")/default-network-check.py"
    current=$(lookup compute networks describe default)
    [[ -n $current ]] || return 0
    if ! python3 "$checker" network "$enabled_at" <<<"$current"; then
        printf 'Preserving default network outside the verified K656 creation window.\n' >&2
        return 0
    fi
    gc compute instances list --format='json(networkInterfaces.network)' |
        jq -e 'all(.[].networkInterfaces[]?; (.network | endswith("/networks/default") | not))' >/dev/null
    gc compute forwarding-rules list --format='json(network)' |
        jq -e 'all(.[]; ((.network // "") | endswith("/networks/default") | not))' >/dev/null
    gc compute routers list --format='json(network)' |
        jq -e 'all(.[]; ((.network // "") | endswith("/networks/default") | not))' >/dev/null
    rules=$(gc compute firewall-rules list --filter='network:default' --format=json)
    names=$(python3 "$checker" rules "$enabled_at" <<<"$rules")
    printf 'Verified K656 default VPC and firewall provenance and checked for attached resources.\n'
    while IFS= read -r name; do
        [[ -z $name ]] || gc compute firewall-rules delete "$name" --format=none
    done <<<"$names"
    gc compute networks delete default --format=none
}

remove_legacy_builder() {
    local number member policy role=roles/cloudbuild.builds.builder
    number=$(gc projects describe "$project" --format='value(projectNumber)')
    member="serviceAccount:$number@cloudbuild.gserviceaccount.com"
    policy=$(gc projects get-iam-policy "$project" --format=json)
    if ! jq -e --arg role "$role" --arg member "$member" '
            any(.bindings[]; .role == $role and .condition == null and (.members | index($member)))' <<<"$policy" >/dev/null; then
        return 0
    fi
    # An older ADD cannot authorize removal if another caller has since restored the grant.
    gc logging read "log_id(\"cloudaudit.googleapis.com/activity\") AND timestamp>=\"2026-12-04T23:04:13Z\" AND protoPayload.methodName=\"SetIamPolicy\" AND protoPayload.serviceData.policyDelta.bindingDeltas.member=\"$member\" AND protoPayload.serviceData.policyDelta.bindingDeltas.role=\"$role\"" --format=json |
        jq -e --arg member "$member" --arg role "$role" '
            sort_by(.timestamp) | reverse | map(select(
                any(.protoPayload.serviceData.policyDelta.bindingDeltas[]?;
                    .role == $role and .member == $member and .condition == null))) | first |
            .timestamp == "2026-12-04T23:04:13.736575Z" and
            .protoPayload.authenticationInfo.principalEmail == "service-agent-manager@system.gserviceaccount.com" and
            any(.protoPayload.serviceData.policyDelta.bindingDeltas[]?;
                .action == "ADD" and .role == $role and .member == $member and .condition == null)' >/dev/null
    gc projects remove-iam-policy-binding "$project" --member="$member" --role="$role" --condition=None --format=none
}
