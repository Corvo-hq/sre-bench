"""Project a closed formal run from a read-only journal into a private v2 review draft."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3


PRODUCTS = {"P01": "opensre", "P02": "nuphos-claude", "P03": "signoz-agent", "P04": "holmesgpt"}
TOKEN_FIELDS = {"input_tokens": "input", "output_tokens": "output", "cache_write_tokens": "cache_write",
                "cache_read_tokens": "cache_read"}


def load_events(journal, run):
    with sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True) as db:
        return [(stamp, kind, json.loads(payload)) for stamp, kind, payload in db.execute(
            "SELECT stamp, kind, payload FROM events WHERE run_id=? ORDER BY seq", (run,))]


def totals(events):
    reserved = [payload["id"] for _, kind, payload in events if kind == "model_reserved"]
    values = [payload for _, kind, payload in events if kind == "model_receipt"]
    received = {payload["id"] for payload in values}
    if len(received) != len(values) or len(set(reserved)) != len(reserved) or received - set(reserved):
        raise ValueError("Model journal contains an unmatched or duplicate receipt or reservation")
    fields = {public: [(receipt["tokens"] or {}).get(field) for receipt in values]
              for public, field in TOKEN_FIELDS.items()}
    fields["usd_micros"] = [receipt["usd_micro"] for receipt in values]
    usage, reasons = {}, {}
    for public, samples in fields.items():
        if received == set(reserved) and all(type(amount) is int for amount in samples):
            usage[public] = sum(samples)
        else:
            usage[public] = None
            interrupted = any(amount is None and receipt["status"] == "UpstreamFailure"
                              for amount, receipt in zip(samples, values))
            reasons["usage." + public] = "upstream_interrupted" if interrupted else "receipt_missing"
    return usage, reasons


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def project(events, round_number, *, pricing_at=None, reviewed=None):
    first = {}
    for stamp, kind, payload in events:
        first.setdefault(kind, (stamp, payload))
    must_have = {"product_version_verified", "inject", "qualified", "post_cleanup_health", "pilot_lease_released"}
    if not must_have <= first.keys():
        raise ValueError("A formal draft needs a qualifying incident, healthy cleanup, and Lease release")
    _, inject = first["inject"]
    _, qualification = first["qualified"]
    _, product = first["product_version_verified"]
    ended, _ = first["pilot_lease_released"]
    retained = first.get("product_diagnosis_retained")
    alert = first.get("product_alert_trigger")
    failure = first.get("product_investigation_failed")
    usage, reasons = totals(events)
    if usage["usd_micros"] is not None and pricing_at is None:
        raise ValueError("Supply the recorded pricing date for the measured fee")
    rca_ms = None
    if retained:
        if alert is None:
            raise ValueError("A retained diagnosis requires the reference SLO alert")
        reference = datetime.fromisoformat(alert[1]["reference_at"]).timestamp()
        if not inject["started"] <= qualification["breach_start"] <= reference <= retained[0] <= ended:
            raise ValueError("Formal diagnosis timeline is inconsistent")
        rca_ms = round((retained[0] - reference) * 1000)
        rca = "產品診斷已記錄，待盲評及去敏審閱。"
        outcome = "submitted"
    else:
        if alert is None:
            if failure is None:
                raise ValueError("A missing trigger requires a recorded investigation failure")
            outcome = "trigger_failed"
        elif failure is not None and failure[1].get("reason") == "TimeoutError":
            outcome = "rca_timeout"
        else:
            outcome = "no_rca"
        reasons["timing.rca_ms"] = outcome
        rca = None
    attempted_repair = {"product_candidate_pending_app", "product_candidate_pending_review"} & first.keys()
    result = {"product_id": PRODUCTS[product["product"]], "case_id": inject["mechanism"], "round": round_number,
              "diagnosis": "not_scored", "repair": "not_scored" if attempted_repair else "not_attempted",
              "rca": rca, "pr_url": None, "outcome": outcome, "completed_at": utc(ended),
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
