#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
namespace=${1:-}
case "$namespace" in
    sre-bench-lane-01|sre-bench-lane-02) ;;
    *) printf 'Usage: %s <lane-namespace> ensure|install|reset|qualify\n' "$0" >&2; exit 2 ;;
esac
kube() { kubectl --context="$SRE_BENCH_CONTEXT" -n "$namespace" "$@"; }

case "${2:-}" in
    ensure)
        existing=$(kube get secret sre-bench-lane-db --ignore-not-found -o name)
        if [[ -z $existing ]]; then
            # Generate and serialize values in memory. The only reader of stdout is kubectl.
            python3 - "$namespace" <<'PY' | kube create -f -
import json
import secrets
import sys

admin, app = (secrets.token_hex(32) for _ in range(2))
print(json.dumps({
    "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
    "metadata": {
        "name": "sre-bench-lane-db", "namespace": sys.argv[1],
        "labels": {"sre-bench": "true", "sre-bench-card": "k656"},
    },
    "stringData": {
        "postgres-password": admin, "app-password": app,
        "accounting-dsn": f"Host=astronomy-db;Username=astronomy_user;Password={app};Database=astronomy_db",
        "catalog-dsn": f"postgres://astronomy_user:{app}@astronomy-db/astronomy_db?sslmode=disable",
    },
}))
PY
        else
            labelled=$(kube get secrets -l "$labels" --field-selector metadata.name=sre-bench-lane-db -o name)
            [[ $labelled == "$existing" ]]
        fi
        ;;
    install)
        kube rollout status deployment/astronomy-db --timeout=5m
        kube exec deploy/astronomy-db -- /bin/sh /sre-bench-db/db-install.sh >/dev/null
        ;;
    reset|qualify)
        kube rollout status deployment/astronomy-db --timeout=5m
        ready=$(kube exec deploy/astronomy-db -- psql -XAtq -v ON_ERROR_STOP=1 \
            -U postgres -d astronomy_db -c 'SELECT sre_bench_health.pg_hba_ready()')
        if [[ $ready != t ]]; then
            printf 'Unexpected K656 pg_hba rules in %s.\n' "$namespace" >&2
            exit 1
        fi
        printf 'K656 pg_hba rules verified in %s.\n' "$namespace"
        ;;
    *) printf 'Usage: %s <lane-namespace> ensure|install|reset|qualify\n' "$0" >&2; exit 2 ;;
esac
