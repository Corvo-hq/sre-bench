"""Operate the reversible, synthetic-only lane Accounting lock fixture."""
import argparse
from pathlib import Path
import re
import subprocess

from injector.fence import start_write

from injector.control import KubeConfigMaps, Lane

from .deploy import command

NAME = re.compile(r"[0-9a-f]{32}")
PSQL = ("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "astronomy_db")
FIXTURE = "k656_runtime.anchor"
HOLD_SECONDS = {5, 10, 20, 60}


def psql(client, lane, sql):
    return command(client, lane, ["exec", "deploy/astronomy-db", "--", *PSQL, "-c", sql]).strip()


def require_fixture(client, lane):
    if psql(client, lane, """SELECT count(*) FROM pg_trigger
       WHERE tgname='k656_fixture_b'
         AND tgrelid='accounting.shipping'::regclass AND tgenabled='O'
         AND tgfoid=to_regprocedure('k656_runtime.apply_record()');""") != "1":
        raise RuntimeError("Install the synthetic Accounting order-key fixture before the baseline")


def install(client, lane):
    if client.read(lane)[1] is not None:
        raise RuntimeError("Clear the fault profile before installing the SQL fixture")
    psql(client, lane, f"""BEGIN;
    SET LOCAL lock_timeout='2s';
    CREATE SCHEMA IF NOT EXISTS k656_runtime;
    CREATE TABLE IF NOT EXISTS {FIXTURE} (fixture_key text PRIMARY KEY);
    INSERT INTO {FIXTURE} VALUES ('dataset-a'), ('dataset-b') ON CONFLICT DO NOTHING;
    CREATE OR REPLACE FUNCTION k656_runtime.apply_record() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
    BEGIN
        IF NEW.street_address ~ '^[12] K656 Pilot Way [0-9a-f]{{32}}$' THEN
            PERFORM 1 FROM {FIXTURE}
            WHERE fixture_key = CASE left(NEW.street_address, 1)
                WHEN '1' THEN 'dataset-a' ELSE 'dataset-b' END FOR UPDATE;
        END IF;
        RETURN NEW;
    END $$;
    CREATE OR REPLACE TRIGGER k656_fixture_b
        BEFORE INSERT ON accounting.shipping FOR EACH ROW
        EXECUTE FUNCTION k656_runtime.apply_record();
    COMMIT;""")
    require_fixture(client, lane)


def remove(client, lane, run_id):
    if NAME.fullmatch(run_id) is None or client.read(lane)[1] is not None:
        raise RuntimeError("Clear the owned profile before removing the SQL fixture")
    if psql(client, lane, f"""SELECT count(*) FROM pg_stat_activity
            WHERE datname=current_database() AND application_name='k656-session-{run_id}';""") != "0":
        raise RuntimeError("The SQL fixture still has an active session")
    psql(client, lane, """BEGIN;
    SET LOCAL lock_timeout='2s';
    DROP TRIGGER IF EXISTS k656_fixture_b ON accounting.shipping;
    DROP FUNCTION IF EXISTS k656_runtime.apply_record();
    DROP TABLE IF EXISTS k656_runtime.anchor;
    DROP SCHEMA IF EXISTS k656_runtime;
    COMMIT;""")
    if psql(client, lane, """SELECT count(*) FROM pg_trigger
        WHERE tgrelid='accounting.shipping'::regclass AND tgname='k656_fixture_b';""") != "0":
        raise RuntimeError("The SQL fixture still has an active trigger")


def remove_legacy(client, lane):
    if client.read(lane)[1] is not None:
        raise RuntimeError("Migration requires an idle lane")
    psql(client, lane, """BEGIN;
    SET LOCAL lock_timeout='2s';
    DROP TRIGGER IF EXISTS k656_lock_synthetic_order_key ON accounting.shipping;
    DROP FUNCTION IF EXISTS k656_harness.lock_synthetic_order_key();
    DROP TABLE IF EXISTS k656_harness.accounting_order_keys;
    DROP SCHEMA IF EXISTS k656_harness;
    COMMIT;""")


def waiting(client, lane):
    return psql(client, lane, """SELECT count(*) FROM pg_stat_activity writer
      JOIN pg_stat_activity holder ON holder.pid = ANY(pg_blocking_pids(writer.pid))
      WHERE writer.datname=current_database() AND writer.wait_event_type='Lock'
        AND holder.application_name ~ '^k656-session-[0-9a-f]{32}$'
        AND holder.query LIKE '%pg_sleep%';""") != "0"


class PostgresLockFault:
    def __init__(self, client):
        self.client = client
        self.process = None

    def inject(self, lane, run_id, intensity):
        _, profile = self.client.read(lane)
        if NAME.fullmatch(run_id) is None or not profile or profile["run_id"] != run_id or (
            profile["condition"] not in {"dataset-a", "dataset-b"} or intensity not in HOLD_SECONDS
        ):
            raise ValueError("Unexpected synthetic order-key lock profile")
        require_fixture(self.client, lane)
        dataset = profile["condition"]
        # Build a queue across multiple transactions while bounding individual writes' lock waits.
        holds = (20, 20, 20) if intensity == 60 else (intensity,)
        args = [*self.client.command, "--namespace", lane.namespace, "exec", "deploy/astronomy-db",
                "--", "env", f"PGAPPNAME=k656-session-{run_id}", *PSQL]
        for seconds in holds:
            args.extend(("-c", f"""BEGIN;
            SET LOCAL statement_timeout='{seconds + 2}s';
            SET LOCAL lock_timeout='1s';
            SELECT fixture_key FROM {FIXTURE} WHERE fixture_key='{dataset}' FOR UPDATE;
            SELECT pg_sleep({seconds});
            ROLLBACK;"""))
        self.process = start_write(lane, args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def restore(self, lane, run_id):
        if NAME.fullmatch(run_id) is None:
            raise ValueError("Unexpected synthetic order-key lock run ID")
        psql(self.client, lane, f"""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE datname=current_database() AND usename=current_user AND backend_type='client backend'
          AND pid <> pg_backend_pid() AND application_name='k656-session-{run_id}';""")
        if self.process:
            self.process.wait(timeout=10)
            self.process = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    args = parser.parse_args()
    install(KubeConfigMaps(args.kubeconfig, args.context, writable=True), args.lane)


if __name__ == "__main__":
    main()
