#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname "${BASH_SOURCE[0]}")/gcp.env.sh"
namespace=$1
kube() { kubectl --context="$SRE_BENCH_CONTEXT" -n "$namespace" "$@"; }

case "${2:-}" in
    ensure)
        case "$namespace" in sre-bench-lane-01|sre-bench-lane-02) ;; *) exit 2 ;; esac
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
        case "$namespace" in sre-bench-lane-01|sre-bench-lane-02) ;; *) exit 2 ;; esac
        kube rollout status deployment/astronomy-db --timeout=5m
        # Read the mounted credential only inside the database container.
        kube exec -i deploy/astronomy-db -- sh -ec '
            : "${POSTGRES_PASSWORD:?}" "${SRE_BENCH_APP_DB_PASSWORD:?}"
            for wait_step in $(seq 1 60); do
                if pg_isready -q -h 127.0.0.1 -d astronomy_db; then break; fi
                sleep 2
            done
            exec psql -Xq -v ON_ERROR_STOP=1 -U postgres -d astronomy_db' >/dev/null <<'SQL'
BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_min_error_statement = 'panic';
SET LOCAL password_encryption = 'scram-sha-256';
\getenv pg_admin POSTGRES_PASSWORD
\getenv pg_app SRE_BENCH_APP_DB_PASSWORD
ALTER ROLE postgres PASSWORD :'pg_admin';
ALTER ROLE astronomy_user PASSWORD :'pg_app';
COMMIT;
SQL
        kube exec -i deploy/astronomy-db -- sh -ec '
            config=$(psql -XAt -U postgres -d astronomy_db -c "SHOW hba_file")
            tmp=$(mktemp "$config.XXXXXX")
            cat >"$tmp"
            chown postgres:postgres "$tmp"
            mv "$tmp" "$config"
            psql -Xq -v ON_ERROR_STOP=1 -U postgres -d astronomy_db >/dev/null <<'"'"'SQL'"'"'
DO $check$
BEGIN
    IF EXISTS (SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL) THEN
        RAISE EXCEPTION '"'"'Invalid K656 pg_hba rules'"'"';
    END IF;
END
$check$;
SELECT pg_reload_conf();
SQL
        ' <<'HBA'
local       all           all                              trust
host        all           all                 127.0.0.1/32 trust
host        all           all                 ::1/128      trust
host        astronomy_db  astronomy_user,sre_bench_observer 10.188.0.0/16 scram-sha-256
host        all           all                 all          reject
HBA
        ;;
    *) printf 'Usage: %s <lane-namespace> ensure|install\n' "$0" >&2; exit 2 ;;
esac
