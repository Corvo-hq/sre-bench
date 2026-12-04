"""Run a supported public pilot mechanism with no diagnosis agent."""
import argparse
import json
from pathlib import Path
import signal
import time
from uuid import uuid4

from catalog.loader import load_catalog
from injector.catalog_cpu import CatalogCPUClient, CatalogCPUFault
from injector.control import Injector, KubeConfigMaps, Lane
from injector.verifier import Verifier

from harness.gateway import Budget
from harness.lanes import KubeLifecycle
from harness.storage import Journal

from .payments import NEW, payment_service

SUPPORTED = {"R06", "D16"}


def until(check, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if result := check():
            return result
        time.sleep(min(5, max(0, deadline - time.time())))
    raise TimeoutError("Independent verifier did not confirm the required window")


def pilot(args):
    lane = args.lane
    catalog = load_catalog()
    mechanism = catalog[args.fault]
    journal = Journal(args.journal)
    budget = Budget(journal)
    budget.preflight()
    controls = KubeConfigMaps(args.kubeconfig, args.context, writable=True)
    lifecycle = KubeLifecycle(args.kubeconfig, args.context, writable=True)
    verifier = Verifier(KubeConfigMaps(args.kubeconfig, args.context))
    driver = CatalogCPUFault(CatalogCPUClient(args.kubeconfig, args.context), journal)
    injector = Injector(controls, catalog, {"catalog-cpu-cap": driver})
    if args.fault == "D16" and payment_service(controls, lane)["spec"]["selector"] != NEW:
        raise RuntimeError("The payment fixture proxy must be connected before the baseline")
    run = uuid4().hex
    stages = {}

    def record(event, **data):
        journal.append(run, event, lane=lane.name, mechanism=args.fault, **data)
        print(json.dumps({"run": run, "lane": lane.name, "mechanism": args.fault,
                          "stage": event, **data}), flush=True)

    with journal.transaction() as db:
        db.execute("INSERT INTO leases VALUES(?,?,?)", (lane.name, run, time.time() + 2700))
        journal.record(db, run, "pilot_lease_acquired", lane=lane.name, mechanism=args.fault)
    stage = "reset"
    cleanup_ok = False
    try:
        if controls.read(lane)[1] is not None:
            raise RuntimeError("A different run owns this lane")
        traffic = args.condition if args.fault == "R06" else "steady"
        reset = lifecycle.request(lane, "reset", f"{run}:reset", time.time() + 80, traffic=traffic)
        record("reset", checks=reset["checks"])
        stage = "baseline"
        started = time.time()
        stages[stage] = started
        healthy = until(lambda: verifier.healthy_since(lane, started, time.time(), 600), 800)
        record("baseline", start=started, confirmed_at=healthy)
        stage = "inject"
        budget.preflight()
        started = time.time()
        stages[stage] = started
        try:
            injector.inject(lane, run, args.fault, args.condition, args.intensity)
            record("inject", started=started)
            stage = "qualify"
            activated = until(lambda: verifier.qualify(lane, mechanism, started, time.time()), 270)
            record("qualified", breach_start=activated)
        finally:
            injector.restore(lane, run)
            record("restore")
        stage = "recovery"
        recovered = time.time()
        stages[stage] = recovered
        confirmed = until(lambda: verifier.healthy_since(lane, recovered, time.time(), 300, mechanism), 540)
        record("recovery", confirmed_at=confirmed)
    except (RuntimeError, ValueError, KeyError, TimeoutError, KeyboardInterrupt) as error:
        record("failed", failed_stage=stage, reason=str(error))
        return 1
    finally:
        try:
            owned = controls.read(lane)[1]
            if owned is not None and owned["run_id"] == run:
                injector.restore(lane, run)
            if controls.read(lane)[1] is None:
                lifecycle.request(lane, "cleanup", f"{run}:cleanup", time.time() + 80)
                record("cleanup")
                cleanup_ok = True
            if stages:
                lower_bound = min(stages.values())
                windows = [window for window in controls.observations(lane) if window["end"] >= lower_bound]
                journal.append(run, "pilot_observations", windows=windows)
        finally:
            if cleanup_ok:
                with journal.transaction() as db:
                    db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane.name, run))
                    journal.record(db, run, "pilot_lease_released", lane=lane.name)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("journal", type=Path)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("fault", choices=sorted(SUPPORTED))
    parser.add_argument("condition")
    parser.add_argument("intensity", type=int)
    args = parser.parse_args()

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt("Pilot interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(pilot(args))


if __name__ == "__main__":
    main()
