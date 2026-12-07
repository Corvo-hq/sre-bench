"""Fixed lane-01 query vocabulary and projections for the product observer."""

import base64
import binascii
import hmac
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

# The deployed ConfigMap includes the shared scrubber next to this module.
sys.path.append(str(Path(__file__).resolve().parents[1]))
from telemetry_redaction import PUBLIC_SPAN_FIELDS, scrub

LANE = "lane-01"
LANE_LABEL = "srebench_lane"
SERVICES = frozenset({
    "accounting", "ad", "cart", "checkout", "currency", "email", "frontend",
    "frontend-proxy", "fraud-detection", "image-provider", "payment", "product-catalog",
    "quote", "recommendation", "shipping",
})
TRACE_RESOURCE_SERVICES = SERVICES | {"flagd"}
METRICS = frozenset({
    "srebench_checkout_requests_total", "srebench_checkout_duration_seconds_bucket",
    "srebench_checkout_duration_seconds_count", "srebench_checkout_duration_seconds_sum",
    "container_cpu_usage_seconds_total", "container_cpu_cfs_periods_total",
    "container_cpu_cfs_throttled_periods_total", "container_cpu_cfs_throttled_seconds_total",
})
CHECKOUT_SOURCES = frozenset({"checkout-probe", "locust"})
NS = 1_000_000_000
LOOKBACK = 30
SAFE_NUMBER = re.compile(r"(?:-?(?:\d{1,30}(?:\.\d{1,30})?|\.\d{1,30})(?:[eE][+-]?\d{1,3})?|NaN|[+-]Inf)", re.ASCII)
LABEL_VALUES = {
    LANE_LABEL: frozenset({LANE}), "service_name": SERVICES | CHECKOUT_SOURCES,
    "container": SERVICES, "outcome": frozenset({"error", "success"}),
    "le": frozenset({"0.05", "0.1", "0.25", "0.5", "0.75", "1", "1.0", "2", "2.0", "5", "5.0", "+Inf"}),
}
SEVERITIES = frozenset({"TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"})


class Rejected(ValueError):
    def __init__(self, status=400):
        super().__init__(status)
        self.status = status


@dataclass(frozen=True)
class Window:
    start: int
    end: int

    def __post_init__(self):
        if not (0 < self.start < self.end <= self.start + 3600):
            raise ValueError("expected a UTC Unix-second window of at most 3600 seconds")

    def current(self, now):
        if not self.start + 1 <= now < self.end:
            raise Rejected(403)
        return Window(self.start, int(now))

    def intersect(self, params, parse, scale=1, history=0):
        start = parse(params["start"]) if params.get("start") else self.start * scale
        end = parse(params["end"]) if params.get("end") else self.end * scale
        start = max(start, (self.start + history) * scale)
        end = min(end, self.end * scale)
        if start > end:
            raise Rejected(400)
        return start, end


def decimal(value):
    if not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,9})?", str(value)):
        raise Rejected()
    return Decimal(str(value))


def timestamp(value):
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value):
        try:
            return decimal(f'{datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp():.6f}')
        except (ValueError, OverflowError):
            raise Rejected() from None
    return decimal(value)


def unsigned(value):
    if not re.fullmatch(r"[0-9]{1,20}", str(value)):
        raise Rejected()
    return int(value)


def log_time(value):
    if re.fullmatch(r"[0-9]{17,20}", value):
        return unsigned(value)
    return int(timestamp(value) * NS)


def limit(value, default, maximum):
    count = unsigned(value) if value is not None else default
    if count == 0:
        raise Rejected()
    return min(count, maximum)


def permitted(params, *keys):
    if set(params) - set(keys):
        raise Rejected()


def selector(text, values):
    """Parse only equality matchers over projected fields and known values."""
    result = {}
    if text.strip():
        for item in text.split(","):
            match = re.fullmatch(r'\s*([A-Za-z_][A-Za-z_0-9]*)\s*=\s*"([A-Za-z0-9_.+\-]+)"\s*', item)
            if not match:
                raise Rejected()
            key, value = match.groups()
            if key in result or value not in values.get(key, ()):
                raise Rejected(403)
            result[key] = value
    result[LANE_LABEL] = LANE
    return "{" + ",".join(f"{key}={json.dumps(value)}" for key, value in sorted(result.items())) + "}"


def metric_selector(name, matchers):
    scope = selector(matchers, LABEL_VALUES)
    # These allowlists also apply before an aggregation can hide the source series labels.
    label, values = ("service_name", CHECKOUT_SOURCES) if name.startswith("srebench_checkout_") else ("container", SERVICES)
    return f"{name}{scope[:-1]},{label}=~{json.dumps('|'.join(sorted(values)))}}}"


def prom_expression(text, depth=0):
    """Rebuild a positive grammar. Return the largest vector range in seconds."""
    text = text.strip()
    if depth > 8 or len(text) > 512:
        raise Rejected()
    nesting = 0
    quoted = False
    division = None
    for index, character in enumerate(text):
        if character == '"':
            quoted = not quoted
        if quoted:
            continue
        if character in "({[":
            nesting += 1
        elif character in ")}]":
            nesting -= 1
        elif character == "/" and nesting == 0:
            division = index
    if division is not None:
        left, left_range = prom_expression(text[:division], depth + 1)
        right, right_range = prom_expression(text[division + 1:], depth + 1)
        return f"({left}) / ({right})", max(left_range, right_range)
    match = re.fullmatch(r"([a-z_][a-z_0-9]*)(?:\{([^{}]*)\})?", text)
    if match and match[1] in METRICS:
        return metric_selector(match[1], match[2] or ""), 0
    match = re.fullmatch(r"(rate|increase)\s*\(\s*(.+?)\s*\[([1-9][0-9]{0,2})([sm])\]\s*\)", text)
    if match:
        metric = re.fullmatch(r"([a-z_][a-z_0-9]*)(?:\{([^{}]*)\})?", match[2])
        seconds = int(match[3]) * (60 if match[4] == "m" else 1)
        if not metric or metric[1] not in METRICS or not 15 <= seconds <= 300:
            raise Rejected()
        scoped = metric_selector(metric[1], metric[2] or "")
        return f"{match[1]}({scoped}[{seconds}s])", seconds
    match = re.fullmatch(r"(sum|avg|min|max|count)(?:\s+by\s*\(([^()]*)\))?\s*\((.+)\)", text)
    if match:
        group = ""
        if match[2] is not None:
            labels = [name.strip() for name in match[2].split(",")]
            if len(labels) != len(set(labels)) or set(labels) - LABEL_VALUES.keys():
                raise Rejected()
            group = f" by ({','.join(labels)})"
        inner, seconds = prom_expression(match[3], depth + 1)
        return f"{match[1]}{group} ({inner})", seconds
    match = re.fullmatch(r"histogram_quantile\s*\(\s*(0\.[0-9]{1,4})\s*,\s*(.+)\)", text)
    if match:
        inner, seconds = prom_expression(match[2], depth + 1)
        return f"histogram_quantile({match[1]}, {inner})", seconds
    if text.startswith("(") and text.endswith(")"):
        return prom_expression(text[1:-1], depth + 1)
    raise Rejected()


def projected_labels(labels, fields):
    return {key: value for key, value in labels.items()
            if isinstance(value, str) and value in fields.get(key, ())}


def metric_result(raw, shape, start, end):
    if raw.get("status") != "success" or raw["data"]["resultType"] != shape:
        raise Rejected(502)
    series = []
    field = "value" if shape == "vector" else "values"
    for item in raw["data"]["result"][:100]:
        original = item["metric"]
        labels = projected_labels(original, {**LABEL_VALUES, "__name__": METRICS})
        if LANE_LABEL in original and labels.get(LANE_LABEL) != LANE:
            raise Rejected(502)
        values = [item[field]] if shape == "vector" else item[field][:241]
        samples = [[float(decimal(when)), value] for when, value in values
                   if start <= decimal(when) <= end and SAFE_NUMBER.fullmatch(value)]
        if samples:
            # Do not silently present two distinguishable series under the same public labels.
            if any(previous["metric"] == labels for previous in series):
                raise Rejected(422)
            series.append({"metric": labels, field: samples[0] if shape == "vector" else samples})
    return success(series, shape)


def success(data, shape=None):
    if shape:
        data = {"resultType": shape, "result": data}
    return {"status": "success", "data": data}


def log_selector(text):
    match = re.fullmatch(r'\{([^{}]*)\}\s*(?:(\|=|!=)\s*"([A-Za-z0-9 _.-]{1,64})")?', text.strip())
    if not match:
        raise Rejected()
    scope = selector(match[1], {LANE_LABEL: {LANE}, "service_name": SERVICES})
    if "service_name=" not in scope:
        allowed = json.dumps("|".join(sorted(SERVICES)))
        scope = f"{scope[:-1]},service_name=~{allowed}}}"
    return scope, match[2], match[3]


def log_result(raw, start, end, operator, search):
    if raw.get("status") != "success" or raw["data"]["resultType"] != "streams":
        raise Rejected(502)
    entries = []
    for item in raw["data"]["result"]:
        original = item["stream"]
        if original.get(LANE_LABEL) != LANE or original.get("service_name") not in SERVICES:
            continue
        labels = {LANE_LABEL: LANE, "service_name": original["service_name"]}
        samples = []
        for when, body, *metadata in item["values"]:
            if not start <= unsigned(when) <= end:
                continue
            labels_for_line = metadata[0] if metadata else original
            severity = labels_for_line.get("severity_text", labels_for_line.get("detected_level", ""))
            level = severity.upper() if isinstance(severity, str) else ""
            message = log_message(body)
            if level in SEVERITIES:
                message = f"severity={level} {message}"
            if operator and (search in message) != (operator == "|="):
                continue
            samples.append([when, message])
        if samples:
            entries.append({"stream": labels, "values": samples})
    return success(entries, "streams")


def log_message(body):
    if isinstance(body, str) and body.lstrip().startswith(("{", "[")):
        try:
            record = json.loads(body)
        except (ValueError, RecursionError):
            return "structured log"
        body = record.get("message", record.get("msg")) if isinstance(record, dict) else None
    return scrub(body) or "application log"


def normalized_id(value, width):
    if re.fullmatch(rf"[0-9a-fA-F]{{{width * 2}}}", value):
        return value.lower()
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(decoded) == width and base64.b64encode(decoded).decode() == value:
        return decoded.hex()
    return None


def trace_attributes(resource):
    attributes = resource.get("attributes", [])
    result = {}
    for attribute in attributes:
        key = attribute["key"]
        if key in {"srebench.lane", "service.name"}:
            if key in result:
                raise Rejected(404)
            result[key] = attribute.get("value", {}).get("stringValue")
    if result.get("srebench.lane") != LANE or result.get("service.name") not in TRACE_RESOURCE_SERVICES:
        raise Rejected(404)
    return result


def trace_alias(key, domain, identifier, width):
    return hmac.digest(key, f"{domain}:{identifier}".encode("ascii"), "sha256").hex()[:width]


def span_fields(attributes):
    projected = {}
    for entry in attributes:
        key = entry["key"]
        if key not in PUBLIC_SPAN_FIELDS or key in projected:
            continue
        value = entry.get("value", {})
        if text := scrub(value.get("stringValue")):
            projected[key] = {"stringValue": text}
        elif re.fullmatch(r"[0-9]{1,3}", str(value.get("intValue", ""))):
            projected[key] = {"intValue": str(value["intValue"])}
    return [{"key": key, "value": value} for key, value in projected.items()]


def trace_result(raw, trace_id, window, alias_key):
    batches = raw.get("batches", raw.get("resourceSpans", []))
    public_id = trace_alias(alias_key, "trace", trace_id, 32)
    projected = []
    span_ids = set()
    seen = []
    for batch in batches:
        attributes = trace_attributes(batch["resource"])
        service = attributes["service.name"]
        resource = {"attributes": [{"key": key, "value": {"stringValue": value}}
                                    for key, value in attributes.items()]}
        spans = []
        for scope in batch["scopeSpans"]:
            for span in scope["spans"]:
                first = unsigned(span["startTimeUnixNano"])
                last = unsigned(span["endTimeUnixNano"])
                if not window.start * NS <= first <= last <= window.end * NS:
                    raise Rejected(404)
                span_id = normalized_id(span["spanId"], 8)
                if (not span_id or span_id in span_ids or len(span_ids) >= 500
                        or normalized_id(span["traceId"], 16) != trace_id):
                    raise Rejected(404)
                span_ids.add(span_id)
                original_status = span.get("status", {})
                status = original_status.get("code")
                status = status if status in (0, 1, 2, "STATUS_CODE_UNSET", "STATUS_CODE_OK", "STATUS_CODE_ERROR") else 0
                projected_span = {
                    "traceId": public_id, "spanId": trace_alias(alias_key, trace_id, span_id, 16),
                    "name": service,
                    "startTimeUnixNano": str(first), "endTimeUnixNano": str(last), "status": {"code": status},
                }
                # A flag evaluation can put its key or value in any free-text field.
                if service != "flagd":
                    projected_span["name"] = scrub(span.get("name")) or service
                    if message := scrub(original_status.get("message")):
                        projected_span["status"]["message"] = message
                    if fields := span_fields(span.get("attributes", [])):
                        projected_span["attributes"] = fields
                    events = []
                    for event in span.get("events", [])[:16]:
                        if event.get("name") != "exception":
                            continue
                        when = unsigned(event["timeUnixNano"])
                        if first <= when <= last:
                            events.append({"name": "exception", "timeUnixNano": str(when),
                                           "attributes": span_fields(event.get("attributes", []))})
                    if events:
                        projected_span["events"] = events
                spans.append(projected_span)
                seen.append((first, last, projected_span, span.get("parentSpanId", ""), service))
        if spans:
            projected.append({"resource": resource, "scopeSpans": [{"spans": spans}]})
    if not seen:
        raise Rejected(404)
    for _, _, span, parent, _ in seen:
        parent_id = normalized_id(parent, 8) if parent else None
        if parent_id in span_ids:
            span["parentSpanId"] = trace_alias(alias_key, trace_id, parent_id, 16)
    first, _, root, _, service = min(seen, key=lambda record: record[0])
    duration = max(last for _, last, _, _, _ in seen) - first
    summary = {"traceID": public_id, "rootServiceName": service, "rootTraceName": root["name"],
               "startTimeUnixNano": str(first), "durationMs": duration // 1_000_000, "spanCount": len(seen)}
    return {"batches": projected}, summary
