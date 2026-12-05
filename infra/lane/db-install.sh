#!/bin/sh
# Used by the PostgreSQL initdb hook and by lane-credentials.sh install.
set -eu
: "${POSTGRES_PASSWORD:?}" "${SRE_BENCH_APP_DB_PASSWORD:?}"

psql -Xq -v ON_ERROR_STOP=1 -U postgres -d astronomy_db <<'SQL'
BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_min_error_statement = 'panic';
SET LOCAL password_encryption = 'scram-sha-256';
\i /sre-bench-db/db-health.sql
DO $$
BEGIN
    IF NOT sre_bench_health.pg_hba_ready() THEN
        RAISE EXCEPTION 'Unexpected K656 pg_hba rules';
    END IF;
END
$$;
\getenv pg_admin POSTGRES_PASSWORD
\getenv pg_app SRE_BENCH_APP_DB_PASSWORD
ALTER ROLE postgres PASSWORD :'pg_admin';
ALTER ROLE astronomy_user PASSWORD :'pg_app';
ALTER TABLE accounting."order" ADD COLUMN IF NOT EXISTS
    k656_recorded_at timestamptz NOT NULL DEFAULT clock_timestamp();
COMMIT;
SQL

# The optional Secret may be absent on the first deployment, before Terraform provisions it.
if [ -s /sre-bench-observer-db/dsn ]; then
    dsn=$(cat /sre-bench-observer-db/dsn)
    prefix='postgresql://sre_bench_observer:'
    suffix='@astronomy-db:5432/astronomy_db?connect_timeout=5'
    case "$dsn" in
        "$prefix"*"$suffix")
            password=${dsn#"$prefix"}
            password=${password%"$suffix"}
            ;;
        *) printf 'Invalid K656 observer DSN format.\n' >&2; exit 1 ;;
    esac
    case "$password" in
        ''|*[!0123456789abcdef]*) printf 'Invalid K656 observer password format.\n' >&2; exit 1 ;;
    esac
    {
        printf '\\set observer_password %s\n' "$password"
        cat /sre-bench-db/observer.sql
    } | psql -Xq -v ON_ERROR_STOP=1 -U postgres -d astronomy_db
fi
