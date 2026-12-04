#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
context="gke_${project}_${zone}_${cluster}"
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

case "${1:-}" in
    lanes)
        archive=$(chart opentelemetry-demo 0.42.8 c2036741c35424e26bace06471c342f82e4ebcae7a1d2afebb72bd9b427c0aa6 \
            https://github.com/open-telemetry/opentelemetry-helm-charts/releases/download)
        kube wait --for=condition=Established crd/gateways.gateway.networking.k8s.io \
            crd/httproutes.gateway.networking.k8s.io crd/healthcheckpolicies.networking.gke.io --timeout=15m
        python3 infra/render.py edge | kube apply -f -
        for lane in lane-01 lane-02; do
            python3 infra/render.py lane --chart "$archive" --lane "$lane" | kube apply -f -
        done
        kube -n sre-bench-edge wait --for=condition=Programmed gateway/sre-bench --timeout=20m
        ;;
    observability)
        kube get namespace sre-bench-lane-01 sre-bench-lane-02 -o name
        archive=$(chart signoz 1.0.1 caaf58a55b3ce56e93ce5558d9ec2d8b111b643325f3cf8b7de35575ba7af699 \
            https://github.com/SigNoz/charts/releases/download)
        python3 infra/render.py observability | kube apply --server-side -f -
        helm upgrade --install signoz "$archive" --kube-context "$context" --namespace sre-bench-observability \
            --values infra/observability/signoz.yaml --post-renderer ./infra/signoz_post_render.py --timeout 15m
        ;;
    *) printf 'Usage: %s lanes|observability\n' "$0" >&2; exit 2 ;;
esac
