"""Read-only snapshot exchange and the reset/cleanup client for provisioned lanes."""
from dataclasses import asdict
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from injector.control import KubeConfigMaps

from .adapters import Trigger
from .evidence import Snapshot, encode

LIFECYCLE_REQUEST = "sre-bench-lifecycle-request"
LIFECYCLE_STATUS = "sre-bench-lifecycle-status"


class KubeLifecycle(KubeConfigMaps):
    """Send fixed, idempotent requests to a separately deployed lane lifecycle controller."""
    def request(self, lane, command, key, deadline, *, owner=None, **args):
        if not self.writable or command not in {"reset", "cleanup"}:
            raise PermissionError("This identity cannot control lane lifecycle")
        if time.time() >= deadline:
            raise TimeoutError("Lane lifecycle deadline expired")
        obj = self._get(lane, LIFECYCLE_REQUEST)
        request = {"op": command, "key": key, "deadline": deadline, **args}
        data = obj.setdefault("data", {})
        previous = json.loads(data.get("request.json", "null"))
        if owner is not None and command == "cleanup" and (
            previous is None or previous["key"] not in {f"{owner}:reset", f"{owner}:recovery", f"{owner}:cleanup"}
        ):
            return None
        same_key = previous is not None and previous["key"] == key
        if same_key and {k: v for k, v in previous.items() if k != "deadline"} != {
            k: v for k, v in request.items() if k != "deadline"
        }:
            raise RuntimeError("Lifecycle idempotency key reused with different arguments")
        if not same_key or previous["deadline"] < time.time():
            data["request.json"] = json.dumps(request, sort_keys=True)
            self._call(lane, ["replace", "-f", "-", "-o", "json"], obj)
        else:
            request = previous

        while time.time() < deadline:
            status = self._get(lane, LIFECYCLE_STATUS)
            completed = json.loads(status.get("data", {}).get("status.json", "null"))
            if completed and completed["key"] == key:
                if completed["state"] == "complete":
                    return completed
                if completed["state"] == "failed" and completed.get("deadline") == request["deadline"]:
                    raise RuntimeError("Lane lifecycle controller reported failure")
            time.sleep(min(2, max(0, deadline - time.time())))
        raise TimeoutError("Lane lifecycle controller did not report completion")

    def active_generation(self, lane):
        obj = self._get(lane, LIFECYCLE_STATUS)
        payload = json.loads(obj.get("data", {}).get("status.json", "null"))
        return payload and payload.get("generation")

    def reset(self, lane, seed, traffic, phase, key, deadline):
        run = key.removesuffix(":reset")
        return set(self.request(lane, "reset", key, deadline, seed=seed, traffic=traffic,
                                phase=phase, generation=run)["checks"])

    def cleanup(self, lane, key, deadline):
        self.request(lane, "cleanup", key, deadline)


class FileSnapshots:
    """Exchange normalized records with an independent collector using a protected directory."""
    def __init__(self, directory: Path):
        self.directory = directory

    def capture(self, lane, start, end, deadline):
        source = self.directory / f"{lane.name}.jsonl"
        records = []
        with source.open() as stream:
            for line in stream:
                if time.time() >= deadline:
                    raise TimeoutError("Snapshot capture exceeded its deadline")
                row = json.loads(line)
                if row["lane"] != lane.name:
                    raise ValueError("Collector returned a different lane")
                if start <= row["stamp"] <= end:
                    records.append(row)
        return Snapshot.build(lane, start, end, records)

    def save(self, path: Path, snapshot: Snapshot, event: Trigger):
        if snapshot.lane.name != event.lane:
            raise ValueError("Trigger and snapshot are for different lanes")
        content = encode({
            "id": snapshot.id, "lane": snapshot.lane.name, "start": snapshot.start, "end": snapshot.end,
            "records": [json.loads(row.content) for row in snapshot.records], "trigger": asdict(event),
        })
        with NamedTemporaryFile(dir=path.parent) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(stream.name, path)

    def load(self, path: Path, lane):
        data = json.loads(path.read_bytes())
        snapshot = Snapshot.build(lane, data["start"], data["end"], data["records"])
        event = Trigger(**data["trigger"])
        if snapshot.id != data["id"] or data["lane"] != lane.name or event.lane != lane.name:
            raise ValueError("Invalid snapshot identity or trigger scope")
        return snapshot, event


class LaneServices:
    def __init__(self, lifecycle: KubeLifecycle, snapshots: FileSnapshots):
        self.lifecycle = lifecycle
        self.snapshots = snapshots

    def reset(self, lane, seed, traffic, phase, key, deadline):
        if self.lifecycle.active_generation(lane):
            raise RuntimeError("Lane lifecycle generation requires recovery")
        self.check_database(lane)
        return self.lifecycle.reset(lane, seed, traffic, phase, key, deadline) | {"pg_hba"}

    def check_database(self, lane):
        # Observer deployment imports the lifecycle resource names from this module.
        from .live.observer import require_pg_hba_ready

        require_pg_hba_ready(self.lifecycle, lane)

    def prepare(self, lane, run_id, journal, *, quota_fixture=False):
        from .live.observer import query
        from .live.reset import prepare

        def record(topic, previous):
            journal.append(run_id, "reset_generation", kafka_topic=topic, previous=previous)

        self.check_database(lane)
        facts = query(self.lifecycle, lane, "smoke")
        if facts.get("dns_tls") is not True or facts.get("namespace") != lane.namespace:
            raise RuntimeError("Ready lane observer and Gateway are required")
        _, _, checks = prepare(self.lifecycle, lane, run_id, journal.path.parent / "k656-workspaces", record,
                               quota_fixture=quota_fixture)
        return set(checks) | {"dns_tls"}

    def image_digests(self, lane, workloads):
        from .live.variant_rollout import state

        return {workload: state(self.lifecycle, lane, workload)[1] for workload in workloads}

    def ensure_cleanup_generation(self, lane, run_id, deadline):
        generation = self.lifecycle.active_generation(lane)
        if generation is None:
            self.lifecycle.request(lane, "reset", f"{run_id}:recovery", deadline, traffic="steady", generation=run_id)
        elif generation != run_id:
            raise RuntimeError("Another generation owns the lane")

    def cleanup_plan(self, lane, run, events, healthy):
        from .live.pilot import verify_cleanup

        records = {row["kind"]: row["payload"] for row in events}
        plan = records.get("reset_generation", {})
        images = records.get("staging_intent", {}).get("images", {})
        verify_cleanup(self.lifecycle, self.lifecycle, lane, run, images, plan.get("kafka_topic"),
                       plan.get("previous"), False, False, postgres="postgres_fixture_intent" in records,
                       finish_health=healthy)

    def cleanup(self, lane, key, deadline):
        self.lifecycle.request(lane, "cleanup", key, deadline, owner=key.removesuffix(":cleanup"))

    def capture(self, lane, start, end, deadline):
        return self.snapshots.capture(lane, start, end, deadline)

    def persist(self, run_id, snapshot, event):
        archive = self.snapshots.directory / "captures"
        archive.mkdir(mode=0o700, exist_ok=True)
        self.snapshots.save(archive / f"{run_id}.json", snapshot, event)
