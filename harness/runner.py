"""Run lifecycle and crash-safe lane ownership."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from typing import Callable, Protocol

from injector.control import ImageAttestation, Injector, Lane, MemoryControl, attest_baseline
from injector.fence import active_fence
from injector.verifier import Verifier

from . import webhook
from .adapters import Adapter, AgentRequest, Answer, Trigger
from .evidence import EvidenceTools, Snapshot, encode
from .storage import Journal
from .lanes import LaneServices
from .live.coordination import local_locks, release_after_cleanup, released_after_cleanup, writer
from .live.probe import OBSERVATION_PUBLICATION_GRACE

RESET_CHECKS = frozenset({"manifest", "database", "pg_hba", "kafka", "valkey", "mocks", "dns_tls", "workspace"})
PHASE_SECONDS = {
    "reset": 600, "baseline": 660, "inject": 60, "qualify": 300, "run": 1200,
    "verify": 360, "cleanup": 660,
}
RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")


class Stopped(RuntimeError):
    pass


@dataclass(frozen=True)
class KillSwitch:
    flag: Path

    def check(self):
        if self.flag.exists():
            raise Stopped("Benchmark kill switch is active")


@dataclass(frozen=True)
class Case:
    id: str
    seed: int
    symptoms: str
    fault_id: str | None = None
    condition: str | None = None
    intensity: int | None = None
    image: ImageAttestation | dict[str, str] | None = None
    traffic: str = "steady"
    phase: str = "early"


@dataclass(frozen=True)
class Run:
    id: str
    lane: Lane
    track: str
    case: Case

    def __post_init__(self):
        if not RUN_ID.fullmatch(self.id) or self.track not in {"common", "native", "oracle"}:
            raise ValueError("Invalid run identity")


class LanePorts(Protocol):
    def reset(self, lane: Lane, seed: int, traffic: str, phase: str, key: str, deadline: float) -> set[str]: ...
    def check_database(self, lane: Lane) -> None: ...
    def cleanup(self, lane: Lane, key: str, deadline: float) -> None: ...
    def capture(self, lane: Lane, start: float, end: float, deadline: float) -> Snapshot: ...
    def persist(self, run_id: str, snapshot: Snapshot, event: Trigger) -> None: ...


class AgentSessions(Protocol):
    def open(self, run: Run, event: Trigger, tools: EvidenceTools | None,
             deadline: float, check: Callable[[], None]) -> AgentRequest: ...
    def close(self, run_id: str) -> None: ...
    def verify_visibility(self, run: Run) -> bool: ...


class Runner:
    def __init__(self, journal: Journal, kill: KillSwitch, injector: Injector,
                 verifier: Verifier, ports: LanePorts, sessions: AgentSessions,
                 clock=time.time, sleep=time.sleep, *, lease_for_lane=None):
        self.journal = journal
        self.kill = kill
        self.injector = injector
        self.verifier = verifier
        self.ports = ports
        self.sessions = sessions
        self.clock = clock
        self.sleep = sleep
        self.lease_for_lane = lease_for_lane

    def _lock(self, lane: Lane, fence):
        return local_locks(fence, self.journal.path.resolve().parent / f"{lane.name}.lock")

    def _cluster_lock(self, run, *, live, recovery=False):
        if not live or (self.lease_for_lane is None and isinstance(self.injector.store, MemoryControl)):
            return nullcontext()
        if self.lease_for_lane is None:
            raise ValueError("Live runner requires a pinned Kubernetes Lease per lane")
        return writer(self.lease_for_lane(run.lane), self.journal, run.id, "formal",
                      recovery=recovery, identity=self._identity(run))

    @staticmethod
    def _identity(run):
        return sha256(encode(asdict(run))).hexdigest()

    @staticmethod
    def _binding(db, run_id):
        row = db.execute("SELECT payload FROM events WHERE run_id=? AND kind='lease_acquired'",
                         (run_id,)).fetchone()
        return json.loads(row["payload"]) if row else {}

    def _acquire(self, run: Run, execution: str, live: bool) -> bool:
        identity = self._identity(run)
        with self.journal.transaction() as db:
            row = db.execute("SELECT state, lane FROM runs WHERE id=?", (run.id,)).fetchone()
            if row:
                binding = self._binding(db, run.id)
                if row["lane"] != run.lane.name or row["state"] != "complete" or (
                    binding.get("identity"), binding.get("execution")
                ) != (identity, execution):
                    raise RuntimeError("Run ID is already bound or requires recovery")
                return False
            if db.execute("SELECT 1 FROM leases WHERE lane=?", (run.lane.name,)).fetchone():
                raise RuntimeError("Lane is quarantined until its owner completes cleanup")
            db.execute("INSERT INTO runs VALUES(?,?,?)", (run.id, "active", run.lane.name))
            db.execute("INSERT INTO leases VALUES(?,?,?)",
                       (run.lane.name, run.id, self.clock() + sum(PHASE_SECONDS.values())
                        + OBSERVATION_PUBLICATION_GRACE + 10))
            self.journal.record(db, run.id, "lease_acquired", lane=run.lane.name, track=run.track,
                                case_id=run.case.id, identity=identity, execution=execution, live=live)
            return True

    def check(self, run: Run, deadline: float):
        self.kill.check()
        if fence := active_fence.get():
            fence.check(run.lane)
        with self.journal.transaction() as db:
            row = db.execute("SELECT run_id,expires FROM leases WHERE lane=?", (run.lane.name,)).fetchone()
        if not row or row["run_id"] != run.id or self.clock() >= min(deadline, row["expires"]):
            raise Stopped("Run deadline or lease expired")

    @contextmanager
    def _phase(self, run: Run, phase: str, seconds: float | None = None):
        deadline = self.clock() + (seconds or PHASE_SECONDS[phase])
        if phase != "cleanup":
            self.check(run, deadline)
        self.journal.append(run.id, "phase_start", phase=phase, deadline=deadline, key=f"{run.id}:{phase}")
        try:
            yield deadline
            if self.clock() > deadline:
                raise TimeoutError(f"{phase} exceeded its deadline")
        except BaseException as error:
            self.journal.append(run.id, "phase_error", phase=phase, error=type(error).__name__)
            raise
        self.journal.append(run.id, "phase_end", phase=phase)

    def _until(self, callback, deadline, check=None):
        while self.clock() < deadline:
            if check is not None:
                check()
            result = callback()
            if result is not None:
                return result
            self.sleep(max(0, min(5, deadline - self.clock())))
        return None

    def _cleanup(self, run: Run, mechanism: dict | None):
        if fence := active_fence.get():
            fence.begin_restore()
        with self._phase(run, "cleanup") as deadline:
            # Revoke access before restoring the fixture. Either operation can be retried.
            try:
                self.sessions.close(run.id)
            finally:
                self.injector.restore(run.lane, run.id)

            def confirm_health():
                if isinstance(self.ports, LaneServices):
                    self.ports.ensure_cleanup_generation(run.lane, run.id, deadline)
                start = self.clock()
                healthy = self._until(
                    lambda: self._verifier(run).healthy_since(run.lane, start, self.clock(), 300, mechanism), deadline,
                    (lambda: fence.check(run.lane)) if fence else None,
                )
                if healthy is None:
                    raise RuntimeError("Could not confirm healthy cleanup; lane remains quarantined")
                self.journal.append(run.id, "cleanup_verified", stamp=healthy)

            if isinstance(self.ports, LaneServices):
                self.ports.cleanup_plan(run.lane, run.id, self.journal.events(run.id), confirm_health)
            else:
                confirm_health()
                self.ports.cleanup(run.lane, f"{run.id}:cleanup", deadline)

    def _verifier(self, run):
        if isinstance(self.ports, LaneServices):
            return Verifier(self.verifier.observer, generation=run.id)
        return self.verifier

    def _release(self, run: Run, state: str):
        with self.journal.transaction() as db:
            db.execute("UPDATE runs SET state=? WHERE id=?", (state, run.id))
            db.execute("DELETE FROM leases WHERE lane=? AND run_id=?", (run.lane.name, run.id))
            self.journal.record(db, run.id, "lease_released", state=state)

    def recover(self, run: Run, *, previous_writer_stopped=False):
        """Replay only compensating operations after a dead worker or failed cleanup."""
        with self.journal.transaction() as db:
            bound = self._binding(db, run.id)
        unregistered = not bound and self.lease_for_lane is not None
        if unregistered:
            intent = next((event["payload"] for event in reversed(self.journal.events(run.id))
                           if event["kind"] == "cluster_lease_intent"
                           and event["payload"]["holder"].startswith("formal.")), {})
            if intent.get("lane") == run.lane.name:
                bound = {"live": True, "identity": intent.get("identity")}
        if bound.get("live") and self.lease_for_lane is not None and previous_writer_stopped is not True:
            raise RuntimeError("Confirm prior writer and children stopped before takeover")
        if bound.get("identity") != self._identity(run):
            raise RuntimeError("This run does not own the quarantined lane")
        if bound.get("live") and self.lease_for_lane and released_after_cleanup(
            self.lease_for_lane(run.lane), self.journal, run.id
        ):
            return
        with self._cluster_lock(run, live=bound.get("live", False), recovery=True) as fence, self._lock(run.lane, fence):
            with self.journal.transaction() as db:
                row = db.execute("SELECT run_id FROM leases WHERE lane=?", (run.lane.name,)).fetchone()
                if (row and row["run_id"] != run.id) or (row is None and not fence):
                    raise RuntimeError("This run does not own the quarantined lane")
            if unregistered:
                if row or self.injector.store.read(run.lane)[1] is not None or (
                    isinstance(self.ports, LaneServices) and self.ports.lifecycle.active_generation(run.lane) is not None
                ):
                    raise RuntimeError("The lane has active work beyond the Lease claim")
                release_after_cleanup(fence, self.journal, run.id, lane=run.lane.name)
                return
            if bound["live"]:
                self._cleanup(run, self.injector.catalog.get(run.case.fault_id))
            else:
                with self._phase(run, "cleanup"):
                    self.sessions.close(run.id)
            self._release(run, "aborted")
            if fence:
                release_after_cleanup(fence, self.journal, run.id, lane=run.lane.name)

    def execute(self, run: Run, adapter: Adapter | None = None,
                replay: tuple[Snapshot, Trigger] | None = None) -> Answer | None:
        if (adapter is None) != (run.track == "oracle"):
            raise ValueError("Agent tracks require an adapter; the oracle has no agent")
        if replay is not None and (run.track != "common" or replay[0].lane != run.lane or replay[1].lane != run.lane.name):
            raise ValueError("Replay requires the common track and matching snapshot scope")
        if replay is not None:
            raw = [json.loads(row.content) for row in replay[0].records]
            if Snapshot.build(run.lane, replay[0].start, replay[0].end, raw) != replay[0]:
                raise ValueError("Replay snapshot is outside the evidence allowlist")
        if adapter is not None and not isinstance(self.injector.store, MemoryControl):
            verify = getattr(self.sessions, "verify_visibility", None)
            if verify is None or verify(run) is not True:
                raise PermissionError("Agent visibility boundary has not been verified")
        mechanism = self.injector.catalog[run.case.fault_id] if run.case.fault_id else None
        execution = sha256(encode([adapter.id if adapter else None, adapter.version if adapter else None,
                                   (replay[0].id, asdict(replay[1])) if replay else None])).hexdigest()
        with self._cluster_lock(run, live=replay is None) as fence, self._lock(run.lane, fence):
            if not self._acquire(run, execution, live=replay is None):
                stored = next((event for event in reversed(self.journal.events(run.id))
                               if event["kind"] == "answer"), None)
                if fence:
                    fence.release()
                return Answer.parse(stored["payload"]["answer"]) if stored else None
            state = "failed"
            try:
                answer = self._execute(run, adapter, replay, mechanism)
                state = "complete"
                return answer
            finally:
                if replay is None:
                    self._cleanup(run, mechanism)
                else:
                    with self._phase(run, "cleanup"):
                        self.sessions.close(run.id)
                self._release(run, state)
                if fence:
                    release_after_cleanup(fence, self.journal, run.id, lane=run.lane.name)

    def _execute(self, run, adapter, replay, mechanism):
        snapshot, replay_event = replay if replay else (None, None)
        live = replay is None
        verifier = self._verifier(run)
        attestation = run.case.image
        live_images = isinstance(self.ports, LaneServices)
        if live:
            with self._phase(run, "reset") as deadline:
                if self.injector.store.read(run.lane)[1] is not None:
                    raise RuntimeError("Lane fault profile requires recovery")
                fresh_checks = set()
                if live_images:
                    declared = attestation or {}
                    if not isinstance(declared, dict):
                        raise ValueError("Live images must be declared by workload and immutable digest")
                    self._stage_images(run, declared, mechanism)
                    fresh_checks = self.ports.prepare(run.lane, run.id, self.journal,
                                                     quota_fixture=run.case.fault_id == "K30")
                checks = self.ports.reset(run.lane, run.case.seed, run.case.traffic, run.case.phase, f"{run.id}:reset", deadline)
                checks |= fresh_checks
                if not RESET_CHECKS <= checks:
                    raise RuntimeError("Lane reset checks are incomplete")
                self.journal.append(run.id, "reset_checks", checks=sorted(checks))
        baseline_start = self.clock()
        if live:
            with self._phase(run, "baseline") as deadline:
                last_image_check = None

                def confirm_baseline():
                    nonlocal last_image_check
                    now = self.clock()
                    if live_images and declared and (last_image_check is None or now - last_image_check >= 30):
                        if self.ports.image_digests(run.lane, declared) != declared:
                            raise RuntimeError("A workload image changed during baseline")
                        last_image_check = now
                    return verifier.healthy_since(run.lane, baseline_start, now, 600)

                baseline = self._until(confirm_baseline, deadline, lambda: self.check(run, deadline))
                if baseline is None:
                    raise RuntimeError("Lane baseline is unhealthy")
                if live_images and declared:
                    observed = self.ports.image_digests(run.lane, declared)
                    if observed != declared:
                        raise RuntimeError("A workload image changed during baseline")
                    self.journal.append(run.id, "baseline", start=baseline_start, confirmed_at=baseline,
                                        variant_images=observed)
                    recorded = next(event["payload"] for event in self.journal.events(run.id)
                                    if event["kind"] == "baseline")
                    attestation = attest_baseline(declared, recorded)
        injected_at = self.clock()
        if live:
            with self._phase(run, "inject"):
                if mechanism:
                    if live_images and self.ports.image_digests(run.lane, declared) != declared:
                        raise RuntimeError("A workload image changed before injection")
                    self.injector.inject(run.lane, run.id, run.case.fault_id, run.case.condition,
                                         run.case.intensity, attestation, traffic=run.case.traffic, phase=run.case.phase)
            publication_grace = OBSERVATION_PUBLICATION_GRACE if mechanism else 0
            with self._phase(run, "qualify", PHASE_SECONDS["qualify"] + publication_grace) as deadline:
                self.ports.check_database(run.lane)
                self.journal.append(run.id, "qualify_pg_hba")
                if mechanism:
                    window_end = deadline - publication_grace
                    self.journal.append(run.id, "qualification_window", start=injected_at,
                                        window_end=window_end, publication_deadline=deadline)
                    breach = self._until(
                        lambda: verifier.qualify(run.lane, mechanism, injected_at,
                                                 min(self.clock(), window_end), consecutive=2),
                        deadline, lambda: self.check(run, deadline),
                    )
                    if breach is None:
                        raise RuntimeError("Could not confirm consecutive mechanism and SLO breach windows")
                    self.journal.append(run.id, "breach", stamp=breach)
                if run.track == "common":
                    captured_at = self.clock()
                    snapshot = self.ports.capture(run.lane, baseline_start, captured_at, deadline)
                    if (snapshot.lane, snapshot.start, snapshot.end) != (run.lane, baseline_start, captured_at):
                        raise ValueError("Captured snapshot is outside the run evidence window")

        duration = 600 if run.track == "common" else PHASE_SECONDS["run"]
        answer = None
        with self._phase(run, "run", duration) as deadline:
            if adapter is not None:
                check = lambda: self.check(run, deadline)
                event = replay_event
                if live and mechanism:
                    find_event = lambda: webhook.find(self.journal, run.lane, injected_at, self.clock(),
                                                       mechanism["verifier"]["slo"])
                    event = (self._until(find_event, min(deadline, self.clock() + 120), check)
                             if run.track == "native" else find_event())
                if event is None:
                    if live and mechanism:
                        self.journal.append(run.id, "webhook_missing")
                        if run.track == "native":
                            raise RuntimeError("No unified webhook for the qualified native fault")
                    digest = sha256(f"{run.case.id}:{run.track}".encode()).hexdigest()
                    source = "fallback" if mechanism else "scheduled"
                    event = Trigger(f"evt_{digest}", run.lane.name, injected_at, run.case.symptoms, None, source)
                if run.track == "native" and event.received_at is not None:
                    deadline = min(deadline, event.received_at + duration)
                check()
                self.journal.append(run.id, "agent_trigger", **asdict(event))
                if live and snapshot is not None:
                    self.ports.persist(run.id, snapshot, event)
                    self.journal.append(run.id, "snapshot_saved", snapshot_id=snapshot.id)
                tools = EvidenceTools(run.id, snapshot, self.journal, check) if snapshot else None
                request = self.sessions.open(run, event, tools, deadline, check)
                self.journal.append(run.id, "agent_started", adapter=adapter.id, version=adapter.version,
                                    prompt=request.prompt, snapshot_id=snapshot.id if snapshot else None, deadline=deadline)
                try:
                    answer = adapter.run(request)
                    check()
                    self.journal.append(run.id, "answer", answer=answer.as_dict())
                except BaseException:
                    adapter.cancel(run.id)
                    raise
                finally:
                    self.sessions.close(run.id)
            elif mechanism:
                self._until(
                    lambda: verifier.healthy_since(run.lane, injected_at, self.clock(),
                                                        mechanism["verifier"]["recovery_seconds"], mechanism),
                    deadline, lambda: self.check(run, deadline),
                )
        with self._phase(run, "verify") as deadline:
            if live and run.track != "common":
                recovery = self._until(
                    lambda: verifier.healthy_since(run.lane, injected_at, self.clock(), 300, mechanism),
                    deadline, lambda: self.check(run, deadline),
                )
                self.journal.append(run.id, "recovery", stamp=recovery, oracle=run.track == "oracle")
        return answer

    def _stage_images(self, run, declared, mechanism):
        from .live.pilot import VARIANT_WORKLOADS
        from .live.postgres_lock import install
        from .live.variant_rollout import BASE_IMAGES, matches, rollout

        required = set(VARIANT_WORKLOADS.get(run.case.fault_id, ()))
        if set(declared) != required or any(not matches(image, workload) for workload, image in declared.items()):
            raise ValueError("Declare all role-specific immutable workload images")
        if mechanism and mechanism["inject"]["requires_image_smoke"] and not declared:
            raise ValueError("Use the pilot executor for cases requiring proxy image staging")
        client = self.ports.lifecycle
        if client.active_generation(run.lane) or self.ports.image_digests(run.lane, BASE_IMAGES) != BASE_IMAGES:
            raise RuntimeError("Lane needs recovery before formal staging")
        self.journal.append(run.id, "staging_intent", images=declared)
        if run.case.fault_id == "T21":
            self.journal.append(run.id, "postgres_fixture_intent")
            install(client, run.lane)
        for workload, image in declared.items():
            rollout(client, run.lane, workload, image)
