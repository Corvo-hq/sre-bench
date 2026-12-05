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
            previous is None or previous["key"] not in {f"{owner}:reset", f"{owner}:cleanup"}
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

    def reset(self, lane, seed, traffic, phase, key, deadline):
        return set(self.request(lane, "reset", key, deadline, seed=seed, traffic=traffic, phase=phase)["checks"])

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
        self.check_database(lane)
        return self.lifecycle.reset(lane, seed, traffic, phase, key, deadline) | {"pg_hba"}

    def check_database(self, lane):
        # Observer deployment imports the lifecycle resource names from this module.
        from .live.observer import require_pg_hba_ready

        require_pg_hba_ready(self.lifecycle, lane)

    def cleanup(self, lane, key, deadline):
        self.lifecycle.cleanup(lane, key, deadline)

    def capture(self, lane, start, end, deadline):
        return self.snapshots.capture(lane, start, end, deadline)

    def persist(self, run_id, snapshot, event):
        archive = self.snapshots.directory / "captures"
        archive.mkdir(mode=0o700, exist_ok=True)
        self.snapshots.save(archive / f"{run_id}.json", snapshot, event)
