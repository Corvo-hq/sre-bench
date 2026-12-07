"""Load the explicitly reviewed, bounded K656 report publication."""
from datetime import datetime
import json
import re

MAX_BYTES = 160_000
PRODUCTS = {"P01", "P02", "P03", "P04"}
STATES = {"completed", "trigger_failed", "rca_timeout", "pr_timeout", "validation_failed", "stopped"}
TIMING = ("rca_ms", "pr_ms", "notification_ms", "native_delivery_ms", "startup_ms")
USAGE = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens",
         "first_input_tokens", "tool_steps", "usd_micros")
LINK = re.compile(r"https://github\.com/Corvo-hq/sre-bench-sandbox/pull/[1-9][0-9]*")


def shape(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("Unexpected fields in reviewed product results")


def time_string(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise ValueError("Expected a UTC time with second precision")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def note(value, limit, *, nullable=False):
    if nullable and value is None:
        return
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 and char not in "\n\t" for char in value)):
        raise ValueError("Invalid reviewed text")


def number(value, maximum):
    if value is not None and (type(value) is not int or not 0 <= value <= maximum):
        raise ValueError("Invalid product measurement")


def numbers(value, keys, maximum):
    shape(value, keys)
    for measurement in value.values():
        number(measurement, maximum)


def checked_result(row, mechanisms, reviewed):
    shape(row, ("run_id", "case", "lane", "product", "completed_at", "status", "trigger",
                "diagnosis", "score", "component", "mechanism", "timing", "usage", "usage_note",
                "pricing_at", "pr", "notification", "versions", "coverage", "limit_reason"))
    if (not isinstance(row["run_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", row["run_id"])
            or row["case"] not in mechanisms or row["lane"] not in {"lane-01", "lane-02"}
            or row["product"] not in PRODUCTS or time_string(row["completed_at"]) > reviewed
            or row["status"] not in STATES or row["trigger"] not in {
                "alertmanager-webhook", "signoz-webhook", "alertmanager-pull",
            }):
        raise ValueError("Invalid formal product run identity")
    expected = {"P01": "alertmanager-webhook", "P02": "alertmanager-webhook",
                "P03": "signoz-webhook", "P04": "alertmanager-pull"}[row["product"]]
    if row["trigger"] != expected:
        raise ValueError("Product run uses the wrong native trigger")
    note(row["diagnosis"], 12_000, nullable=True)
    number(row["score"], 2)
    note(row["component"], 160, nullable=True)
    note(row["mechanism"], 500, nullable=True)
    if row["diagnosis"] is None and any(row[key] is not None for key in ("component", "mechanism", "score")):
        raise ValueError("A missing diagnosis cannot have a root-cause score")
    numbers(row["timing"], TIMING, 86_400_000)
    numbers(row["usage"], USAGE, 1_000_000_000)
    note(row["usage_note"], 500, nullable=all(value is not None for value in row["usage"].values()))
    if row["pricing_at"] is not None:
        time_string(row["pricing_at"])
    elif row["usage"]["usd_micros"] is not None:
        raise ValueError("Known cost requires pricing provenance")
    note(row["limit_reason"], 500, nullable=True)
    shape(row["pr"], ("url", "status", "reason"))
    pr = row["pr"]
    if (pr["status"] not in {"missing", "rejected", "verified", "ineffective", "inconclusive"}
            or (pr["url"] is not None and (not isinstance(pr["url"], str) or not LINK.fullmatch(pr["url"])))
            or (pr["url"] is None and pr["status"] in {"verified", "ineffective", "inconclusive"})):
        raise ValueError("Invalid sandbox PR verification result")
    note(pr["reason"], 500, nullable=True)
    shape(row["notification"], ("status", "channel", "text", "score"))
    notification = row["notification"]
    if notification["status"] not in {"delivered", "missing", "not_applicable"}:
        raise ValueError("Invalid product notification result")
    delivered = notification["status"] == "delivered"
    note(notification["channel"], 120, nullable=not delivered)
    note(notification["text"], 3_000, nullable=not delivered)
    if notification["status"] == "not_applicable" and notification["score"] is not None:
        raise ValueError("An inapplicable notification cannot be scored")
    number(notification["score"], 2)
    versions = row["versions"]
    shape(versions, ("product", "model", "signoz_mcp", "signoz"))
    for key, version in versions.items():
        note(version, 180, nullable=key.startswith("signoz") and row["product"] != "P03")
    shape(row["coverage"], ("tools", "sources", "gaps", "fallback"))
    for text in row["coverage"].values():
        note(text, 1_500, nullable=True)


def load(path, mechanisms):
    if path is None:
        return {"version": 1, "reviewed_at": None, "runs": []}
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Product publication exceeds its configured size")
    value = json.loads(raw)
    shape(value, ("version", "reviewed_at", "runs"))
    if type(value["version"]) is not int or value["version"] != 1 or not isinstance(value["runs"], list):
        raise ValueError("Unsupported product publication format")
    reviewed = time_string(value["reviewed_at"])
    seen = set()
    for row in value["runs"]:
        checked_result(row, mechanisms, reviewed)
        if row["run_id"] in seen:
            raise ValueError("Repeated run ID in product publication")
        seen.add(row["run_id"])
    value["runs"].sort(key=lambda row: (row["completed_at"], row["run_id"]), reverse=True)
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if len(encoded) > MAX_BYTES:
        raise ValueError("Normalized product publication exceeds its configured size")
    return value
