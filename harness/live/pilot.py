"""Run a supported public pilot mechanism with no diagnosis agent."""
import argparse
import json
from math import ceil
from pathlib import Path
import signal
import subprocess
import time
from uuid import uuid4

from catalog.loader import load_catalog
from injector.catalog_cpu import CatalogCPUClient, CatalogCPUFault
from injector.control import ImageAttestation, Injector, KubeConfigMaps, Lane
from injector.verifier import Verifier

from harness.gateway import Budget
from harness.lanes import KubeLifecycle
from harness.storage import Journal

from . import cart_cache, shipping_legacy
from .api import OBSERVER_EVIDENCE
from .deploy import command, wait_ready
from .proxy import ROUTES, image as proxy_image, install as install_proxy, service
from .evidence import CheckoutLog, catalog_cpu_samples, ledger, merge_samples, samples
from .kafka_quota import KafkaQuotaFault
from .observer import query as observe, require_pg_hba_ready
from .postgres_lock import PostgresLockFault, require_fixture
from .probe import BUCKET
from .reset import prepare, require_generation, restore as restore_topic
from .variant_rollout import READER, matches, profile_cleared, rollout, state

SUPPORTED = {"C01", "C04", "R06", "D16", "R10", "N11", "N12", "D17", "T21", "T22",
             "V24", "V28", "K30", "K31", "I34", "I35"}
MODE_ROUTES = {"D16": ROUTES["payment"], "R10": ROUTES["shipping"], "N12": ROUTES["quote"],
               "D17": ROUTES["quote"], "I35": ROUTES["quote"], "N11": ROUTES["payment-hop"],
               "K31": ROUTES["quote"], "V24": ROUTES["shipping"]}
VARIANT_WORKLOADS = {"C01": ("checkout",), "C04": ("accounting",), "N12": ("shipping",), "T22": ("cart",),
                     "V24": ("shipping",), "V28": ("shipping",), "I34": ("product-catalog",),
                     "K30": ("checkout",), "K31": ("checkout", "shipping")}
BASELINE_OBSERVATION_TIMEOUT = 1200
RECOVERY_OBSERVATION_TIMEOUT = 720
WARMUP_SECONDS = 75
WARMUP_TIMEOUT = 210
RESTORE_PROPAGATION_TIMEOUT = 150
SETTLE_SECONDS = 30


def until(check, seconds, reason="Independent verifier did not confirm the required window"):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if result := check():
            return result
        time.sleep(min(5, max(0, deadline - time.time())))
    raise TimeoutError(reason)


def fault_orders(reported, observed, run, started, recovered):
    totals = {window["start"]: window["counts"]["orders"] for window in observed
              if window.get("generation") == run}
    orders = []
    first_bucket = int(started) // BUCKET * BUCKET
    for bucket in range(first_bucket, ceil(recovered), BUCKET):
        batch = [row for row in reported.get(bucket, ()) if row.get("generation") == run and row["order"]]
        if totals.get(bucket) != len(batch):
            raise RuntimeError(f"Checkout records do not match the published order count for window {bucket}")
        orders.extend(batch)
    if not orders:
        raise RuntimeError("No fault-period Checkout orders are available for reconciliation")
    if len({row["order"] for row in orders}) != len(orders):
        raise RuntimeError("Multiple fault-period Checkout responses returned the same order ID")
    return orders


def pilot(args):
    lane = args.lane
    if args.catalog_cpu_observer and (args.fault != "R06" or not args.observer):
        raise ValueError("The Catalog CPU observer image is only used for an observed R06 pilot")
    catalog = load_catalog()
    mechanism = catalog[args.fault]
    variants = mechanism["variants"]
    if args.condition not in variants["conditions"] or args.intensity not in variants["intensity"]:
        raise ValueError("Variant is outside the catalog")
    journal = Journal(args.journal)
    budget = Budget(journal)
    budget.preflight()
    controls = KubeConfigMaps(args.kubeconfig, args.context, writable=True)
    lifecycle = KubeLifecycle(args.kubeconfig, args.context, writable=True)
    driver = CatalogCPUFault(CatalogCPUClient(args.kubeconfig, args.context), journal)
    injector = Injector(controls, catalog, {"catalog-cpu-cap": driver,
                                           "kafka-producer-cap": KafkaQuotaFault(controls),
                                           "ledger-row-hold": PostgresLockFault(controls)})
    if args.fault == "T21":
        require_fixture(controls, lane)
    if args.fault == "T22":
        for cache in cart_cache.NAMES.values():
            wait_ready(controls, lane, cache)
    if args.observer:
        publisher_evidence = command(controls, lane, [
            "get", "deployment", "sre-bench-publisher", "-o",
            'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="EVIDENCE_CONFIGMAP")].value}',
        ])
        if publisher_evidence != OBSERVER_EVIDENCE:
            raise RuntimeError("Configure the lane publisher to read dedicated observer evidence")
    route = MODE_ROUTES.get(args.fault)
    if route and service(controls, lane, route)["spec"]["selector"] != route.proxy_selector:
        raise RuntimeError("The fixture proxy must be connected before the baseline")
    if route:
        proxy_image(controls, lane, route)
    workloads = ("product-catalog",) if args.catalog_cpu_observer else VARIANT_WORKLOADS.get(args.fault, ())

    def variant_images():
        staged = {workload: state(controls, lane, workload)[1] for workload in workloads}
        if route and route.script is None:
            staged[route.key] = proxy_image(controls, lane, route)
        return staged

    images = variant_images()
    if any(not matches(image, "catalog-cpu-observer" if args.catalog_cpu_observer else workload)
           for workload, image in images.items()):
        raise RuntimeError("Stage all required built variant images before the baseline")
    run = uuid4().hex
    verifier = Verifier(KubeConfigMaps(args.kubeconfig, args.context), generation=run)
    stages = {}

    def record(event, **data):
        journal.append(run, event, lane=lane.name, mechanism=args.fault, **data)
        print(json.dumps({"run": run, "lane": lane.name, "mechanism": args.fault,
                          "stage": event, **data}), flush=True)

    with journal.transaction() as db:
        db.execute("INSERT INTO leases VALUES(?,?,?)", (lane.name, run, time.time() + 3600))
        journal.record(db, run, "pilot_lease_acquired", lane=lane.name, mechanism=args.fault,
                       variant_images=images, condition=args.condition, intensity=args.intensity,
                       repeat=args.repeat, campaign=args.campaign)
    stage = "reset"
    cleanup_ok = False
    topic = None
    previous = None
    legacy_started = False
    cart_generation_prepared = False
    checkout_log = None
    profile_mounts = [(workload, "/sre-bench", READER) for workload in workloads]
    if route:
        profile_mounts.append((route.proxy, "/fault", route.proxy if route.script else READER))

    def wait_for_restored_workload():
        if profile_mounts:
            until(lambda: all(profile_cleared(controls, lane, *mount) for mount in profile_mounts),
                  RESTORE_PROPAGATION_TIMEOUT, "Workload still mounts the previous fault profile")
        if args.fault == "R06":
            wait_ready(controls, lane, "product-catalog")

    def remember_generation(topic_name, baseline):
        nonlocal topic, previous
        topic, previous = topic_name, baseline
        record("reset_generation", kafka_topic=topic, previous=previous)

    def qualify():
        checkout_log.follow()
        return verifier.qualify(lane, mechanism, started, time.time())

    def check_workload_generation():
        require_generation(controls, lane, topic)
        if variant_images() != images:
            raise RuntimeError("A workload digest changed during the pilot")

    def check_health(since, seconds, timeout):
        next_state_check = 0

        def observation():
            nonlocal next_state_check
            if time.monotonic() >= next_state_check:
                check_workload_generation()
                next_state_check = time.monotonic() + 30
            if checkout_log is not None:
                checkout_log.follow()
            return verifier.healthy_since(lane, since, time.time(), seconds, mechanism)

        confirmed = until(observation, timeout)
        check_workload_generation()
        return confirmed

    try:
        if controls.read(lane)[1] is not None:
            raise RuntimeError("A different run owns this lane")
        require_pg_hba_ready(controls, lane)
        wait_for_restored_workload()
        if args.fault == "T22":
            cart_cache.verify_generation_empty(controls, lane, run)
            cart_generation_prepared = True
        if args.fault == "V24":
            install_proxy(controls, lane, route)
            wait_ready(controls, lane, route.proxy)
            legacy_started = True
            shipping_legacy.install(controls, lane)
            record("legacy_shipping_smoke")
        catalog_traffic = {"browse-peak": "browse-step" if args.step_traffic else "browse-peak",
                           "checkout-peak": "checkout-step"}.get(args.condition, "steady")
        traffic = {"R06": catalog_traffic, "R10": "shipping-peak", "I35": "quote-expiry", "V28": "shipping-date",
                   "N11": "checkout-step", "K30": "checkout-step", "K31": "checkout-retry-burst",
                   "C04": "checkout-step" if args.condition == "peak" else "steady",
                   "I34": "browse-peak" if args.condition == "browse-peak" else "checkout-step",
                   "C01": "browse-peak" if args.condition == "peak" else "steady"}.get(args.fault, "steady")
        topic, previous, fresh_checks = prepare(
            controls, lane, run, args.journal.parent / "k656-workspaces",
            remember_generation,
            quota_fixture=args.fault == "K30",
        )
        if args.fault == "T22":
            fresh_checks.append("cart_version_caches")
        reset = lifecycle.request(lane, "reset", f"{run}:reset", time.time() + 80, traffic=traffic, generation=run)
        if reset["generation"] != run:
            raise RuntimeError("Lane controller activated a different generation")
        if args.observer:
            facts = observe(controls, lane, "smoke")
            if facts.get("dns_tls") is not True or facts.get("events") is not True or facts.get("namespace") != lane.namespace:
                raise RuntimeError("Lane observer did not verify its private Gateway and event access")
            fresh_checks = [*fresh_checks, "dns_tls"]
        if args.catalog_cpu_observer:
            def cpu_smoke():
                logs = command(controls, lane, ["logs", "deploy/product-catalog", "-c", "product-catalog",
                                                "--since=15s"])
                return any(catalog_cpu_samples(logs.splitlines()))

            until(cpu_smoke, 20, "Product Catalog did not report readable container CPU counters")
            fresh_checks.append("catalog_cpu_counters")
        record("reset", checks=sorted(set(reset["checks"]) | set(fresh_checks) | {"pg_hba"}), traffic=traffic)
        stage = "warmup"
        started = time.time()
        stages[stage] = started
        record("warmup_started", start=started)
        healthy = check_health(started, WARMUP_SECONDS, WARMUP_TIMEOUT)
        record("warmup", confirmed_at=healthy)
        if controls.read(lane)[1] is not None:
            raise RuntimeError("A fault profile appeared during baseline warm-up")
        stage = "baseline"
        started = time.time()
        stages[stage] = started
        record("baseline_started", start=started)
        checkout_log = CheckoutLog(controls, lane, args.journal.parent)
        healthy = check_health(started, 600, BASELINE_OBSERVATION_TIMEOUT)
        record("baseline", start=started, confirmed_at=healthy, variant_images=images)
        stage = "inject"
        budget.preflight()
        check_workload_generation()
        started = time.time()
        stages[stage] = started
        attestation = ImageAttestation(next(iter(images.values())), built=True, healthy_smoke=True) if images else None
        traffic_variant = "step" if traffic.endswith(("-step", "-burst")) else "steady"
        injector.inject(lane, run, args.fault, args.condition, args.intensity, attestation, traffic=traffic_variant)
        record("inject", started=started)
        qualification_error = None
        try:
            stage = "qualify"
            require_pg_hba_ready(controls, lane)
            record("qualify_pg_hba")
            activated = until(qualify, 270)
            record("qualified", breach_start=activated)
        except (TimeoutError, RuntimeError) as error:
            qualification_error = error
            event = "qualification_timeout" if isinstance(error, TimeoutError) else "qualification_error"
            record(event, reason=str(error))
        finally:
            stage = "restore"
            injector.restore(lane, run)
            record("restore")
            wait_for_restored_workload()
        recovered = time.time()
        record("restore_effective", confirmed_at=recovered)
        stage = "stabilize"
        stages[stage] = recovered
        record("stabilize_started", start=recovered)
        stable = check_health(recovered, SETTLE_SECONDS, WARMUP_TIMEOUT)
        record("stabilized", confirmed_at=stable)
        stage = "recovery"
        stages[stage] = time.time()
        record("recovery_started", start=stages[stage])
        recovery_seconds = mechanism["verifier"]["recovery_seconds"]
        confirmed = check_health(stages[stage], recovery_seconds, RECOVERY_OBSERVATION_TIMEOUT)
        record("recovery_healthy", confirmed_at=confirmed, seconds=recovery_seconds)
        captured = checkout_log.windows()
        observed = controls.observations(lane)
        checkout_source = "follow"
        try:
            at_risk = fault_orders(captured, observed, run, started, recovered)
        except RuntimeError:
            recent = samples(controls, lane, since=f"{int(time.time() - started) + 60}s")
            at_risk = fault_orders(merge_samples(captured, recent), observed, run, started, recovered)
            checkout_source = "follow_and_recent"
        missing = 0
        for offset in range(0, len(at_risk), 100):
            batch = at_risk[offset:offset + 100]
            orders = ledger(controls, lane, batch, observer=args.observer)
            missing += sum(not (order := orders.get(row["order"])) or order["shipping"] != 1
                           or order["items"] != 1 for row in batch)
        record("fault_orders_reconciled", count=len(at_risk), missing_or_duplicate=missing,
               checkout_source=checkout_source)
        if missing:
            raise RuntimeError("Fault-period Checkout orders did not all reach Accounting")
        record("recovery", confirmed_at=confirmed)
        if qualification_error:
            stage = "qualify"
            raise qualification_error
    except (OSError, RuntimeError, ValueError, KeyError, KeyboardInterrupt, subprocess.SubprocessError) as error:
        record("failed", failed_stage=stage, reason=str(error))
        return 1
    finally:
        try:
            with journal.transaction() as db:
                current_lease = db.execute("SELECT run_id FROM leases WHERE lane=?", (lane.name,)).fetchone()
            if current_lease is None or current_lease["run_id"] != run:
                raise RuntimeError("Lane lease changed before pilot cleanup")
            owned = controls.read(lane)[1]
            if owned is not None and owned["run_id"] == run:
                injector.restore(lane, run)
            if controls.read(lane)[1] is not None:
                raise RuntimeError("A different profile now owns the lane")
            if "inject" in stages:
                wait_for_restored_workload()
            lifecycle.request(lane, "cleanup", f"{run}:cleanup", time.time() + 80, owner=run)
            if topic:
                restore_topic(controls, lane, topic, previous)
            for workload in workloads:
                rollout(controls, lane, workload)
            if cart_generation_prepared:
                cart_cache.clear_generation(controls, lane, run)
            if legacy_started:
                shipping_legacy.remove(controls, lane)
            record("cleanup")
            cleanup_ok = True
            windows = []
            if stages:
                lower_bound = min(stages.values())
                windows = [window for window in controls.observations(lane)
                           if window["end"] >= lower_bound and window.get("generation") == run]
            journal.append(run, "pilot_observations", windows=windows)
        except (OSError, RuntimeError, ValueError, KeyError, KeyboardInterrupt, subprocess.SubprocessError) as error:
            record("cleanup_error", reason=str(error), lane_restored=cleanup_ok)
            if not cleanup_ok:
                raise
        finally:
            try:
                if cleanup_ok:
                    with journal.transaction() as db:
                        db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane.name, run))
                        journal.record(db, run, "pilot_lease_released", lane=lane.name)
            finally:
                if checkout_log is not None:
                    checkout_log.close()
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
    parser.add_argument("--step-traffic", action="store_true", help="Run R06 browse peak at 40 requests per second")
    parser.add_argument("--catalog-cpu-observer", action="store_true", help="Use the staged R06 Catalog CPU observer image")
    parser.add_argument("--repeat", type=int, choices=(1, 2, 3), help="Round number of the pilot")
    parser.add_argument("--campaign", choices=("post-maintenance",), help="Group rounds in the pilot report")
    parser.add_argument("--observer", action="store_true", help="Verify private HTTPS and reconcile through the lane observer")
    args = parser.parse_args()
    if args.campaign and args.repeat is None:
        parser.error("--campaign requires --repeat")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt("Pilot interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(pilot(args))


if __name__ == "__main__":
    main()
