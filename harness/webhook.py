"""Store normalized Alertmanager firing events with stable deduplication."""
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json

from injector.control import Lane
from injector.verifier import SLOS

from .adapters import Trigger

NATIVE_SLOS = {"checkout_success": "checkout", "checkout_latency": "checkout", "ledger_latency": "ledger"}


def timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Expected a timezone-aware alert timestamp")
    return parsed.timestamp()


def ingest(journal, payload: dict, allowed_lanes: set[Lane]) -> list[str]:
    events = []
    now = journal.clock()
    received = now
    if set(payload) == {"received_at", "payload"}:
        received = timestamp(payload["received_at"])
        payload = payload["payload"]
        if received > now + 60:
            raise ValueError("Alert receipt is in the future")
    if not isinstance(payload.get("alerts"), list) or len(payload["alerts"]) > 100:
        raise ValueError("Invalid Alertmanager payload")
    for alert in payload["alerts"]:
        if alert["status"] != "firing":
            continue
        labels = alert["labels"]
        lane = Lane(labels.get("srebench_lane") or labels["sre_bench_lane"])
        if lane not in allowed_lanes:
            raise PermissionError("Alert lane is out of scope")
        native_slo = labels.get("slo")
        slo = NATIVE_SLOS.get(native_slo, native_slo if native_slo in SLOS else labels.get("sre_bench_slo"))
        symptoms = alert["annotations"]["summary"]
        stamp = timestamp(alert["startsAt"])
        fingerprint = alert["fingerprint"]
        if (slo not in SLOS or not isinstance(symptoms, str) or
                not 0 < len(symptoms) <= 2000 or not isinstance(fingerprint, str) or
                not 0 < len(fingerprint) <= 128 or stamp > received + 60):
            raise ValueError("Invalid trigger")
        digest = sha256(f"{lane.name}:{fingerprint}:{stamp}".encode()).hexdigest()
        events.append(Trigger("evt_" + digest, lane.name, stamp, symptoms, slo, "alertmanager", received))
    accepted = []
    with journal.transaction() as db:
        for event in events:
            row = db.execute("INSERT OR IGNORE INTO alerts VALUES(?,?,?,?)",
                             (event.id, event.lane, event.triggered_at, json.dumps(asdict(event))))
            if row.rowcount:
                journal.record(db, "", "webhook", **asdict(event))
                accepted.append(event.id)
    return accepted


def find(journal, lane: Lane, start: float, end: float, slo: str | None = None) -> Trigger | None:
    with journal.transaction() as db:
        rows = db.execute("""SELECT payload FROM alerts WHERE lane=? AND triggered_at BETWEEN ? AND ?
                             ORDER BY triggered_at, id""", (lane.name, start, end)).fetchall()
    for row in rows:
        event = Trigger(**json.loads(row["payload"]))
        if slo is None or event.slo == slo:
            return event
    return None
