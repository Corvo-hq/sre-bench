#!/usr/bin/env bash
# Run as the K656 operator to renew only the demo worker's credentials.
set +x
set -euo pipefail
umask 077

source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
output="$SRE_BENCH_CACHE/demo-worker.kubeconfig"
if [[ "$output" != /* || "$output" == "$KUBECONFIG" || "$output" -ef "$KUBECONFIG" ]]; then
    printf '%s\n' 'Use a private absolute cache path distinct from the operator kubeconfig.' >&2
    exit 1
fi

worker=sre-bench-demo-worker
namespace=sre-bench-public
kubectl_operator=(kubectl --kubeconfig "$KUBECONFIG" --context "$SRE_BENCH_CONTEXT" --request-timeout=15s)
cluster_config=$("${kubectl_operator[@]}" config view --raw --flatten -o json |
    jq -ce --arg context "$SRE_BENCH_CONTEXT" '
        . as $config
        | (.contexts[] | select(.name == $context).context.cluster) as $cluster
        | $config.clusters[] | select(.name == $cluster).cluster
        | select((.server | startswith("https://")) and (.["certificate-authority-data"] | length > 0))
        | {server, "certificate-authority-data"} +
          (if has("tls-server-name") then {"tls-server-name"} else {} end)
    ')

temporary=$(mktemp "$output.XXXXXX")
trap 'rm -f -- "$temporary"' EXIT
"${kubectl_operator[@]}" -n "$namespace" create token "$worker" --duration=1h -o json |
    jq -e --arg context "$SRE_BENCH_CONTEXT" --argjson cluster "$cluster_config" --arg user "$worker" '
        .status
        | select((.expirationTimestamp | fromdateiso8601) > (now + 1200))
        | .token | select(type == "string" and length > 0) | {
            apiVersion: "v1",
            kind: "Config",
            clusters: [{name: $context, cluster: $cluster}],
            contexts: [{name: $context, context: {cluster: $context, user: $user}}],
            "current-context": $context,
            users: [{name: $user, user: {token: .}}]
        }
    ' > "$temporary"

kubectl --kubeconfig "$temporary" --context "$SRE_BENCH_CONTEXT" --request-timeout=15s auth whoami -o json |
    jq -e --arg expected "system:serviceaccount:$namespace:$worker" '.status.userInfo.username == $expected' >/dev/null
mv -fT -- "$temporary" "$output"
