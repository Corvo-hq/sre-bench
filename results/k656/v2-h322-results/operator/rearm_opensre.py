"""Apply the orch-approved H322 recovery for the single interrupted OpenSRE request."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import subprocess
import time


RUN = "d43eb998bff44de5b0d667e558ed9e58"
REQUEST = "af80611cfcea4228b6700523f912a301"
RESERVED = 134_904
H322_LIMIT = 13_000_000
PILOT_LIMIT = 350_000_000
LEASE_UID = "c894a315-c7db-4f18-9128-1ba4cc38f084"
CONTEXT = "gke_corvo-qa_asia-east1-b_sre-bench-k656"


def assert_lane_idle(kubeconfig):
    response = subprocess.run(
        ["kubectl", "--kubeconfig", str(kubeconfig), "--context", CONTEXT, "--request-timeout=12s",
         "-n", "sre-bench-lane-01", "get", "lease", "sre-bench-run-lock", "-o", "json"],
        check=True, capture_output=True, timeout=16,
    )
    lease = json.loads(response.stdout)
    if lease["metadata"]["uid"] != LEASE_UID or lease["spec"].get("holderIdentity"):
        raise RuntimeError("The expected lane Lease is not idle")


def rearm(db, now, apply):
    if not db.execute("SELECT 1 FROM gateway_stop WHERE id=1").fetchone():
        raise RuntimeError("The gateway is already open")
    if db.execute("SELECT 1 FROM leases LIMIT 1").fetchone():
        raise RuntimeError("A local round still owns a lane")
    ended = db.execute("SELECT seq FROM events WHERE run_id=? AND kind='pilot_lease_released'", (RUN,)).fetchall()
    if len(ended) != 1:
        raise RuntimeError("OpenSRE cleanup and Lease release have not been recorded")
    abnormal = [(row["seq"], row["run_id"], json.loads(row["payload"])) for row in db.execute(
        "SELECT seq,run_id,payload FROM events WHERE kind='model_receipt' AND "
        "(json_extract(payload,'$.status') <> 'ok' OR json_type(payload,'$.tokens') IS NOT 'object')"
    )]
    if len(abnormal) != 1:
        raise RuntimeError("The stopped gateway has a different set of unsettled receipts")
    seq, run, receipt = abnormal[0]
    if (seq >= ended[0]["seq"] or run != RUN or receipt["id"] != REQUEST or receipt["tokens"] is not None
            or receipt["status"] != "UpstreamFailure" or receipt["charged_to_guard"] != RESERVED
            or receipt["upstream_id"] is not None or receipt["usd_micro"] is not None):
        raise RuntimeError("The interrupted receipt differs from the approved incident")
    row = db.execute("SELECT * FROM model_requests WHERE id=?", (REQUEST,)).fetchone()
    if (not row or row["run_id"] != RUN or row["reserved_cost"] != RESERVED or row["cost"] != RESERVED
            or row["input_used"] != row["reserved_input"] or row["output_used"] != row["reserved_output"]
            or db.execute("SELECT 1 FROM model_requests WHERE cost IS NULL LIMIT 1").fetchone()):
        raise RuntimeError("The interrupted reservation is not fully retained or there is an in-flight request")
    cloud = db.execute("SELECT * FROM cloud_budget WHERE id=1").fetchone()
    if not cloud or not 0 <= now - cloud["recorded_at"] < 900:
        raise RuntimeError("Cloud budget sample is stale")
    spend = db.execute("SELECT COALESCE(SUM(cost),0) FROM model_requests").fetchone()[0]
    if (spend + cloud["accrued"] + cloud["reserved"] >= PILOT_LIMIT
            or db.execute("SELECT 1 FROM budget_alerts WHERE threshold=100").fetchone()):
        raise RuntimeError("The pilot hard budget applies")
    sample = db.execute("SELECT payload FROM events WHERE run_id='' AND kind='cloud_budget' ORDER BY seq DESC LIMIT 1").fetchone()
    hourly = Decimal(json.loads(sample["payload"])["inventory"]["hourly_usd"])
    forecast = int((3 * hourly * 1_000_000 + 1_100_000 + spend).to_integral_value(rounding="ROUND_CEILING"))
    if forecast >= H322_LIMIT:
        raise RuntimeError("The H322 campaign has insufficient remaining budget")
    audit = {"receipt_id": REQUEST, "charged_to_guard": RESERVED, "h322_cap_usd_micros": H322_LIMIT,
             "h322_estimated_usd_micros": forecast, "cloud_sample_at": cloud["recorded_at"],
             "upstream_usage": "unknown", "reason": "Orch approved rearming after the OpenSRE upstream interruption and cleanup, retaining the full reservation."}
    if apply:
        db.execute("INSERT INTO events(stamp,run_id,kind,payload) VALUES(?,?,?,?)",
                   (now, RUN, "model_guard_rearmed", json.dumps(audit, sort_keys=True)))
        db.execute("DELETE FROM gateway_stop WHERE id=1")
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("kubeconfig", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (args.journal.parent / "KILL").exists():
        raise RuntimeError("The operator kill switch is active")
    assert_lane_idle(args.kubeconfig)
    mode = "rw" if args.apply else "ro"
    with sqlite3.connect(args.journal.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=10) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        result = rearm(db, time.time(), args.apply)
    print(json.dumps(result | {"applied": args.apply}, sort_keys=True))


if __name__ == "__main__":
    main()
