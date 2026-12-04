#!/usr/bin/env bash
export CLOUDSDK_CORE_PROJECT=corvo-qa
export KUBECONFIG=/home/yuankai/.cache/corvo-srebench/kubeconfig
project=$CLOUDSDK_CORE_PROJECT
region=asia-east1
zone=asia-east1-b
prefix=sre-bench-k656
network=$prefix
subnet=$prefix-nodes
proxy_subnet=$prefix-proxy
router=$prefix
nat=$prefix
cluster=$prefix
registry=$prefix
node_account=$prefix-node@$project.iam.gserviceaccount.com
marker='K656 sre-bench=true'
labels='sre-bench=true,sre-bench-card=k656'
cache=${KUBECONFIG%/*}/infra-cache

gc() {
    gcloud --quiet --project="$project" "$@"
}

# A denied or unsuccessful lookup is not evidence that a name is free.
lookup() {
    local diagnostics response
    mkdir -p "$cache" || return 1
    diagnostics=$(mktemp "$cache/gcloud-lookup.XXXXXX") || return 1
    if response=$(gc "$@" --format=json 2>"$diagnostics"); then
        rm -f "$diagnostics"
        printf '%s\n' "$response"
        return 0
    fi
    response=$(<"$diagnostics")
    rm -f "$diagnostics"
    if [[ $response != *'NOT_FOUND'* && $response != *'was not found'* && $response != *'code=404,'* ]]; then
        printf '%s\n' "$response" >&2
        return 1
    fi
}

owned() {
    jq -e '.labels // .resourceLabels | .["sre-bench"] == "true" and .["sre-bench-card"] == "k656"' >/dev/null
}

marked() {
    jq -e --arg marker "$marker" '(.description // "") | startswith($marker)' >/dev/null
}
