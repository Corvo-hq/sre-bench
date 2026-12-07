"""Small OTLP JSON helpers for synthetic measurement producers."""

import json
import urllib.request
from bisect import bisect_left


def attributes(**values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def post(signal, payload, endpoint="http://otel-collector:4318"):
    request = urllib.request.Request(
        f"{endpoint}/v1/{signal}", json.dumps(payload).encode(),
        {"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        result = json.loads(response.read() or "{}")
    partial = result.get("partialSuccess", {})
    if any(int(value) for key, value in partial.items() if key.startswith("rejected")):
        raise RuntimeError(f"Collector rejected part of the {signal} payload")


def payload(service, metrics):
    return {"resourceMetrics": [{"resource": {"attributes": attributes(**{"service.name": service})},
                                 "scopeMetrics": [{"scope": {"name": "sre-bench"}, "metrics": metrics}]}]}


def point(run, started, now, **labels):
    return {"startTimeUnixNano": str(started), "timeUnixNano": str(now),
            "attributes": attributes(run_id=run, **labels)}


def counter(name, data_points):
    return {"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True,
                                  "dataPoints": data_points}}


def histogram(name, template, durations, bounds):
    buckets = [0] * (len(bounds) + 1)
    for duration in durations:
        buckets[bisect_left(bounds, duration)] += 1
    return histogram_totals(name, template, buckets, sum(durations), bounds)


def histogram_totals(name, template, buckets, total, bounds):
    return {"name": name, "unit": "s", "histogram": {
        "aggregationTemporality": 2,
        "dataPoints": [dict(template, count=str(sum(buckets)), sum=total,
                            explicitBounds=bounds, bucketCounts=[str(count) for count in buckets])],
    }}
