#!/usr/bin/env python3
"""Run the K656 demo in a Pod using the formal scheduler's lane Lease protocol."""
import argparse
from contextlib import closing
import ctypes
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread, local
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


LANES = ("lane-01", "lane-02")
CONTEXT = "gke_corvo-qa_asia-east1-b_sre-bench-k656"
WORKER_IDENTITY = "system:serviceaccount:sre-bench-public:sre-bench-demo-worker"
WORKER_AUTH = Path("/worker-auth")
BUDGET_NAME = "sre-bench-demo-budget"
HTTP = build_opener(ProxyHandler({}))
CASE = "R06"
WORKLOAD = "product-catalog"
CONDITION = "browse-peak"
LIFECYCLE_TRAFFIC = "browse-step"
FAULT_TRAFFIC = "step"
CPU_INTENSITY = 60
FAULT_PHASE = "early"
RENEW_RETRY_INTERVAL = 2


def relay(port, path, body, key):
    request = Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}",
    })
    with HTTP.open(request, timeout=3) as response:
        return json.load(response)


class Busy(RuntimeError):
    pass


class BudgetUnavailable(RuntimeError):
    pass


def check_budget(data, now):
    try:
        if data["schema"] != "k656-demo-budget-v1" or data["allowed"] != "true":
            raise ValueError
        for field, max_age in (("evaluated_at_utc", 90), ("cloud_sampled_at_utc", 900)):
            stamp = data[field]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", stamp):
                raise ValueError
            age = now - datetime.fromisoformat(stamp).timestamp()
            if not -5 <= age < max_age:
                raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise BudgetUnavailable("預算判定缺失、逾期或停止新操作") from error


class RunFence:
    """Keep the active handle renewed and cancel local kubectl children on loss."""

    def __init__(self, handle, restore, path, interval, duration):
        self.handle = handle
        self.restore = restore
        self.path = path
        self.interval = interval
        self.duration = duration
        self.lost = Event()
        self.stop = Event()
        self.confirmed = Event()
        self.permit_until = 0
        self.restoring = handle.recovery
        self.monitor = Thread(target=self.maintain)

    def refresh(self):
        started = time.monotonic()
        self.handle.renew()
        # Shorten the handle's window to account for its initial GET and process startup.
        deadline = started + self.duration - 1
        pending = self.path.with_suffix(".next")
        pending.write_text(str(deadline))
        pending.replace(self.path)
        self.permit_until = deadline
        self.confirmed.set()

    def lose(self):
        self.lost.set()
        self.restore.set()
        self.path.unlink(missing_ok=True)

    def stop_if_unowned(self):
        # The pinned helper latches _stopped on a changed identity or renewal deadline.
        # Ordinary API failures leave that latch clear and may be retried.
        if getattr(self.handle, "_stopped", True):
            self.lose()
            return True
        return False

    def maintain(self):
        from harness.live.lane_lease import LeaseUnavailable

        delay = 0
        while not self.stop.wait(delay):
            try:
                self.refresh()
            except LeaseUnavailable:
                self.confirmed.clear()
                self.restore.set()
                if self.stop_if_unowned():
                    return
                delay = RENEW_RETRY_INTERVAL
            except Exception:
                self.lose()
                return
            else:
                delay = self.interval

    def permitted(self):
        return (not self.lost.is_set() and not self.stop.is_set()
                and self.confirmed.is_set() and time.monotonic() < self.permit_until
                and (self.restoring or not self.restore.is_set()))

    def verify_write(self):
        from harness.live.lane_lease import LeaseUnavailable

        while not self.lost.is_set() and not self.stop.is_set():
            if not self.restoring and self.restore.is_set():
                break
            if self.permitted():
                try:
                    self.handle.assert_owned(restoring=self.restoring)
                except LeaseUnavailable:
                    self.restore.set()
                    if self.stop_if_unowned() or not self.restoring:
                        raise
                else:
                    if self.permitted():
                        return
            self.lost.wait(RENEW_RETRY_INTERVAL)
        raise LeaseUnavailable("Demo writes stopped")

    def command(self, argv):
        self.verify_write()
        return [sys.executable, "-B", str(Path(__file__).resolve()), "--fenced-kubectl", str(self.path), *argv]

    def check(self, lane):
        if lane.namespace != self.handle.namespace:
            raise PermissionError("Demo Lease belongs to a different lane")
        self.verify_write()

    def close(self):
        self.stop.set()
        if self.monitor.ident is not None:
            self.monitor.join()
        self.path.unlink(missing_ok=True)


def fenced_kubectl(deadline, argv):
    # This invocation is internal. Its inherited stdio carries the upstream client's
    # input/output. The monitor removes the permit on loss, even for a running child.
    def allowed():
        try:
            return time.monotonic() < float(deadline.read_text())
        except (OSError, ValueError):
            return False

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if not allowed():
        return 1
    parent = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)

    def end_with_parent():
        # Linux PR_SET_PDEATHSIG keeps kubectl from outliving an upstream timeout.
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
            os._exit(1)

    with subprocess.Popen(argv, preexec_fn=end_with_parent) as child:
        try:
            while child.poll() is None:
                if stop.wait(0.2) or not allowed():
                    return 1
            return child.returncode
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


class FencedCommand:
    @property
    def command(self):
        return self.fence_command(self._command)

    @command.setter
    def command(self, argv):
        self._command = argv


def require_worker_identity(kubeconfig):
    result = subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), "--context", CONTEXT,
         "--request-timeout=15s", "auth", "whoami", "-o", "json"],
        capture_output=True, check=True, text=True, timeout=20,
    )
    if json.loads(result.stdout)["status"]["userInfo"]["username"] != WORKER_IDENTITY:
        raise PermissionError("Wrong Kubernetes identity for the demo worker")


def catalog_cpu_client(kubeconfig, control, fence_command):
    from injector.catalog_cpu import CatalogCPUClient
    from injector.control import CARD_LABEL, CONTROL, LANE_LABEL, MANAGED_LABEL, Lane

    class LaneCatalogCPUClient(FencedCommand, CatalogCPUClient):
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

    client = LaneCatalogCPUClient(kubeconfig, CONTEXT)
    client.fence_command = fence_command
    return client


class Coordinator:
    def __init__(self, args):
        from catalog.loader import load_catalog
        from harness.lanes import KubeLifecycle
        from harness.live.lane_lease import PROTOCOL, LaneLease
        from harness.live.variant_rollout import matches
        from harness.storage import Journal
        from injector.catalog_cpu import CatalogCPUFault
        from injector.control import Injector, KubeConfigMaps, Lane

        if PROTOCOL != "lease-v1" or not matches(args.r06_image, "catalog-cpu-observer"):
            raise ValueError("Use lease-v1 and a qualified K656 Catalog image digest")

        class GuardedControl(FencedCommand, KubeConfigMaps):
            fence_command = self.fence_command

        class GuardedLifecycle(FencedCommand, KubeLifecycle):
            fence_command = self.fence_command

        self.image = args.r06_image
        self.kubeconfig = args.kubeconfig
        self.journal = Journal(args.journal)
        self.execution = local()
        self.reader = KubeConfigMaps(args.kubeconfig, CONTEXT)
        self.control = GuardedControl(args.kubeconfig, CONTEXT, writable=True)
        self.lifecycle = GuardedLifecycle(args.kubeconfig, CONTEXT, writable=True)
        driver = CatalogCPUFault(catalog_cpu_client(args.kubeconfig, self.control, self.fence_command), self.journal)
        self.catalog = load_catalog()
        self.injector = Injector(self.control, self.catalog, {"catalog-cpu-cap": driver})
        self.leases = {lane: LaneLease.in_cluster(Lane(lane), args.lane_lease_uids[lane], WORKER_AUTH) for lane in LANES}
        self.jobs = {}

    def fence_command(self, argv):
        return self.execution.fence.command(argv)

    def budget_preflight(self):
        try:
            result = subprocess.run(
                [*self.reader.command[:-1], "--request-timeout=5s", "-n", "sre-bench-public",
                 "get", "configmap", BUDGET_NAME, "-o", "json"],
                capture_output=True, check=True, text=True, timeout=6,
            )
            obj = json.loads(result.stdout)
            labels = obj["metadata"]["labels"]
            if (obj["metadata"]["name"], obj["metadata"]["namespace"], labels["sre-bench"],
                    labels["sre-bench-card"]) != (BUDGET_NAME, "sre-bench-public", "true", "k656"):
                raise ValueError
            check_budget(obj["data"], time.time())
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
            raise BudgetUnavailable("無法讀取正式排程的預算判定") from error

    def active(self, lane):
        with closing(sqlite3.connect(self.journal.path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT runs.id, runs.state FROM leases JOIN runs ON leases.run_id=runs.id WHERE leases.lane=?",
                (lane,),
            ).fetchone()
        return row

    def status(self, lane, actor):
        from harness.live.lane_lease import IDENTITY

        lease = self.leases[lane].get_status()
        if lease.state == "unavailable":
            return {"phase": "unavailable", "supported": [], "error": "無法確認 lane 租約"}
        claim = self.active(lane)
        if claim:
            run, state = claim
            job = self.jobs.get(lane)
            holder = IDENTITY.fullmatch(lease.holder_identity or "")
            if (job and job[0] == run and job[2].is_alive() and lease.state == "busy" and holder
                    and holder[1] in {"demo", "recovery"} and holder[2] == run):
                return {"phase": state, "run_id": run, "case_id": CASE, "supported": []}
            return {"phase": "recovery_required", "supported": [], "error": "待維護人員確認還原"}
        if lease.state != "idle":
            return {"phase": lease.state, "supported": [], "error": "benchmark 使用中"}
        with closing(sqlite3.connect(self.journal.path.as_uri() + "?mode=ro", uri=True)) as db:
            previous = db.execute(
                """SELECT run_id, payload FROM events WHERE kind='demo_lease_released'
                   AND json_extract(payload,'$.lane')=? AND json_extract(payload,'$.actor')=?
                   ORDER BY seq DESC LIMIT 1""", (lane, actor),
            ).fetchone()
        if previous:
            return {"phase": json.loads(previous[1])["state"], "run_id": previous[0],
                    "case_id": CASE, "supported": [CASE]}
        return {"phase": "idle", "supported": [CASE]}

    def slo(self, lane):
        from injector.control import Lane

        windows = self.reader.observations(Lane(lane))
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

    def finish(self, lane, run, actor, state, *, released):
        with self.journal.transaction() as db:
            removed = db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (lane, run)).rowcount
            if removed != 1:
                raise RuntimeError("Local demo journal changed before release")
            db.execute("UPDATE runs SET state=? WHERE id=?", (state, run))
            self.journal.record(db, run, "demo_lease_released" if released else "demo_claim_abandoned",
                                lane=lane, actor=actor, case_id=CASE, state=state)

    def remember_handle(self, run, handle):
        self.journal.append(run, "demo_lease_acquired", uid=handle.uid, holder=handle.holder_identity,
                            transition=handle.transition)

    def start(self, lane, actor, deadline):
        from harness.live.lane_lease import LeaseBusy

        if self.active(lane):
            raise Busy
        self.budget_preflight()
        if time.time() >= deadline:
            raise TimeoutError("Injection request expired before acquiring the lane")
        run, owner = uuid4().hex, uuid4().hex
        lease = self.leases[lane]
        with self.journal.transaction() as db:
            db.execute("INSERT INTO runs VALUES(?,?,?)", (run, "preflight", lane))
            # A durable reference, independent of the Lease TTL. Preserve it on unknown outcomes.
            db.execute("INSERT INTO leases VALUES(?,?,?)", (lane, run, 0))
            self.journal.record(db, run, "demo_claim_intent", actor=actor, uid=lease.uid, owner=owner,
                                image=self.image, case_id=CASE, condition=CONDITION,
                                intensity=CPU_INTENSITY, traffic=FAULT_TRAFFIC,
                                lifecycle_traffic=LIFECYCLE_TRAFFIC, phase=FAULT_PHASE)
        try:
            handle = lease.acquire("demo", run, owner)
        except LeaseBusy as error:
            self.finish(lane, run, actor, "failed", released=False)
            raise Busy from error
        self.remember_handle(run, handle)
        self.start_job(lane, run, actor, handle, cancelled=time.time() >= deadline)
        return {"phase": "preflight", "run_id": run, "case_id": CASE, "supported": []}

    def start_job(self, lane, run, actor, handle, *, cancelled=False):
        from injector.control import Lane

        restore = Event()
        if cancelled:
            restore.set()
        thread = Thread(target=self.exercise, args=(Lane(lane), run, actor, handle, restore))
        self.jobs[lane] = (run, restore, thread)
        thread.start()

    def restore(self, lane, actor, run):
        job = self.jobs.get(lane)
        state = self.status(lane, actor)
        if state.get("run_id") != run or state["supported"] or not job or not job[2].is_alive():
            raise Busy
        self.journal.append(run, "demo_restore_requested", lane=lane, actor=actor, case_id=CASE)
        job[1].set()
        return {"phase": "restore_requested", "run_id": run, "case_id": CASE, "supported": []}

    def require_idle(self, lane):
        from harness.lanes import LIFECYCLE_REQUEST, LIFECYCLE_STATUS
        from harness.live import reset, variant_rollout

        request = json.loads(self.control._get(lane, LIFECYCLE_REQUEST).get("data", {}).get("request.json", "null"))
        status = json.loads(self.control._get(lane, LIFECYCLE_STATUS).get("data", {}).get("status.json", "null"))
        if ((status and status.get("generation")) or
                (request and (not status or status["key"] != request["key"] or status["state"] != "complete"
                              or status["op"] != "cleanup")) or self.control.read(lane)[1] is not None):
            raise Busy("The lane has a previous profile or lifecycle operation")
        topics = {reset.topic_env(self.control, lane, workload)[2] for workload in reset.WORKLOADS}
        if len(topics) != 1 or topics.pop() not in (None, "orders"):
            raise Busy("The lane has a previous Kafka generation")
        if variant_rollout.state(self.control, lane, WORKLOAD)[1] != variant_rollout.BASE_IMAGES[WORKLOAD]:
            raise Busy("The lane has a previous workload image")

    def recover(self, lane, approval):
        claim = self.active(lane)
        job = self.jobs.get(lane)
        if not claim or job and job[2].is_alive():
            return
        run, _ = claim
        events = {event["kind"]: event["payload"] for event in self.journal.events(run)}
        intent = events["demo_claim_intent"]
        previous = events.get("demo_lease_acquired")
        lease = self.leases[lane]
        actual = lease.get_status()
        actor = intent["actor"]
        if actual.state == "unavailable" or intent["uid"] != lease.uid:
            return

        release = events.get("demo_release_intent")
        if release and previous and actual.transition >= previous["transition"] and (
                actual.transition > previous["transition"] or actual.state == "idle"):
            # The original cleanup was durable before the CAS. The API can move to a later run.
            self.finish(lane, run, actor, release["state"], released=True)
            return
        if not approval or approval.get("run_id") != run or approval.get("lease_uid") != lease.uid:
            return
        old_holder = approval.get("holder")
        old_transition = approval.get("transition")
        if (type(old_transition) is not int or "holder" not in approval
                or (old_holder, old_transition) != (actual.holder_identity, actual.transition)):
            return

        if not old_holder:
            # Acquisition may have failed before the PUT. Nothing can write without a stored handle.
            if not previous and not events.get("demo_recovery_intent"):
                self.finish(lane, run, actor, "failed", released=False)
            return

        # The only other possible holder is the previously journaled recovery claim whose response was lost.
        pending = events.get("demo_recovery_intent")
        expected = (previous["holder"], previous["transition"]) if previous else (
            f"demo.{run}.{intent['owner']}", old_transition
        )
        if (old_holder, old_transition) != expected and not (
            pending and old_holder == f"recovery.{run}.{pending['owner']}"
            and old_transition == pending["transition"] + 1
        ):
            return

        new_owner = uuid4().hex
        self.journal.append(run, "demo_recovery_intent", owner=new_owner, transition=old_transition)
        handle = lease.resume(run, new_owner, previous_holder=old_holder, previous_transition=old_transition,
                              previous_writer_stopped=True)
        self.remember_handle(run, handle)
        self.start_job(lane, run, actor, handle)

    def reconcile(self):
        for lane in LANES:
            try:
                approval = Path("/recovery", lane + ".json")
                self.recover(lane, json.loads(approval.read_text()) if approval.is_file() else None)
            except Exception as error:
                print(f"Demo recovery remains blocked for {lane}: {type(error).__name__}", flush=True)

    def exercise(self, lane, run, actor, handle, restore):
        from harness.live.evidence import CheckoutLog
        from harness.live.lane_lease import RENEW_DEADLINE, RENEW_INTERVAL

        self.phase(run, "recovering" if handle.recovery else "preflight")
        with TemporaryDirectory(prefix="demo-fence-") as directory:
            fence = RunFence(handle, restore, Path(directory, "permit"), RENEW_INTERVAL, RENEW_DEADLINE)
            self.execution.fence = fence
            verifier, log = None, None
            archive = self.journal.path.parent / f"{run}.checkout.jsonl"
            state = "failed"
            clean_allowed = handle.recovery
            try:
                fence.monitor.start()
                if handle.recovery and archive.is_file():
                    log = CheckoutLog(self.reader, lane, self.journal.path.parent)
                if not handle.recovery:
                    # Check for orphaned work before any workload mutation. If found, keep the Lease.
                    fence.restoring = True
                    self.require_idle(lane)
                    clean_allowed = True
                    fence.restoring = False
                    if not restore.is_set():
                        verifier = self.verifier(run)
                        log = CheckoutLog(self.reader, lane, self.journal.path.parent)
                if log:
                    log.output.close()
                    log.output = archive.open("a+", encoding="utf-8")
                if not handle.recovery and log:
                    log.follow()
                    if self.inject(lane, run, restore, verifier, log):
                        state = "healthy"
            except Exception as error:
                self.journal.append(run, "demo_run_failed", reason=type(error).__name__)
            finally:
                try:
                    if not clean_allowed:
                        raise Busy("Preflight could not prove the lane was clean")
                    fence.restoring = True
                    self.clean(lane, run, verifier, log)
                    self.require_idle(lane)
                    if log:
                        log.stop()
                        os.fsync(log.output.fileno())
                        log.close()
                        log = None
                    fence.verify_write()
                    self.journal.append(run, "demo_release_intent", state=state)
                    fence.close()
                    handle.release()
                    self.finish(lane.name, run, actor, state, released=True)
                except Exception as error:
                    self.journal.append(run, "demo_cleanup_failed", reason=type(error).__name__)
                    self.phase(run, "recovery_required")
                finally:
                    fence.close()
                    if log:
                        log.close()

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
        from injector.control import attest_baseline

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

        # Save the compensation before reset.prepare starts its Kafka administration.
        topic = f"k656-pilot-{run}"
        previous = {name: reset.topic_env(self.control, lane, name)[2] for name in reset.WORKLOADS}
        self.journal.append(run, "demo_generation", topic=topic, previous=previous)

        def verify_plan(actual, before):
            if (actual, before) != (topic, previous):
                raise RuntimeError("Kafka generation changed after the recovery plan was recorded")

        reset.prepare(self.control, lane, run, self.journal.path.parent / "k656-workspaces", verify_plan)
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
        baseline_start = time.time()
        confirmed_at = self.wait_healthy(lane, topic, verifier, log, baseline_start, 600,
                                         pilot.BASELINE_OBSERVATION_TIMEOUT, image=self.image, cancel=restore)
        images = {WORKLOAD: self.image}
        self.journal.append(run, "demo_baseline_verified", start=baseline_start, confirmed_at=confirmed_at,
                            variant_images=images)
        reset.require_generation(self.control, lane, topic)
        if (restore.is_set() or self.control.read(lane)[1] is not None
                or variant_rollout.state(self.control, lane, WORKLOAD)[1] != self.image):
            raise RuntimeError("Pre-injection identity changed or cancelled")
        self.budget_preflight()
        begun = time.time()
        self.journal.append(run, "demo_inject_intent", started=begun)
        baseline = next(event["payload"] for event in self.journal.events(run)
                        if event["kind"] == "demo_baseline_verified")
        self.injector.inject(lane, run, CASE, CONDITION, CPU_INTENSITY, attest_baseline(images, baseline),
                             traffic=FAULT_TRAFFIC, phase=FAULT_PHASE)
        self.phase(run, "qualifying")
        require_pg_hba_ready(self.control, lane)
        deadline = time.monotonic() + 270
        while not restore.is_set() and time.monotonic() < deadline:
            log.follow()
            confirmed = verifier.qualify(lane, self.catalog[CASE], begun, time.time(), consecutive=2)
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
        if self.lifecycle.active_generation(lane) not in (None, run):
            raise Busy("A different generation owns the lane")
        self.phase(run, "restoring")
        fault_may_have_run = owned or "catalog_cpu_saved" in events or "demo_restore_effective" in events
        if fault_may_have_run and "demo_inject_intent" in events and "demo_recovery_verified" not in events:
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
        if generation := events.get("demo_generation"):
            reset.restore(self.control, lane, generation["topic"], generation["previous"])
            reset.retire_topic(self.control, lane, generation["topic"])
            if any(reset.topic_env(self.control, lane, workload)[2] != topic
                   for workload, topic in generation["previous"].items()):
                raise RuntimeError("Original Kafka topic environment did not return")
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
        if "demo_post_cleanup_health" not in events:
            confirmed = pilot.cleanup_health(self.control, self.lifecycle, self.execution.fence,
                                            lane, run, self.catalog[CASE])
            self.journal.append(run, "demo_post_cleanup_health", seconds=300, confirmed_at=confirmed)
        self.lifecycle.request(lane, "cleanup", f"{run}:cleanup", time.time() + 80, owner=run)

    def dispatch(self, command):
        actor, lane, action = (command[key] for key in ("actor", "lane", "action"))
        expires = command["expires"]
        if (lane not in LANES or not isinstance(actor, str)
                or not re.fullmatch(r"[^@\s]+@corvoai\.io", actor, re.IGNORECASE)
                or not isinstance(expires, (float, int)) or not time.time() < expires):
            return 422, {"error": "操作範圍或期限無效"}
        actor = actor.lower()
        if action == "state":
            state = self.status(lane, actor)
            return {"busy": 409, "recovery_required": 409, "unavailable": 503}.get(state["phase"], 200), state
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
        except BudgetUnavailable as error:
            return 503, {"error": str(error)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--bridge-key", type=Path, required=True)
    parser.add_argument("--expect-harness-commit", required=True)
    parser.add_argument("--lane-lease-uids", type=json.loads, required=True)
    parser.add_argument("--r06-image", required=True)
    args = parser.parse_args()
    if (args.journal != Path("/journal/demo-recovery.sqlite") or not args.kubeconfig.is_absolute()
            or not re.fullmatch(r"[0-9a-f]{40}", args.expect_harness_commit)
            or Path("/app/harness-commit").read_text().strip() != args.expect_harness_commit):
        parser.error("Use the demo recovery volume and the exact harness commit built into the image")
    if (not isinstance(args.lane_lease_uids, dict) or set(args.lane_lease_uids) != set(LANES)
            or not all(isinstance(uid, str) and re.fullmatch(r"[0-9a-f-]{36}", uid)
                       for uid in args.lane_lease_uids.values())
            or len(set(args.lane_lease_uids.values())) != len(LANES)):
        parser.error("Pin the two provisioned lane Lease UIDs")
    args.journal = args.journal.resolve()
    with (args.journal.parent / "k656-demo-worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("A demo worker already owns the recovery journal")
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
        next_reconcile = 0
        while not stop.is_set():
            if time.monotonic() >= next_reconcile:
                coordinator.reconcile()
                next_reconcile = time.monotonic() + 15
            try:
                command = relay(8091, "/poll", {}, key)
                if command and not stop.is_set():
                    try:
                        status, body = coordinator.dispatch(command)
                    except Exception as error:
                        print(f"Demo worker request failed: {type(error).__name__}", flush=True)
                        status, body = 503, {"error": "harness 拒絕操作，請查詢 lane 狀態"}
                    relay(8091, "/result", {"id": command["id"], "status": status, "body": body}, key)
            except OSError:
                pass  # No new lane work while the private bridge is down.
            stop.wait(0.75)
    finally:
        for _, restore, _ in coordinator.jobs.values():
            restore.set()
        for _, _, thread in coordinator.jobs.values():
            thread.join()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fenced-kubectl"]:
        sys.exit(fenced_kubectl(Path(sys.argv[2]), sys.argv[3:]))
    else:
        main()
