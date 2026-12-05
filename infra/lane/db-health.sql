CREATE SCHEMA IF NOT EXISTS sre_bench_health;
REVOKE ALL ON SCHEMA sre_bench_health FROM PUBLIC;

CREATE OR REPLACE FUNCTION sre_bench_health.pg_hba_ready() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT COALESCE(bool_and(error IS NULL) AND
        jsonb_agg(jsonb_build_array(type, database, user_name, address, netmask, auth_method, options)
                  ORDER BY rule_number) = '[
        ["local", ["all"], ["all"], null, null, "trust", null],
        ["host", ["all"], ["all"], "127.0.0.1", "255.255.255.255", "trust", null],
        ["host", ["all"], ["all"], "::1", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "trust", null],
        ["host", ["astronomy_db"], ["astronomy_user", "sre_bench_observer"], "10.188.0.0", "255.255.0.0", "scram-sha-256", null],
        ["host", ["all"], ["all"], "all", null, "reject", null]
    ]'::jsonb, false)
    FROM pg_catalog.pg_hba_file_rules;
$$;

REVOKE ALL ON FUNCTION sre_bench_health.pg_hba_ready() FROM PUBLIC;
