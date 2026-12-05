#!/usr/bin/env python3
"""Join the K656 harness coordinator from the same host as its queue and journal."""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


LANES = ("lane-01", "lane-02")
CONTEXT = "gke_corvo-qa_asia-east1-b_sre-bench-k656"
WORKER_IDENTITY = "system:serviceaccount:sre-bench-public:sre-bench-demo-worker"
BRIDGE = "http://127.0.0.1:18091"
HTTP = build_opener(ProxyHandler({}))
CASE = "R06"
WORKLOAD = "product-catalog"
CONDITION = "browse-peak"
LIFECYCLE_TRAFFIC = "browse-step"
FAULT_TRAFFIC = "step"
CPU_INTENSITY = 60
FAULT_PHASE = "early"


def relay(path, body, key):
    request = Request(BRIDGE + path, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}",
    })
    with HTTP.open(request, timeout=3) as response:
        return json.load(response)


class Busy(RuntimeError):
    pass


def require_worker_identity(kubeconfig):
    result = subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), "--context", CONTEXT,
         "--request-timeout=15s", "auth", "whoami", "-o", "json"],
        capture_output=True, check=True, text=True, timeout=20,
    )
    if json.loads(result.stdout)["status"]["userInfo"]["username"] != WORKER_IDENTITY:
        raise PermissionError("Wrong Kubernetes identity for the demo worker")


def catalog_cpu_client(kubeconfig, control):
    from injector.catalog_cpu import CatalogCPUClient
    from injector.control import CARD_LABEL, CONTROL, LANE_LABEL, MANAGED_LABEL, Lane

    class LaneCatalogCPUClient(CatalogCPUClient):
        def _run(self, *args):
            if len(args) == 5 and args[:2] == ("get", "namespace"):
                # The upstream client's ownership check uses a cluster-scoped GET.
                # The provisioned ConfigMap carries the same ownership labels and
                # KubeConfigMaps verifies its name and namespace before returning it.
                for name in LANES:
                    lane = Lane(name)
                    if args[2] == lane.namespace:
                        labels = control._get(lane, CONTROL)["metadata"]["labels"]
                        return "|".join(labels[key] for key in (MANAGED_LABEL, CARD_LABEL, LANE_LABEL))
                raise PermissionError("Unexpected demo lane")
            return super()._run(*args)

    return LaneCatalogCPUClient(kubeconfig, CONTEXT)


class Coordinator:
    def __init__(self, args):
        from catalog.loader import load_catalog
        from harness.gateway import Budget
        from harness.lanes import KubeLifecycle
        from harness.storage import Journal
        from injector.catalog_cpu import CatalogCPUFault
        from injector.control import Injector, KubeConfigMaps
        from harness.live.variant_rollout import matches

        if not matches(args.r06_image, "catalog-cpu-observer"):
            raise ValueError("R06 requires a digest from the K656 catalog-cpu-observer repository")
        self.image = args.r06_image
        self.kubeconfig = args.kubeconfig
        self.journal = Journal(args.journal)
        self.budget = Budget(self.journal)
        self.control = KubeConfigMaps(args.kubeconfig, CONTEXT, writable=True)
        self.lifecycle = KubeLifecycle(args.kubeconfig, CONTEXT, writable=True)
        driver = CatalogCPUFault(catalog_cpu_client(args.kubeconfig, self.control), self.journal)
        self.catalog = load_catalog()
        self.injector = Injector(self.control, self.catalog, {"catalog-cpu-cap": driver})
        self.jobs = {}

    def locks(self, lane):
        stack = ExitStack()
        try:
            for name in (f"k656-queue-{lane}.lock", f"{lane}.lock"):
                lock = stack.enter_context((self.journal.path.parent / name).open("a"))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            stack.close()
            raise Busy from error
        except BaseException:
            stack.close()
            raise
        return stack

    def status(self, lane, actor):
        from injector.control import Lane

        # A polling browser must never acquire the production file locks or a SQLite write lock.
        with closing(sqlite3.connect(self.journal.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            lease = db.execute("SELECT run_id FROM leases WHERE lane=?", (lane,)).fetchone()
            if lease:
                run = lease["run_id"]
                claim = db.execute(
                    "SELECT payload FROM events WHERE run_id=? AND kind='demo_lease_acquired'", (run,)
                ).fetchone()
                if not claim:
                    return {"phase": "busy", "supported": []}
                current = db.execute("SELECT state FROM runs WHERE id=?", (run,)).fetchone()
                return {"phase": current["state"], "run_id": run, "case_id": CASE, "supported": []}
            previous = db.execute(
                """SELECT run_id, payload FROM events WHERE kind='demo_lease_released'
                   AND json_extract(payload,'$.lane')=? AND json_extract(payload,'$.actor')=?
                   ORDER BY seq DESC LIMIT 1""", (lane, actor)
            ).fetchone()
        if self.control.read(Lane(lane))[1] is not None:
            return {"phase": "busy", "supported": []}
        if previous:
            prior = json.loads(previous["payload"])
            return {"phase": prior["state"], "run_id": previous["run_id"], "case_id": CASE, "supported": [CASE]}
        return {"phase": "idle", "supported": [CASE]}

    def slo(self, lane):
        from injector.control import Lane

        windows = self.control.observations(Lane(lane))
        empty = {"success": None, "checkout": None, "ledger": None, "time": None}
        if not windows:
            return empty
        window = windows[-1]
        if not 0 <= time.time() - window["end"] <= 120:
            return empty
        counts = window["counts"]
        measured = set(window["measured"])
        success = 100 * counts["orders"] / counts["checkout"] if "checkout" in measured else None
        ledger = 100 * counts["ledger_on_time"] / counts["orders"] if "ledger" in measured else None
        return {"success": success, "checkout": counts["checkout_p95_ms"] if "checkout" in measured else None,
                "ledger": ledger, "time": datetime.fromtimestamp(window["end"], timezone.utc).isoformat()}

    def phase(self, run, phase):
        with self.journal.transaction() as db:
            db.execute("UPDATE runs SET state=? WHERE id=?", (phase, run))
            self.journal.record(db, run, "demo_phase", phase=phase)

    def release(self, lane, run, actor, state):
        with self.journal.transaction() as db:
            removed = db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane.name, run)).rowcount
            if removed != 1:
                raise RuntimeError("Lane lease changed before release")
            db.execute("UPDATE runs SET state=? WHERE id=?", (state, run))
            self.journal.record(db, run, "demo_lease_released", lane=lane.name, actor=actor, case_id=CASE, state=state)

    def start(self, lane, actor, deadline):
        from injector.control import Lane

        run = uuid4().hex
        lock = self.locks(lane)
        try:
            with self.journal.transaction() as db:
                if db.execute("SELECT 1 FROM leases WHERE lane=?", (lane,)).fetchone():
                    raise Busy
            # Budget refusal blocks new injections. Restoration can always run.
            self.budget.preflight()
            if self.control.read(Lane(lane))[1] is not None:
                raise Busy
            if time.time() >= deadline:
                raise TimeoutError("Injection request expired before acquiring the lane")
            with self.journal.transaction() as db:
                if db.execute("SELECT 1 FROM leases WHERE lane=?", (lane,)).fetchone():
                    raise Busy
                db.execute("INSERT INTO runs VALUES(?,?,?)", (run, "preflight", lane))
                db.execute("INSERT INTO leases VALUES(?,?,?)", (lane, run, time.time() + 3600))
                self.journal.record(db, run, "demo_lease_acquired", lane=lane, actor=actor, case_id=CASE, image=self.image,
                                    condition=CONDITION, intensity=CPU_INTENSITY, traffic=FAULT_TRAFFIC,
                                    lifecycle_traffic=LIFECYCLE_TRAFFIC, phase=FAULT_PHASE)
            self.start_job(lock, lane, run, actor)
        except BaseException:
            lock.close()
            raise
        return {"phase": "preflight", "run_id": run, "case_id": CASE, "supported": []}

    def start_job(self, lock, lane, run, actor, *, recover=False):
        from injector.control import Lane

        restore = Event()
        thread = Thread(target=self.exercise, args=(lock, Lane(lane), run, actor, restore, recover))
        self.jobs[lane] = (run, restore, thread)
        thread.start()

    def restore(self, lane, actor, run):
        status = self.status(lane, actor)
        if status.get("run_id") != run or status["phase"] in {"idle", "busy"}:
            raise Busy
        if status["supported"]:
            return status
        job = self.jobs.get(lane)
        self.journal.append(run, "demo_restore_requested", lane=lane, actor=actor, case_id=CASE)
        if job and job[0] == run and job[2].is_alive():
            job[1].set()
        else:
            self.resume(lane, run)
        return {"phase": "restore_requested", "run_id": run, "case_id": CASE, "supported": []}

    def resume(self, lane, run):
        lock = self.locks(lane)
        try:
            with self.journal.transaction() as db:
                claim = db.execute(
                    """SELECT events.payload FROM leases JOIN events USING (run_id)
                       WHERE leases.lane=? AND run_id=? AND events.kind='demo_lease_acquired'""", (lane, run)
                ).fetchone()
                if not claim:
                    raise Busy
            self.start_job(lock, lane, run, json.loads(claim["payload"])["actor"], recover=True)
        except BaseException:
            lock.close()
            raise

    def recover_after_restart(self):
        with self.journal.transaction() as db:
            jobs = db.execute(
                """SELECT leases.lane, leases.run_id FROM leases JOIN events USING (run_id)
                   WHERE events.kind='demo_lease_acquired'"""
            ).fetchall()
        for job in jobs:
            try:
                self.resume(job["lane"], job["run_id"])
            except Busy:
                continue

    def exercise(self, lock, lane, run, actor, restore, recover):
        from harness.live.evidence import CheckoutLog

        verifier = None
        log = None
        stop_evidence = Event()
        sampler = Thread(target=self.sample_evidence, args=(lane, stop_evidence))
        with lock:
            state = "failed"
            try:
                sampler.start()
                if not recover:
                    verifier = self.verifier(run)
                    log = CheckoutLog(self.control, lane, self.journal.path.parent)
                    if self.inject(lane, run, restore, verifier, log):
                        state = "healthy"
            except Exception as error:
                try:
                    self.journal.append(run, "demo_run_failed", reason=type(error).__name__)
                except Exception as journal_error:
                    print(f"Demo failure journal unavailable: {type(journal_error).__name__}", flush=True)
            finally:
                try:
                    try:
                        self.clean(lane, run, verifier, log)
                    finally:
                        stop_evidence.set()
                        if sampler.ident is not None:
                            sampler.join()
                    self.release(lane, run, actor, state)
                except Exception as error:
                    self.journal.append(run, "demo_cleanup_failed", reason=type(error).__name__)
                    self.phase(run, "recovery_required")
                finally:
                    if log:
                        log.close()

    def sample_evidence(self, lane, stop):
        from harness.live.evidence import Evidence, INTERVAL

        bridge = Evidence(self.control, lane, observer=True)
        while not stop.is_set():
            started = time.monotonic()
            try:
                bridge.publish()
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"Demo observer evidence unavailable for {lane.name}: {type(error).__name__}", flush=True)
            stop.wait(max(0, INTERVAL - (time.monotonic() - started)))

    def verifier(self, run):
        from injector.control import KubeConfigMaps
        from injector.verifier import Verifier

        return Verifier(KubeConfigMaps(self.kubeconfig, CONTEXT), generation=run)

    def wait_healthy(self, lane, topic, verifier, log, since, seconds, timeout, *, image, cancel=None):
        from harness.live import pilot, reset, variant_rollout

        def check_generation():
            reset.require_generation(self.control, lane, topic)
            if variant_rollout.state(self.control, lane, WORKLOAD)[1] != image:
                raise RuntimeError("The product catalog digest changed during observation")

        next_check = 0

        def observe():
            nonlocal next_check
            if cancel is not None and cancel.is_set():
                raise RuntimeError("Restoration requested before injection")
            if time.monotonic() >= next_check:
                check_generation()
                next_check = time.monotonic() + 30
            if log:
                log.follow()
            return verifier.healthy_since(lane, since, time.time(), seconds, self.catalog[CASE])

        confirmed = pilot.until(observe, timeout)
        check_generation()
        return confirmed

    def inject(self, lane, run, restore, verifier, log):
        from harness.live import pilot, reset, variant_rollout
        from harness.live.api import OBSERVER_EVIDENCE
        from harness.live.deploy import command
        from harness.live.evidence import catalog_cpu_samples
        from harness.live.observer import query, require_pg_hba_ready
        from injector.control import ImageAttestation

        if CASE not in pilot.SUPPORTED or self.control.read(lane)[1] is not None:
            raise Busy
        require_pg_hba_ready(self.control, lane)
        evidence = command(self.control, lane, [
            "get", "deployment", "sre-bench-publisher", "-o",
            'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="EVIDENCE_CONFIGMAP")].value}',
        ])
        facts = query(self.control, lane, "smoke")
        if evidence != OBSERVER_EVIDENCE or facts.get("namespace") != lane.namespace or not (
            facts.get("dns_tls") is True and facts.get("events") is True
        ):
            raise RuntimeError("The independent lane observer is unavailable")
        current = variant_rollout.state(self.control, lane, WORKLOAD)[1]
        if current != variant_rollout.BASE_IMAGES[WORKLOAD]:
            raise RuntimeError("The demo requires the baseline product catalog image")
        if restore.is_set():
            raise RuntimeError("Cancelled before preparation")
        self.phase(run, "preparing")
        self.journal.append(run, "demo_variant_intent", image=self.image, previous=current)
        variant_rollout.rollout(self.control, lane, WORKLOAD, self.image)
        self.journal.append(run, "demo_variant_ready")

        def remember(topic, previous):
            self.journal.append(run, "demo_generation", topic=topic, previous=previous)

        topic, _, _ = reset.prepare(self.control, lane, run, self.journal.path.parent / "k656-workspaces", remember)
        self.journal.append(run, "demo_reset_intent")
        generation = self.lifecycle.request(lane, "reset", f"{run}:reset", time.time() + 80,
                                            traffic=LIFECYCLE_TRAFFIC, generation=run)
        if generation["generation"] != run:
            raise RuntimeError("Lifecycle activated a different generation")

        def cpu_smoke():
            logs = command(self.control, lane, ["logs", f"deploy/{WORKLOAD}", "-c", WORKLOAD, "--since=15s"])
            return any(catalog_cpu_samples(logs.splitlines()))

        pilot.until(cpu_smoke, 20, "Product Catalog did not report readable container CPU counters")

        self.phase(run, "warmup")
        self.wait_healthy(lane, topic, verifier, log, time.time(), pilot.WARMUP_SECONDS,
                          pilot.WARMUP_TIMEOUT, image=self.image, cancel=restore)
        self.phase(run, "baseline")
        self.wait_healthy(lane, topic, verifier, log, time.time(), 600,
                          pilot.BASELINE_OBSERVATION_TIMEOUT, image=self.image, cancel=restore)
        self.journal.append(run, "demo_baseline_verified", seconds=600)
        self.budget.preflight()
        reset.require_generation(self.control, lane, topic)
        if (restore.is_set() or self.control.read(lane)[1] is not None
                or variant_rollout.state(self.control, lane, WORKLOAD)[1] != self.image):
            raise RuntimeError("Pre-injection identity changed or cancelled")
        begun = time.time()
        self.journal.append(run, "demo_inject_intent", started=begun)
        self.injector.inject(lane, run, CASE, CONDITION, CPU_INTENSITY, ImageAttestation(self.image, True, True),
                             traffic=FAULT_TRAFFIC, phase=FAULT_PHASE)
        self.phase(run, "qualifying")
        require_pg_hba_ready(self.control, lane)
        deadline = time.monotonic() + 270
        while not restore.is_set() and time.monotonic() < deadline:
            log.follow()
            confirmed = verifier.qualify(lane, self.catalog[CASE], begun, time.time())
            if confirmed is not None:
                self.journal.append(run, "demo_qualified", breach_start=confirmed)
                self.phase(run, "active")
                restore.wait(180)
                return True
            restore.wait(5)
        if not restore.is_set():
            raise TimeoutError("Did not observe the mechanism signal and SLO breach")
        return False

    def clean(self, lane, run, verifier, log):
        from harness.live import pilot, reset, variant_rollout
        from harness.live.deploy import wait_ready
        from harness.live.evidence import ledger, merge_samples, samples

        owned = self.control.read(lane)[1]
        if owned and owned["run_id"] != run:
            raise Busy
        if owned:
            self.injector.restore(lane, run)
        # The journal records intent before every operation with a compensating action.
        events = {row["kind"]: row["payload"] for row in self.journal.events(run)}
        if "demo_variant_intent" not in events:
            return
        self.phase(run, "restoring")
        if "demo_inject_intent" in events and "demo_recovery_verified" not in events:
            if verifier is None:
                verifier = self.verifier(run)
            pilot.until(lambda: variant_rollout.profile_cleared(self.control, lane, WORKLOAD, "/sre-bench", variant_rollout.READER),
                        pilot.RESTORE_PROPAGATION_TIMEOUT)
            wait_ready(self.control, lane, WORKLOAD)
            recovered = events.get("demo_restore_effective", {}).get("stamp", time.time())
            if "demo_restore_effective" not in events:
                self.journal.append(run, "demo_restore_effective", stamp=recovered)
            self.phase(run, "recovering")

            topic = events["demo_generation"]["topic"]
            image = events["demo_variant_intent"]["image"]
            self.wait_healthy(lane, topic, verifier, log, recovered, pilot.SETTLE_SECONDS,
                              pilot.WARMUP_TIMEOUT, image=image)
            seconds = self.catalog[CASE]["verifier"]["recovery_seconds"]
            self.wait_healthy(lane, topic, verifier, log, time.time(), seconds,
                              pilot.RECOVERY_OBSERVATION_TIMEOUT, image=image)
            begun = events["demo_inject_intent"]["started"]
            captured = log.windows() if log else {}
            observed = self.control.observations(lane)
            try:
                orders = pilot.fault_orders(captured, observed, run, begun, recovered)
            except RuntimeError:
                recent = samples(self.control, lane, since=f"{int(time.time() - begun) + 60}s")
                orders = pilot.fault_orders(merge_samples(captured, recent), observed, run, begun, recovered)
            for offset in range(0, len(orders), 100):
                batch = orders[offset:offset + 100]
                received = ledger(self.control, lane, batch, observer=True)
                if any(not (row := received.get(order["order"])) or row["shipping"] != 1 or row["items"] != 1
                       for order in batch):
                    raise RuntimeError("Fault-period Checkout orders did not reconcile")
            self.journal.append(run, "demo_recovery_verified", seconds=seconds, orders=len(orders))
        self.phase(run, "cleaning")
        if "demo_reset_intent" in events:
            self.lifecycle.request(lane, "cleanup", f"{run}:cleanup", time.time() + 80, owner=run)
        if generation := events.get("demo_generation"):
            reset.restore(self.control, lane, generation["topic"], generation["previous"])
        if variant := events.get("demo_variant_intent"):
            current = variant_rollout.state(self.control, lane, WORKLOAD, restoring=True)[1]
            if current not in (variant["image"], variant["previous"]):
                raise RuntimeError("Variant image ownership changed during the run")
            variant_rollout.rollout(self.control, lane, WORKLOAD)
            wait_ready(self.control, lane, WORKLOAD)
            if variant_rollout.state(self.control, lane, WORKLOAD)[1] != variant["previous"]:
                raise RuntimeError("Original workload digest did not return")
        if self.control.read(lane)[1] is not None:
            raise RuntimeError("Fault profile is still active after cleanup")

    def dispatch(self, command):
        actor, lane, action = (command[key] for key in ("actor", "lane", "action"))
        expires = command["expires"]
        if (lane not in LANES or not isinstance(actor, str)
                or not re.fullmatch(r"[^@\s]+@corvoai\.io", actor, re.IGNORECASE)
                or not isinstance(expires, (float, int)) or not time.time() < expires):
            return 422, {"error": "操作範圍或期限無效"}
        actor = actor.lower()
        if action == "state":
            return 200, self.status(lane, actor)
        if action == "slo":
            return 200, self.slo(lane)
        if action == "inject" and command.get("case_id") != CASE:
            return 422, {"error": "此案例沒有已驗證的現場執行組合"}
        try:
            if action == "inject":
                return 202, self.start(lane, actor, expires)
            run = command.get("run_id")
            if action == "restore" and isinstance(run, str) and re.fullmatch(r"[a-f0-9]{32}", run):
                return 202, self.restore(lane, actor, run)
            return 422, {"error": "操作無效"}
        except Busy:
            return 409, {"error": "benchmark 使用中"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--bridge-key", type=Path, required=True)
    parser.add_argument("--r06-image", required=True)
    args = parser.parse_args()
    if (not args.journal.is_absolute() or args.journal.name != "k656-pilot-budget.sqlite"
            or not args.journal.is_file() or not args.kubeconfig.is_absolute()
            or not (args.harness / "harness/live/pilot.py").is_file()):
        parser.error("Use the existing K656 journal, an absolute kubeconfig and the approved harness checkout")
    args.journal = args.journal.resolve()
    with (args.journal.parent / "k656-demo-worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("A demo worker already owns the K656 journal on this host")
        try:
            require_worker_identity(args.kubeconfig)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            parser.error("Authenticate with the dedicated sre-bench-demo-worker kubeconfig")
        key = args.bridge_key.read_text().strip()
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            parser.error("The bridge key must come from the demo-bridge Secret")
        run_worker(args, key)


def run_worker(args, key):
    sys.path.insert(0, str(args.harness.resolve()))
    coordinator = Coordinator(args)
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        coordinator.recover_after_restart()
        while not stop.is_set():
            try:
                command = relay("/poll", {}, key)
                if command:
                    try:
                        status, body = coordinator.dispatch(command)
                    except Exception as error:
                        print(f"Demo worker request failed: {type(error).__name__}", flush=True)
                        status, body = 503, {"error": "harness 拒絕操作，請查詢 lane 狀態"}
                    relay("/result", {"id": command["id"], "status": status, "body": body}, key)
            except OSError:
                pass  # No new lane work while the private port-forward is down.
            stop.wait(0.75)
    finally:
        for _, restore, _ in coordinator.jobs.values():
            restore.set()
        for _, _, thread in coordinator.jobs.values():
            thread.join()


if __name__ == "__main__":
    main()
