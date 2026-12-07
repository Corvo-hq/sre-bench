"""Project a closed formal run from a read-only journal into a private v2 draft."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3


PRODUCTS = {"P01": "opensre", "P02": "nuphos-claude", "P03": "signoz-agent", "P04": "holmesgpt"}
TOKEN_FIELDS = {"input_tokens": "input", "output_tokens": "output",
                "cache_write_tokens": "cache_write", "cache_read_tokens": "cache_read"}


def budget_cutoff(events):
    return next((row for row in events if row["kind"] == "model_budget_rejected"
                 and row["payload"].get("budget_exhausted_at")), None)


def product_outcome(events):
    cutoff = budget_cutoff(events)
    if cutoff:
        return {"outcome": "budget_exhausted", "budget_exhausted_at": cutoff["payload"]["budget_exhausted_at"]}
    if any(row["kind"] == "product_diagnosis_retained" for row in events):
        return {"outcome": "submitted"}
    failure = next((row["payload"]["reason"] for row in events
                    if row["kind"] == "product_investigation_failed"), None)
    if not any(row["kind"] == "product_alert_trigger" for row in events):
        if failure is None:
            raise ValueError("A missing trigger requires a recorded investigation failure")
        return {"outcome": "trigger_failed"}
    return {"outcome": "rca_timeout" if failure == "TimeoutError" else "no_rca"}


def load_events(journal, run):
    with sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run,)).fetchall()
    return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]


def measured_usage(events):
    reserved = [row["payload"]["id"] for row in events if row["kind"] == "model_reserved"]
    receipts = [row["payload"] for row in events if row["kind"] == "model_receipt"]
    received = {receipt["id"] for receipt in receipts}
    if len(received) != len(receipts) or len(set(reserved)) != len(reserved) or received - set(reserved):
        raise ValueError("Model journal contains an unmatched or duplicate receipt or reservation")
    fields = {public: [(receipt["tokens"] or {}).get(field) for receipt in receipts]
              for public, field in TOKEN_FIELDS.items()}
    fields["usd_micros"] = [receipt["usd_micro"] for receipt in receipts]
    usage, reasons = {}, {}
    for public, samples in fields.items():
        if received == set(reserved) and all(type(amount) is int for amount in samples):
            usage[public] = sum(samples)
        else:
            usage[public] = None
            interrupted = any(amount is None and receipt["status"] == "UpstreamFailure"
                              for amount, receipt in zip(samples, receipts))
            reasons["usage." + public] = "upstream_interrupted" if interrupted else "receipt_missing"
    return usage, reasons


def project(events, round_number, *, pricing_at=None, reviewed=None):
    first = {}
    for row in events:
        first.setdefault(row["kind"], row)
    required = {"product_version_verified", "inject", "qualified", "post_cleanup_health", "pilot_lease_released"}
    if not required <= first.keys():
        raise ValueError("A formal draft needs a qualifying incident, healthy cleanup, and Lease release")
    inject = first["inject"]["payload"]
    ended = first["pilot_lease_released"]["stamp"]
    outcome = product_outcome(events)
    cutoff = budget_cutoff(events)
    measured = events if cutoff is None else [row for row in events if row["seq"] <= cutoff["seq"]]
    usage, reasons = measured_usage(measured)
    if usage["usd_micros"] is not None and pricing_at is None:
        raise ValueError("Supply the recorded pricing date for the measured fee")
    retained = next((row for row in measured if row["kind"] == "product_diagnosis_retained"), None)
    rca, rca_ms = None, None
    if retained:
        if "product_alert_trigger" not in first:
            raise ValueError("A retained diagnosis requires the reference SLO alert")
        reference = datetime.fromisoformat(first["product_alert_trigger"]["payload"]["reference_at"]).timestamp()
        breach = first["qualified"]["payload"]["breach_start"]
        if not inject["started"] <= breach <= reference <= retained["stamp"] <= ended:
            raise ValueError("Formal diagnosis timeline is inconsistent")
        rca_ms = round((retained["stamp"] - reference) * 1000)
        rca = "產品診斷已記錄，待盲評及去敏審閱。"
    else:
        reasons["timing.rca_ms"] = outcome["outcome"]
    attempted_repair = {"product_candidate_pending_app", "product_candidate_pending_review"} & first.keys()
    product = first["product_version_verified"]["payload"]["product"]
    result = {"product_id": PRODUCTS[product], "case_id": inject["mechanism"], "round": round_number,
              "diagnosis": "not_scored", "repair": "not_scored" if attempted_repair else "not_attempted",
              "rca": rca, "pr_url": None, **outcome,
              "completed_at": datetime.fromtimestamp(ended, timezone.utc).isoformat().replace("+00:00", "Z"),
              "timing": {"rca_ms": rca_ms}, "usage": usage, "pricing_at": pricing_at, "missing_reasons": reasons}
    if reviewed is not None:
        if set(reviewed) != {"diagnosis", "repair", "rca", "pr_url"}:
            raise ValueError("Only the reviewed diagnosis, repair, RCA text and PR may override the draft")
        if not retained and (reviewed["rca"] is not None or reviewed["diagnosis"] != "not_scored"):
            raise ValueError("A review cannot add an RCA or diagnosis score where the product produced none")
        result.update(reviewed)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("run")
    parser.add_argument("--round", required=True, type=int)
    parser.add_argument("--pricing-at")
    parser.add_argument("--review", type=Path)
    args = parser.parse_args()
    review = json.loads(args.review.read_bytes()) if args.review else None
    row = project(load_events(args.journal, args.run), args.round, pricing_at=args.pricing_at, reviewed=review)
    print(json.dumps({"schema_version": 2, "status": "pending_review", "published_at": None, "results": [row]},
                     indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
