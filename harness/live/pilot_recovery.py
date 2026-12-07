"""Recover one interrupted pilot or attach an operator note to a recorded attempt."""
import argparse
from pathlib import Path
from injector.control import Lane
from harness.storage import Journal
from .coordination import lease_for, local_locks, release_after_cleanup, released_after_cleanup, writer
from .pilot import archive_observations, cleanup_health, clients, verify_cleanup
from .reset import GENERATION


def events(journal, run):
    return {event["kind"]: event["payload"] for event in journal.events(run)}


def note(args):
    journal = Journal(args.journal.resolve())
    if "pilot_lease_acquired" not in events(journal, args.run):
        raise ValueError("Operator notes require a recorded pilot attempt")
    journal.append(args.run, "pilot_operator_note", source="operator", code=args.code, text=args.text)


def recover(args):
    journal = Journal(args.journal.resolve())
    lane, run = args.lane, args.run
    if not GENERATION.fullmatch(run):
        raise ValueError("Pilot run identity must be a UUID")
    facts = events(journal, run)
    attempt = facts.get("pilot_lease_acquired") or facts.get("product_preflight_intent", {})
    claim = facts.get("cluster_lease_intent", {})
    if claim.get("lane") != lane.name or (attempt and attempt.get("lane") != lane.name):
        raise ValueError("Journal run does not match the requested lane")
    lease = lease_for(args)
    release_events = {"pilot_lease_released", "product_preflight_pilot_lease_released"}
    if release_events.intersection(facts):
        return
    # Prove the previous local writer stopped before replacing its cluster Lease.
    with local_locks(None, journal.path.parent / f"k656-queue-{lane.name}.lock",
                     journal.path.parent / f"{lane.name}.lock"):
        if release_events.intersection(events(journal, run)):
            return
        if released_after_cleanup(lease, journal, run):
            journal.append(run, "pilot_lease_released", source="pilot-recovery", lane=lane.name)
            return
        controls, lifecycle, injector, catalog_cpu = clients(args, journal)
        with writer(lease, journal, run, "pilot", recovery=True) as fence:
            with journal.transaction() as db:
                current = db.execute("SELECT run_id FROM leases WHERE lane=?", (lane.name,)).fetchone()
            if current and current["run_id"] != run:
                raise RuntimeError("Another run owns the local lane journal")
            fence.begin_restore()
            profile = controls.read(lane)[1]
            if (profile and profile["run_id"] != run) or lifecycle.active_generation(lane) not in (None, run):
                raise RuntimeError("Lane contains a different run's active work")
            if profile:
                injector.restore(lane, run)
            catalog_cpu.restore_healthy(lane, run)
            plan = facts.get("reset_generation") or facts.get("product_preflight_reset_generation", {})
            archive_observations(journal, controls, lane, run, "pilot-recovery")
            mechanism = injector.catalog.get(attempt.get("mechanism"))

            def healthy():
                confirmed = cleanup_health(controls, lifecycle, fence, lane, run, mechanism)
                archive_observations(journal, controls, lane, run, "pilot-recovery")
                journal.append(run, "pilot_recovered", source="pilot-recovery", confirmed_at=confirmed)

            verify_cleanup(controls, lifecycle, lane, run, attempt.get("workloads", ()),
                           plan.get("kafka_topic"), plan.get("previous"),
                           "cart_fixture_intent" in facts, "legacy_fixture_intent" in facts,
                           postgres="postgres_fixture_intent" in facts, finish_health=healthy)
            with journal.transaction() as db:
                db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane.name, run))
            release_after_cleanup(fence, journal, run, lane=lane.name)
            journal.append(run, "pilot_lease_released", source="pilot-recovery", lane=lane.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)
    recovery = sub.add_parser("recover")
    recovery.add_argument("journal", type=Path)
    recovery.add_argument("lane", type=Lane)
    recovery.add_argument("run")
    recovery.add_argument("--kubeconfig", type=Path, required=True)
    recovery.add_argument("--context", required=True)
    recovery.add_argument("--lease-uid", required=True)
    recovery.add_argument("--previous-writer-stopped", action="store_true", required=True)
    recovery.set_defaults(command=recover)
    diagnosis = sub.add_parser("note")
    diagnosis.add_argument("journal", type=Path)
    diagnosis.add_argument("run")
    diagnosis.add_argument("--code", required=True, choices=("infra-interruption", "qualification", "operator"))
    diagnosis.add_argument("--text", required=True)
    diagnosis.set_defaults(command=note)
    args = parser.parse_args()
    args.command(args)


if __name__ == "__main__":
    main()
