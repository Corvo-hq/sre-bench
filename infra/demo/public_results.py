"""Schema shared by the public report builder and the demo origin."""

from datetime import datetime
import re


PRODUCTS = {
    "opensre": "OpenSRE",
    "nuphos-claude": "Nuphos",
    "signoz-agent": "Claude Code ＋ SigNoz MCP",
    "holmesgpt": "HolmesGPT",
}
DEMO_RESULTS_LIMIT = 128 * 1024
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+]00:00)")
DEMO_FIELDS = {"product_id", "status", "observed_at", "summary"}


def utc_timestamp(value):
    if isinstance(value, str) and UTC_TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError("Expected a valid UTC RFC 3339 timestamp")


def validate_demo_results(records):
    if not isinstance(records, list):
        raise ValueError("Public demo results must be a list")
    for index, record in enumerate(records, 1):
        if (not isinstance(record, dict) or record.keys() != DEMO_FIELDS
                or not isinstance(record["product_id"], str) or record["product_id"] not in PRODUCTS
                or record["status"] not in ("completed", "failed")
                or not isinstance(record["summary"], str) or not record["summary"].strip()
                or len(record["summary"]) > 1200):
            raise ValueError(f"Invalid public demo result at row {index}")
        try:
            utc_timestamp(record["observed_at"])
        except ValueError:
            raise ValueError(f"Invalid observed_at in public demo result at row {index}") from None
    return records
