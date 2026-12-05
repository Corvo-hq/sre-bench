BEGIN;
SET LOCAL log_statement = 'none';
SET LOCAL log_min_error_statement = 'panic';
SET LOCAL password_encryption = 'scram-sha-256';
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sre_bench_observer') THEN
        CREATE ROLE sre_bench_observer WITH LOGIN;
        COMMENT ON ROLE sre_bench_observer IS 'K656 sre-bench=true; lane Accounting evidence';
    ELSIF (SELECT shobj_description(oid, 'pg_authid') FROM pg_roles
           WHERE rolname = 'sre_bench_observer') IS DISTINCT FROM 'K656 sre-bench=true; lane Accounting evidence' THEN
        RAISE EXCEPTION 'Observer role has another owner';
    END IF;
END
$$;
ALTER ROLE sre_bench_observer WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS
    PASSWORD :'observer_password';
ALTER ROLE sre_bench_observer SET default_transaction_read_only TO on;
ALTER ROLE sre_bench_observer SET statement_timeout TO '5s';
GRANT CONNECT ON DATABASE astronomy_db TO sre_bench_observer;
GRANT USAGE ON SCHEMA accounting TO sre_bench_observer;
GRANT SELECT (order_id, k656_recorded_at) ON TABLE accounting."order" TO sre_bench_observer;
GRANT SELECT (order_id) ON TABLE accounting.orderitem, accounting.shipping TO sre_bench_observer;
GRANT USAGE ON SCHEMA sre_bench_health TO sre_bench_observer;
GRANT EXECUTE ON FUNCTION sre_bench_health.pg_hba_ready() TO sre_bench_observer;
COMMIT;
