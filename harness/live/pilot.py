"""Run a supported public pilot mechanism with no diagnosis agent."""
import argparse
import json
from math import ceil
from pathlib import Path
import re
import signal
import subprocess
import time
from uuid import uuid4

from catalog.loader import load_catalog
from injector.catalog_cpu import CatalogCPUClient, CatalogCPUFault
from injector.control import Injector, KubeConfigMaps, Lane, attest_baseline
from injector.verifier import Verifier

from harness.gateway import Budget
from harness.lanes import KubeLifecycle
from harness.product_results import budget_cutoff, unresolved_budget_failure
from harness.storage import Journal

from . import cart_cache, shipping_legacy
from .api import OBSERVER_EVIDENCE
from .coordination import lease_for, local_locks, release_after_cleanup, writer
from .lane_lease import LeaseBusy
from .deploy import command, refresh_publisher, wait_ready
from .proxy import ROUTES, image as proxy_image, install as install_proxy, service
from .evidence import (CheckoutLog, catalog_cfs_windows, catalog_cpu_frames, catalog_cpu_samples,
                       ledger, merge_samples, samples)
from .kafka_quota import KafkaQuotaFault
from .observer import query as observe, require_pg_hba_ready
from . import postgres_lock
from .probe import BUCKET, OBSERVATION_PUBLICATION_GRACE
from .product_candidate import candidate_windows
from .reset import prepare, require_generation, restore as restore_topic, retire_topic, topic_env
from .variant_rollout import BASE_IMAGES, READER, matches, profile_cleared, rollout, state

SUPPORTED = {"C01", "C04", "R06", "D16", "R10", "N11", "N12", "D17", "T21", "T22",
             "V24", "V28", "K30", "K31", "I34", "I35"}
MODE_ROUTES = {"D16": ROUTES["payment"], "R10": ROUTES["shipping"], "N12": ROUTES["quote"],
               "D17": ROUTES["quote"], "I35": ROUTES["quote"], "N11": ROUTES["payment-hop"],
               "K31": ROUTES["quote"], "V24": ROUTES["shipping"]}
VARIANT_WORKLOADS = {"C01": ("checkout",), "C04": ("accounting",), "N12": ("shipping",), "T22": ("cart",),
                     "V24": ("shipping",), "V28": ("shipping",), "I34": ("product-catalog",),
                     "K30": ("checkout",), "K31": ("checkout", "shipping")}
BASELINE_OBSERVATION_TIMEOUT = 1200
QUALIFICATION_WINDOW_SECONDS = 270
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


def pilot(args, *, investigation=None, cap_preflight=None, run_id=None):
    mechanism, planned = planned_run(args)
    if cap_preflight is not None and (type(cap_preflight) is not int or investigation is not None or args.fault != "R06"
                                      or not args.catalog_cpu_observer or cap_preflight <= args.intensity):
        raise ValueError("Cap preflight requires observed R06 and a healthy cap above the injected cap")
    if investigation is not None:
        if args.fault != "R06" or not args.catalog_cpu_observer or not args.step_traffic:
            raise ValueError("Formal product investigation requires observed R06 step traffic")
        cap = investigation.healthy_cpu_millicores
        if type(cap) is not int or cap <= args.intensity or not callable(investigation.seal_baseline):
            raise ValueError("Formal R06 requires a fixed healthy cap above the injected cap and a baseline sampler")
    journal = Journal(args.journal.resolve())
    run = run_id if run_id is not None else uuid4().hex
    Budget(journal).preflight()
    role = "pilot" if investigation is None and cap_preflight is None else "formal"
    with writer(lease_for(args), journal, run, role) as fence:
        with local_locks(fence, journal.path.parent / f"k656-queue-{args.lane.name}.lock",
                         journal.path.parent / f"{args.lane.name}.lock"):
            return run_pilot(args, journal, run, fence, mechanism, planned, investigation=investigation,
                             cap_preflight=cap_preflight)


def clients(args, journal):
    controls = KubeConfigMaps(args.kubeconfig, args.context, writable=True)
    lifecycle = KubeLifecycle(args.kubeconfig, args.context, writable=True)
    driver = CatalogCPUFault(CatalogCPUClient(args.kubeconfig, args.context), journal)
    injector = Injector(controls, load_catalog(), {"catalog-cpu-cap": driver,
                                                   "kafka-producer-cap": KafkaQuotaFault(controls),
                                                   "ledger-row-hold": postgres_lock.PostgresLockFault(controls)})
    return controls, lifecycle, injector, driver


def planned_run(args):
    if not args.observer:
        raise ValueError("The live pilot requires the independent observer")
    if args.catalog_cpu_observer and args.fault != "R06":
        raise ValueError("The Catalog CPU observer image is only used for an observed R06 pilot")
    mechanism = load_catalog()[args.fault]
    variants = mechanism["variants"]
    if args.condition not in variants["conditions"] or args.intensity not in variants["intensity"]:
        raise ValueError("Variant is outside the catalog")
    workloads = ("product-catalog",) if args.catalog_cpu_observer else VARIANT_WORKLOADS.get(args.fault, ())
    planned = dict(args.image or ())
    if len(planned) != len(args.image or ()) or set(planned) != set(workloads):
        raise ValueError("Pass exactly one --image WORKLOAD=DIGEST per required workload")
    for role, digest in planned.items():
        if not matches(digest, "catalog-cpu-observer" if args.catalog_cpu_observer else role):
            raise ValueError("Use owned, role-specific immutable image digests")
    return mechanism, planned


def run_pilot(args, journal, run, fence, mechanism, planned, *, investigation=None, cap_preflight=None):
    lane = args.lane
    budget = Budget(journal)
    controls, lifecycle, injector, catalog_cpu = clients(args, journal)
    if controls.read(lane)[1] is not None or lifecycle.active_generation(lane):
        raise RuntimeError("Existing profile or lifecycle generation requires recovery")
    if args.fault == "T22":
        for cache in cart_cache.NAMES.values():
            wait_ready(controls, lane, cache)
    publisher_evidence = command(controls, lane, [
        "get", "deployment", "sre-bench-publisher", "-o",
        'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="EVIDENCE_CONFIGMAP")].value}',
    ])
    if publisher_evidence != OBSERVER_EVIDENCE:
        raise RuntimeError("Configure the lane publisher to read dedicated observer evidence")
    route = MODE_ROUTES.get(args.fault)
    if route and service(controls, lane, route)["spec"]["selector"] != route.proxy_selector:
        raise RuntimeError("The fixture proxy must be connected before the baseline")
    workloads = tuple(planned)

    def variant_images():
        staged = {workload: state(controls, lane, workload)[1] for workload in workloads}
        if route and route.script is None:
            staged[route.key] = proxy_image(controls, lane, route)
        return staged

    images = dict(planned)
    if route:
        proxy_digest = proxy_image(controls, lane, route)
        if route.script is None:
            if not matches(proxy_digest, "payment-hop"):
                raise RuntimeError("The dependency proxy must use the approved registry path")
            images[route.key] = proxy_digest
    for workload, original in BASE_IMAGES.items():
        if state(controls, lane, workload)[1] != original:
            raise RuntimeError("A workload is not on its pinned baseline image")
    verifier = Verifier(KubeConfigMaps(args.kubeconfig, args.context), generation=run)
    stages = {}
    cfs_frames = set()
    healthy_cpu_cap = investigation.healthy_cpu_millicores if investigation is not None else cap_preflight

    def record(event, **data):
        if cap_preflight is not None:
            event = f"product_preflight_{event}"
        journal.append(run, event, lane=lane.name, mechanism=args.fault, **data)
        print(json.dumps({"run": run, "lane": lane.name, "mechanism": args.fault,
                          "stage": event, **data}), flush=True)

    catalog_traffic = {"browse-peak": "browse-step" if args.step_traffic else "browse-peak",
                       "checkout-peak": "checkout-step"}.get(args.condition, "steady")
    traffic = {"R06": catalog_traffic, "R10": "shipping-peak", "I35": "quote-expiry", "V28": "shipping-date",
               "N11": "checkout-step", "K30": "checkout-step", "K31": "checkout-retry-burst",
               "C04": "checkout-step" if args.condition == "peak" else "steady",
               "I34": "browse-peak" if args.condition == "browse-peak" else "checkout-step",
               "C01": "browse-peak" if args.condition == "peak" else "steady"}.get(args.fault, "steady")

    with journal.transaction() as db:
        db.execute("INSERT INTO leases VALUES(?,?,?)", (lane.name, run, time.time() + 3600))
        attempt = "pilot_lease_acquired" if cap_preflight is None else "product_preflight_intent"
        journal.record(db, run, attempt, lane=lane.name, mechanism=args.fault,
                       variant_images=images, condition=args.condition, intensity=args.intensity,
                       repeat=args.repeat, campaign=args.campaign, workflow="observed-v3",
                       traffic=traffic, workloads=list(workloads))
    stage = "product_scope" if investigation is not None else "reset"
    cleanup_ok = False
    topic = None
    previous = None
    legacy_started = False
    postgres_started = False
    cart_generation_prepared = False
    checkout_log = None
    profile_mounts = [(workload, "/sre-bench", READER) for workload in workloads]
    if route:
        profile_mounts.append((route.proxy, "/runtime", route.proxy if route.script else READER))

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

    def qualify(window_end, publication_deadline):
        check_active()
        checkout_log.follow()
        result = verifier.qualify(lane, mechanism, started, min(time.time(), window_end), consecutive=2)
        return result if time.time() <= publication_deadline else None

    def check_active():
        fence.check(lane)
        with journal.transaction() as db:
            lease = db.execute("SELECT run_id,expires FROM leases WHERE lane=?", (lane.name,)).fetchone()
        if lease is None or lease["run_id"] != run or time.time() >= lease["expires"]:
            raise RuntimeError("Pilot journal ownership expired or changed")

    def check_workload_generation():
        require_generation(controls, lane, topic)
        if variant_images() != images:
            raise RuntimeError("A workload digest changed during the pilot")

    def check_health(since, seconds, timeout):
        next_state_check = 0

        def observation():
            nonlocal next_state_check
            check_active()
            if time.monotonic() >= next_state_check:
                check_workload_generation()
                next_state_check = time.monotonic() + 30
                if healthy_cpu_cap is not None and stage == "baseline":
                    logs = command(controls, lane, ["logs", "deploy/product-catalog", "-c", "product-catalog",
                                                    "--since=90s"])
                    cfs_frames.update(catalog_cpu_frames(logs.splitlines()))
            if checkout_log is not None:
                checkout_log.follow()
            return verifier.healthy_since(lane, since, time.time(), seconds, mechanism)

        confirmed = until(observation, timeout,
                          f"Independent verifier did not confirm {seconds} seconds of continuous health during {stage}")
        check_workload_generation()
        return confirmed

    try:
        check_active()
        if investigation is not None:
            investigation.prepare(run, check_active)
            stage = "reset"
        if getattr(args, "refresh_checkout_publisher", False):
            record("publisher_refresh_intent")
            record("publisher_refreshed", runtime_sha256=refresh_publisher(controls, lane))
        if args.fault == "T21":
            postgres_started = True
            record("postgres_fixture_intent")
            postgres_lock.install(controls, lane)
        for workload, digest in planned.items():
            rollout(controls, lane, workload, digest)
        if variant_images() != images:
            raise RuntimeError("Staged image digests do not match the declared images")
        if controls.read(lane)[1] is not None:
            raise RuntimeError("A different run owns this lane")
        require_pg_hba_ready(controls, lane)
        wait_for_restored_workload()
        if args.fault == "T22":
            cart_cache.verify_generation_empty(controls, lane, run)
            cart_generation_prepared = True
            record("cart_fixture_intent")
        if args.fault == "V24":
            install_proxy(controls, lane, route)
            wait_ready(controls, lane, route.proxy)
            legacy_started = True
            record("legacy_fixture_intent")
            shipping_legacy.install(controls, lane)
            record("legacy_shipping_smoke")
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
        if healthy_cpu_cap is not None:
            stage = "product_healthy_cpu"
            check_active()
            catalog_cpu.prepare_healthy(lane, run, healthy_cpu_cap)
            wait_ready(controls, lane, "product-catalog")
            check_active()
            catalog_cpu.confirm_healthy_cap(lane, run)
            stage = "reset"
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
        if healthy_cpu_cap is not None:
            stage = "product_baseline"
            logs = command(controls, lane, ["logs", "deploy/product-catalog", "-c", "product-catalog",
                                            "--since=90s"])
            cfs_frames.update(catalog_cpu_frames(logs.splitlines()))
            baseline_start, baseline_end = int(healthy) - 600, int(healthy)
            paired = catalog_cfs_windows(cfs_frames, baseline_start, baseline_end)
            catalog_cpu.confirm_healthy_cap(lane, run)
            check_active()
            spec = mechanism["verifier"]
            rows = candidate_windows(lane, run, controls.observations(lane), paired,
                                     slo=spec["slo"], fault_signals=spec["signals"])
            if not all(row.healthy for row in rows):
                raise ValueError("The CFS windows do not match the qualified healthy baseline")
            record("cfs_sealed", cap_millicores=healthy_cpu_cap, windows=paired)
            if cap_preflight is not None:
                return 0
            investigation.baseline(run, baseline_start, baseline_end, rows, check_active)
        stage = "inject"
        budget.preflight()
        check_workload_generation()
        started = time.time()
        stages[stage] = started
        check_active()
        baseline = next(event["payload"] for event in journal.events(run) if event["kind"] == "baseline")
        attestation = attest_baseline(images, baseline) if images else None
        traffic_variant = "step" if traffic.endswith(("-step", "-burst")) else "steady"
        if investigation is not None:
            investigation.arm(run, lane, baseline_start, started)
        injector.inject(lane, run, args.fault, args.condition, args.intensity, attestation, traffic=traffic_variant)
        record("inject", started=started)
        qualification_error = None
        activated = None
        try:
            try:
                stage = "qualify"
                require_pg_hba_ready(controls, lane)
                record("qualify_pg_hba")
                window_end = time.time() + QUALIFICATION_WINDOW_SECONDS
                publication_deadline = window_end + OBSERVATION_PUBLICATION_GRACE
                record("qualification_window", start=started, window_end=window_end,
                       publication_deadline=publication_deadline)
                activated = until(lambda: qualify(window_end, publication_deadline), publication_deadline - time.time(),
                                  "Independent verifier did not confirm consecutive breach windows by the publication deadline")
                record("qualified", breach_start=activated)
            except (TimeoutError, RuntimeError) as error:
                qualification_error = error
                event = "qualification_timeout" if isinstance(error, TimeoutError) else "qualification_error"
                record(event, reason=str(error))
            if qualification_error is None and investigation is not None:
                stage = "product_investigation"
                try:
                    investigation.investigate(run, check_active)
                except (OSError, RuntimeError, ValueError) as error:
                    events = journal.events(run)
                    cutoff = budget_cutoff(events)
                    guard_failure = unresolved_budget_failure(events)
                    if cutoff:
                        qualification_error = RuntimeError("Product investigation reached the model budget cutoff")
                        record("product_investigation_budget_exhausted",
                               budget_exhausted_at=cutoff["payload"]["budget_exhausted_at"])
                    elif guard_failure:
                        qualification_error = RuntimeError("Product investigation was interrupted by the budget guard")
                        record("product_investigation_harness_failed", reason=guard_failure)
                    else:
                        qualification_error = RuntimeError("Product investigation did not complete")
                        record("product_investigation_failed", reason=type(error).__name__)
        finally:
            stage = "restore"
            fence.begin_restore()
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
            stage = "product_investigation" if investigation and activated is not None else "qualify"
            raise qualification_error
    except (OSError, RuntimeError, ValueError, KeyError, KeyboardInterrupt, subprocess.SubprocessError) as error:
        record("failed", failed_stage=stage, reason=str(error))
        return 1
    finally:
        try:
            scope_error = None
            fence.begin_restore()
            if investigation is not None:
                try:
                    investigation.close(run)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                    scope_error = error
                    record("product_scope_cleanup_error", reason=str(error))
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
            catalog_cpu.restore_healthy(lane, run)
            archive_observations(journal, controls, lane, run, "pilot-runner")

            def confirm_cleanup():
                confirmed = cleanup_health(controls, lifecycle, fence, lane, run, mechanism)
                archive_observations(journal, controls, lane, run, "pilot-runner")
                record("post_cleanup_health", source="pilot-runner", confirmed_at=confirmed, seconds=300)

            verify_cleanup(controls, lifecycle, lane, run, workloads, topic, previous,
                           cart_generation_prepared, legacy_started, postgres=postgres_started,
                           finish_health=confirm_cleanup)
            record("cleanup", source="pilot-runner")
            if scope_error is not None:
                raise scope_error
            cleanup_ok = True
        except (OSError, RuntimeError, ValueError, KeyError, KeyboardInterrupt, subprocess.SubprocessError) as error:
            record("cleanup_error", reason=str(error), lane_restored=cleanup_ok)
            if not cleanup_ok:
                raise
        finally:
            try:
                if cleanup_ok:
                    with journal.transaction() as db:
                        db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane.name, run))
                    release_after_cleanup(fence, journal, run, lane=lane.name)
                    record("pilot_lease_released", source="pilot-runner")
            finally:
                if checkout_log is not None:
                    checkout_log.close()
    return 0


def archive_observations(journal, controls, lane, run, source):
    windows = {row["start"]: row for event in journal.events(run)
               if event["kind"] == "pilot_observations" for row in event["payload"]["windows"]}
    windows.update({row["start"]: row for row in controls.observations(lane) if row.get("generation") == run})
    journal.append(run, "pilot_observations", windows=[windows[key] for key in sorted(windows)], source=source)


def cleanup_health(controls, lifecycle, fence, lane, run, mechanism):
    generation = lifecycle.active_generation(lane)
    if generation is None:
        lifecycle.request(lane, "reset", f"{run}:recovery", time.time() + 80, traffic="steady", generation=run)
    elif generation != run:
        raise RuntimeError("Another generation owns the lane")
    since = time.time()
    verifier = Verifier(controls, generation=run)

    def healthy():
        fence.check(lane)
        return verifier.healthy_since(lane, since, time.time(), 300, mechanism)

    return until(healthy, RECOVERY_OBSERVATION_TIMEOUT)


def verify_cleanup(controls, lifecycle, lane, run, workloads, topic, previous, cart, legacy, *,
                   postgres=False, finish_health):
    if lifecycle.active_generation(lane) not in (None, run) or controls.read(lane)[1] is not None:
        raise RuntimeError("Cleanup requires the restored profile and the original generation")
    if topic:
        if not topic.endswith("-" + run):
            raise RuntimeError("Kafka rollback topic belongs to a different run")
        restore_topic(controls, lane, topic, previous)
        retire_topic(controls, lane, topic)
    for workload in workloads:
        rollout(controls, lane, workload)
    if cart:
        cart_cache.clear_generation(controls, lane, run)
        cart_cache.verify_generation_empty(controls, lane, run)
    if legacy:
        shipping_legacy.remove(controls, lane)
    if postgres:
        postgres_lock.remove(controls, lane, run)
    for workload, digest in BASE_IMAGES.items():
        wait_ready(controls, lane, workload)
        if state(controls, lane, workload)[1] != digest:
            raise RuntimeError(f"{workload} did not return to the pinned baseline digest")
    if topic and any(topic_env(controls, lane, workload)[2] != value for workload, value in previous.items()):
        raise RuntimeError("Kafka topic environment was not restored")
    finish_health()
    status = lifecycle.request(lane, "cleanup", f"{run}:cleanup", time.time() + 80, owner=run)
    if (status is not None and status.get("generation")) or lifecycle.active_generation(lane):
        raise RuntimeError("Lifecycle did not close the generation")
    if controls.read(lane)[1] is not None:
        raise RuntimeError("The lane profile is still active")


def campaign_arg(text):
    if not isinstance(text, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", text) or len(text) > 48:
        raise argparse.ArgumentTypeError("Use a cohort name of up to 48 lowercase letters, digits and hyphens")
    return text


def image_arg(text):
    workload, sep, digest = text.partition("=")
    if not sep or workload not in BASE_IMAGES or not digest:
        raise argparse.ArgumentTypeError("Use WORKLOAD=IMAGE@sha256:DIGEST")
    return workload, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--lease-uid", required=True)
    parser.add_argument("--image", type=image_arg, action="append")
    parser.add_argument("journal", type=Path)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("fault", choices=sorted(SUPPORTED))
    parser.add_argument("condition")
    parser.add_argument("intensity", type=int)
    parser.add_argument("--step-traffic", action="store_true", help="Run R06 browse peak at 40 requests per second")
    parser.add_argument("--catalog-cpu-observer", action="store_true", help="Use the staged R06 Catalog CPU observer image")
    parser.add_argument("--preflight-cpu-cap", type=int, metavar="MILLICORES",
                        help="Validate the formal healthy cap and release the lane without injecting")
    parser.add_argument("--refresh-checkout-publisher", action="store_true",
                        help="Update the lane-owned checkout publisher as part of cap preflight")
    parser.add_argument("--repeat", type=int, choices=(1, 2, 3), help="Round number of the pilot")
    parser.add_argument("--campaign", type=campaign_arg, help="Predeclared cohort name for the pilot report")
    parser.add_argument("--observer", action="store_true", help="Verify private HTTPS and reconcile through the lane observer")
    args = parser.parse_args()
    if args.campaign and args.repeat is None:
        parser.error("--campaign requires --repeat")
    if args.refresh_checkout_publisher and args.preflight_cpu_cap is None:
        parser.error("--refresh-checkout-publisher requires --preflight-cpu-cap")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt("Pilot interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    try:
        raise SystemExit(pilot(args, cap_preflight=args.preflight_cpu_cap))
    except LeaseBusy:
        parser.exit(75, "Lane is busy or awaiting recovery\n")


if __name__ == "__main__":
    main()
