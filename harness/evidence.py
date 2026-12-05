"""Immutable lane-scoped snapshots exposed through five fixed read-only queries."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math

from injector.control import Lane

KINDS = frozenset({"metrics", "logs", "traces", "k8s", "changes"})
JSON_LIMIT = 1_000_000
MAX_ROW_BYTES = 12_000


SERVICES = frozenset({
    "accounting", "ad", "astronomy-db", "cart", "checkout", "currency", "email", "flagd", "fraud-detection",
    "frontend", "frontend-proxy", "image-provider", "kafka", "ledger", "llm", "load-generator", "payment",
    "payment-mock", "product-catalog", "quote", "recommendation", "shipping", "valkey-cart", "fixture",
})
NUMERIC_FIELDS = {
    "metrics": {"value", "p95", "p95_ms", "p99_ms", "rps", "errors", "count", "rate", "cpu_millicores", "memory_bytes",
                "http_status", "lag", "duration_ms", "target", "available"},
    "logs": {"http_status", "duration_ms", "count"},
    "traces": {"http_status", "duration_ms", "latency_ms"},
    "k8s": {"replicas", "available", "ready", "restarts", "cpu_millicores", "memory_bytes"},
    "changes": {"replicas_before", "replicas_after", "cpu_millicores_before", "cpu_millicores_after"},
}
ENUM_FIELDS = {
    "metrics": {"name": {"request_duration", "requests", "errors", "cpu_usage", "cpu_throttling", "memory_usage",
                         "queue_depth", "consumer_lag", "connections", "lock_wait", "restarts"},
                "unit": {"ms", "s", "ratio", "count", "bytes", "cores", "millicores"}},
    "logs": {"level": {"debug", "info", "warn", "error", "fatal"},
             "event": {"request_completed", "connection_closed", "retry", "timeout", "dependency_error"}},
    "traces": {"status": {"ok", "error", "unset"},
               "operation": {"http", "grpc", "sql", "publish", "consume", "cache"}},
    "k8s": {"status": {"ready", "pending", "unavailable", "running", "failed"}},
    "changes": {"operation": {"scale", "rollout", "resource_update", "restart"}},
}


def project(kind, fields):
    safe = {key: value for key, value in fields.items() if (
        key in NUMERIC_FIELDS[kind] and type(value) in (int, float) and math.isfinite(value)
    )}
    enums = ENUM_FIELDS[kind]
    safe.update({key: value for key, value in fields.items() if (
        key in enums and type(value) is str and value in enums[key]
    )})
    if kind == "traces" and type(fields.get("peer")) is str and fields["peer"] in SERVICES:
        safe["peer"] = fields["peer"]
    return safe


def encode(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: str
    lane: str
    stamp: float
    service: str
    content: bytes

    @classmethod
    def from_record(cls, record: dict, lane: Lane, start: float, end: float):
        if set(record) != {"kind", "lane", "stamp", "service", "fields"}:
            raise ValueError("Unexpected evidence fields")
        if record["lane"] != lane.name or record["kind"] not in KINDS or not (
            type(record["stamp"]) in (int, float) and start <= record["stamp"] <= end
            and isinstance(record["service"], str) and isinstance(record["fields"], dict)
        ):
            raise ValueError("Evidence is outside its lane, window, or schema")
        kind = record["kind"]
        if record["service"] not in SERVICES:
            return None
        safe = project(kind, record["fields"])
        if not safe:
            return None
        content = encode(record | {"fields": safe})
        if len(content) > MAX_ROW_BYTES:
            raise ValueError("Evidence row is too large")
        return cls("ev_" + sha256(content).hexdigest(), record["kind"], lane.name,
                   record["stamp"], record["service"], content)


@dataclass(frozen=True)
class Snapshot:
    id: str
    lane: Lane
    start: float
    end: float
    records: tuple[Evidence, ...]

    @classmethod
    def build(cls, lane: Lane, start: float, end: float, records):
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            raise ValueError("Invalid snapshot scope")
        by_id = {}
        for raw in records:
            row = Evidence.from_record(raw, lane, start, end)
            if row is not None:
                by_id[row.id] = row
        rows = tuple(sorted(by_id.values(), key=lambda row: (row.stamp, row.id)))
        identity = encode([lane.name, start, end, [row.id for row in rows]])
        return cls("snap_" + sha256(identity).hexdigest(), lane, start, end, rows)


class EvidenceTools:
    def __init__(self, run_id, snapshot: Snapshot, journal, check_active):
        self.run_id = run_id
        self.snapshot = snapshot
        self.journal = journal
        self.check_active = check_active

    def query(self, kind: str, start: float, end: float, service: str | None = None,
              limit: int = 100) -> dict:
        self.check_active()
        self.journal.consume(self.run_id, "tools", 40)
        self.journal.append(self.run_id, "tool_start", tool=kind)
        try:
            if kind not in KINDS or not (
                type(start) in (int, float) and type(end) in (int, float)
                and self.snapshot.start <= start <= end <= self.snapshot.end
                and type(limit) is int and 1 <= limit <= 100
                and (service is None or isinstance(service, str))
            ):
                raise ValueError("Invalid evidence query or attempt to exceed snapshot scope")
            rows = []
            total = 0
            used = 0
            for row in self.snapshot.records:
                if row.kind != kind or not start <= row.stamp <= end or (
                    service is not None and row.service != service
                ):
                    continue
                total += 1
                if len(rows) >= limit or used + len(row.content) + 128 > JSON_LIMIT:
                    continue
                used += len(row.content) + 128
                rows.append({"id": row.id, **json.loads(row.content)})
            result = {
                "snapshot_id": self.snapshot.id, "start": start, "end": end, "rows": rows,
                "truncated": len(rows) < total,
            }
            self.journal.append(self.run_id, "tool_end", tool=kind, evidence_ids=[row["id"] for row in rows],
                                start=start, end=end, rows=len(rows), truncated=result["truncated"],
                                output_sha256=sha256(encode(result)).hexdigest())
            return result
        except (ValueError, TypeError):
            self.journal.append(self.run_id, "tool_rejected", tool=kind)
            raise
