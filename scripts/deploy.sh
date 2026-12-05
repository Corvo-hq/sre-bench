#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
context=$SRE_BENCH_CONTEXT
kube() { kubectl --context="$context" "$@"; }

chart() {
    local name=$1 version=$2 digest=$3 upstream=$4
    local archive="$cache/$name-$version.tgz"
    mkdir -p "$cache"
    if [[ ! -f $archive ]]; then
        curl --fail --silent --show-error --location \
            "$upstream/$name-$version/$name-$version.tgz" --output "$archive.download"
        printf '%s  %s\n' "$digest" "$archive.download" | sha256sum --check --status
        mv "$archive.download" "$archive"
    fi
    printf '%s  %s\n' "$digest" "$archive" | sha256sum --check --status
    printf '%s\n' "$archive"
}

ensure_clickhouse_secret() {
    local name=$1 username=$2 namespace=sre-bench-observability existing labelled
    existing=$(kube -n "$namespace" get secret "$name" --ignore-not-found -o name)
    if [[ -n $existing ]]; then
        labelled=$(kube -n "$namespace" get secrets -l "$labels" --field-selector "metadata.name=$name" -o name)
        if [[ $labelled != "$existing" ]]; then
            printf 'Cannot verify K656 ownership of Secret %s/%s.\n' "$namespace" "$name" >&2
            return 1
        fi
        return
    fi
    python3 - "$namespace" "$name" "$username" <<'PY' | kube create -f -
import hashlib
import json
import secrets
import sys

password = secrets.token_hex(32)
print(json.dumps({
    "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
    "metadata": {
        "namespace": sys.argv[1], "name": sys.argv[2],
        "labels": {"sre-bench": "true", "sre-bench-card": "k656"},
    },
    "stringData": {
        "username": sys.argv[3], "password": password,
        "password_sha256_hex": hashlib.sha256(password.encode()).hexdigest(),
    },
}))
PY
}

case "${1:-}" in
    lanes)
        archive=$(chart opentelemetry-demo 0.42.8 c2036741c35424e26bace06471c342f82e4ebcae7a1d2afebb72bd9b427c0aa6 \
            https://github.com/open-telemetry/opentelemetry-helm-charts/releases/download)
        kube wait --for=condition=Established crd/gateways.gateway.networking.k8s.io \
            crd/httproutes.gateway.networking.k8s.io crd/healthcheckpolicies.networking.gke.io --timeout=15m
        python3 infra/render.py edge | kube apply -f -
        for lane in lane-01 lane-02; do
            namespace="sre-bench-$lane"
            rendered=$(mktemp "$cache/lane.XXXXXX")
            trap 'rm -f "$rendered"' EXIT
            python3 infra/render.py lane --chart "$archive" --lane "$lane" >"$rendered"
            python3 infra/render.py partition --group namespace <"$rendered" | kube apply -f -
            bash scripts/lane-credentials.sh "$namespace" ensure
            python3 infra/render.py partition --group infrastructure <"$rendered" | kube apply -f -
            bash scripts/lane-credentials.sh "$namespace" install
            python3 infra/render.py partition --group db-clients <"$rendered" | kube apply -f -
            bash scripts/lifecycle-rbac.sh "$namespace"
            for application in accounting product-catalog; do
                kube -n "$namespace" rollout status "deployment/$application" --timeout=5m
            done
            rm -f "$rendered"
            trap - EXIT
        done
        kube -n sre-bench-edge wait --for=condition=Programmed gateway/sre-bench --timeout=20m
        ;;
    observability)
        kube get namespace sre-bench-lane-01 sre-bench-lane-02 -o name
        bash scripts/provision.sh observability-pool
        archive=$(chart signoz 1.0.1 caaf58a55b3ce56e93ce5558d9ec2d8b111b643325f3cf8b7de35575ba7af699 \
            https://github.com/SigNoz/charts/releases/download)
        SRE_BENCH_API_IPS=$(kube -n default get service kubernetes -o jsonpath='{.spec.clusterIP}')
        endpoints=$(kube -n default get endpointslices -l kubernetes.io/service-name=kubernetes \
            -o jsonpath='{.items[?(@.addressType=="IPv4")].endpoints[*].addresses[*]}')
        export SRE_BENCH_API_IPS="$SRE_BENCH_API_IPS $endpoints"
        python3 infra/render.py observability | kube apply --server-side -f -
        ensure_clickhouse_secret sre-bench-clickhouse-auth sre_bench_signoz
        ensure_clickhouse_secret sre-bench-clickhouse-operator-auth clickhouse_operator
        helm upgrade --install signoz "$archive" --kube-context "$context" --namespace sre-bench-observability \
            --values infra/observability/signoz.yaml --post-renderer ./infra/signoz_post_render.py --timeout 15m
        ;;
    *) printf 'Usage: %s lanes|observability\n' "$0" >&2; exit 2 ;;
esac
