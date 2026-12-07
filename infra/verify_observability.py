#!/usr/bin/env python3
"""Verify both telemetry paths and the network boundary with synthetic records only."""

import base64
import json
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from baseline import kube
from otlp import attributes, payload, point
from render import LANES, OBS

PARITY_SPAN_NAME = "baseline.parity"

HTTP = """import sys, urllib.request
request = urllib.request.Request(sys.argv[1], sys.argv[2].encode() if len(sys.argv) > 2 else None,
                                 {"Content-Type": "application/json", "Accept": "application/json"})
with urllib.request.urlopen(request, timeout=5) as response:
    print(response.read().decode())
"""
NETWORK = """import json, socket, sys
outcomes = {}
for endpoint, port in json.loads(sys.argv[1]):
    outcome = {"resolved": False, "connected": False}
    outcomes[endpoint] = outcome
    try:
        socket.getaddrinfo(endpoint, port, type=socket.SOCK_STREAM)
        outcome["resolved"] = True
        with socket.create_connection((endpoint, port), timeout=3):
            outcome["connected"] = True
    except OSError:
        pass
print(json.dumps(outcomes))
"""


def in_cluster(namespace, deployment, url, data=None):
    args = [url] if data is None else [url, json.dumps(data)]
    response = kube("-n", namespace, "exec", f"deploy/{deployment}", "--",
                    "python", "-c", HTTP, *args)
    return json.loads(response) if response.strip() else {}


def query_http(base, query=None):
    url = base if query is None else f"{base}?{urlencode(query)}"
    return in_cluster(OBS, "alert-receiver", url)


def emit(lane, probe, trace_id, stamp):
    ns = f"sre-bench-{lane}"
    service = {"service.name": "k656-parity", "srebench.lane": "probe-overridden"}
    attrs = attributes(**service)
    log_text = f"K656 telemetry parity {probe}"
    common = attributes(probe_id=probe, **{"error.type": "SyntheticParity", "email": "redact@example.invalid"})
    data = {
        "metrics": payload(service["service.name"], [{
            "name": "srebench.parity.count",
            "gauge": {"dataPoints": [dict(point(probe, stamp, stamp, probe_id=probe), asInt="100")]},
        }]),
        "logs": {"resourceLogs": [{"resource": {"attributes": attrs}, "scopeLogs": [{
            "scope": {"name": "sre-bench"}, "logRecords": [{
                "timeUnixNano": str(stamp), "observedTimeUnixNano": str(stamp),
                "body": {"stringValue": log_text}, "severityText": "ERROR", "severityNumber": 17,
                "traceId": trace_id, "spanId": "0000000000000656", "attributes": common,
            }],
        }]}]},
        "traces": {"resourceSpans": [{"resource": {"attributes": attrs}, "scopeSpans": [{
            "scope": {"name": "sre-bench"}, "spans": [{
                "traceId": trace_id, "spanId": "0000000000000656", "name": PARITY_SPAN_NAME,
                "kind": 1, "startTimeUnixNano": str(stamp - 1000000), "endTimeUnixNano": str(stamp),
                "status": {"code": 2}, "attributes": common,
            }],
        }]}]},
    }
    for signal, body in data.items():
        result = in_cluster(ns, "quote", f"http://otel-collector:4318/v1/{signal}", body)
        if result.get("partialSuccess"):
            raise RuntimeError(f"{lane}: Collector returned partial success for {signal}: {result}")


def clickhouse(query):
    pod = kube("-n", OBS, "get", "pods", "-l", "clickhouse.altinity.com/chi=signoz-clickhouse",
               "-o", "jsonpath={.items[0].metadata.name}").strip()
    return kube("-n", OBS, "exec", pod, "-c", "clickhouse", "--",
                "clickhouse-client", "--host", "127.0.0.1", "--query", query).strip()


def grafana(lane, other, probe, trace_id, stamp):
    prometheus = "http://prometheus:9090/api/v1/query"
    loki = "http://loki:3100/loki/api/v1/query_range"
    results = {}
    for scope in (lane, other):
        prom = query_http(prometheus, {"query": f'srebench_parity_count{{srebench_lane="{scope}",probe_id="{probe}"}}'})
        rows = prom["data"]["result"]
        logs = query_http(loki, {"query": f'{{srebench_lane="{scope}"}} |= "{probe}"',
                                "start": stamp - 5_000_000_000, "end": stamp + 5_000_000_000})
        entries = [value for stream in logs["data"]["result"] for value in stream["values"]]
        typed_logs = query_http(loki, {
            "query": f'{{srebench_lane="{scope}"}} |= "{probe}" | error_type="SyntheticParity"',
            "start": stamp - 5_000_000_000, "end": stamp + 5_000_000_000,
        })
        results[scope] = {"values": [float(row["value"][1]) for row in rows],
                          "logs": len(entries), "errorType": bool(typed_logs["data"]["result"]),
                          "redacted": "redact@example.invalid" not in json.dumps(entries)}
    result = query_http(f"http://tempo:3200/api/traces/{trace_id}")
    trace = json.dumps(result)
    tempo = {"trace_id": trace_id in trace or base64.b64encode(bytes.fromhex(trace_id)).decode() in trace,
             "errorType": "SyntheticParity" in trace, "lane": lane in trace,
             "redacted": "redact@example.invalid" not in trace}
    return {"by_lane": results, "trace": tempo}


def signoz(lane, other, probe, trace_id, stamp):
    timestamp_ms = stamp // 1_000_000
    metric = f"""
        SELECT value, unix_milli FROM signoz_metrics.distributed_samples_v4
        WHERE metric_name = 'srebench.parity.count'
          AND unix_milli BETWEEN {timestamp_ms - 5000} AND {timestamp_ms + 5000}
          AND fingerprint GLOBAL IN (
            SELECT fingerprint FROM signoz_metrics.distributed_time_series_v4
            WHERE metric_name = 'srebench.parity.count'
              AND (attrs['probe_id'] = '{probe}' OR JSONExtractString(labels, 'probe_id') = '{probe}')
              AND (resource_attrs['srebench.lane'] = '{{scope}}' OR
                   JSONExtractString(labels, 'srebench.lane') = '{{scope}}')
          )
        FORMAT JSONEachRow
    """
    results = {}
    for scope in (lane, other):
        samples = [json.loads(row) for row in clickhouse(metric.format(scope=scope)).splitlines()]
        logs = clickhouse(f"""
            SELECT trace_id, attributes_string['error.type'] AS error_type,
                attributes_string['email'] = '' AS redacted
            FROM signoz_logs.distributed_logs_v2
            WHERE timestamp BETWEEN {stamp - 5_000_000_000} AND {stamp + 5_000_000_000}
              AND trace_id = '{trace_id}' AND resources_string['srebench.lane'] = '{scope}'
              AND attributes_string['probe_id'] = '{probe}'
            FORMAT JSONEachRow
        """)
        traces = clickhouse(f"""
            SELECT trace_id, attributes_string['error.type'] AS error_type,
                toUnixTimestamp64Nano(timestamp) AS start_ns, has_error,
                attributes_string['email'] = '' AS redacted
            FROM signoz_traces.distributed_signoz_index_v3
            WHERE trace_id = '{trace_id}' AND resources_string['srebench.lane'] = '{scope}'
              AND name = '{PARITY_SPAN_NAME}'
            FORMAT JSONEachRow
        """)
        results[scope] = {"samples": samples, "logs": [json.loads(row) for row in logs.splitlines()],
                          "traces": [json.loads(row) for row in traces.splitlines()]}
    return results


def parity(lane, check):
    grafana_results = check["grafana"]["by_lane"]
    signoz_results = check["signoz"]
    matching = grafana_results[lane]
    other = next(scope for scope in LANES if scope != lane)
    signoz_lane = signoz_results[lane]
    if len(matching["values"]) != 1 or any(len(signoz_lane[k]) != 1 for k in ("samples", "logs", "traces")):
        return False
    sample = signoz_lane["samples"][0]["value"]
    matching_values = sample == 100 and abs(matching["values"][0] - sample) <= 1
    matching_logs = matching["logs"] == 1 and matching["errorType"] and matching["redacted"]
    records = signoz_lane["logs"] + signoz_lane["traces"]
    signoz_records = all(
        row["trace_id"] == check["trace_id"] and row["error_type"] == "SyntheticParity" and row["redacted"]
        for row in records
    )
    no_cross_lane = not (grafana_results[other]["values"] or grafana_results[other]["logs"]
                         or any(signoz_results[other].values()))
    return (matching_values and matching_logs and all(check["grafana"]["trace"].values())
            and signoz_records and signoz_lane["traces"][0]["has_error"] and no_cross_lane)


def isolation(lane, other):
    local = [("kafka", 9092), ("valkey-cart", 6379), ("otel-collector", 4318)]
    foreign = [(f"{name}.sre-bench-{other}.svc.cluster.local", port) for name, port in [*local, ("astronomy-db", 5432)]]
    forbidden = foreign + [("astronomy-db", 5432), (f"prometheus.{OBS}.svc.cluster.local", 9090),
                           (f"signoz-otel-collector.{OBS}.svc.cluster.local", 4317)]
    results = json.loads(kube("-n", f"sre-bench-{lane}", "exec", "deploy/quote", "--", "python",
                              "-c", NETWORK, json.dumps(local + forbidden)))
    passed = (all(result["resolved"] for result in results.values())
              and all(results[name]["connected"] for name, _ in local)
              and not any(results[name]["connected"] for name, _ in forbidden))
    return {"connections": results, "passed": passed}


def webhook(probe):
    now = datetime.now(timezone.utc)
    alert = {"labels": {"alertname": "K656WebhookProbe", "srebench_lane": LANES[0], "probe_id": probe},
             "annotations": {"summary": "Synthetic delivery verification"},
             "startsAt": now.isoformat(), "endsAt": (now + timedelta(minutes=2)).isoformat()}
    in_cluster(OBS, "alert-receiver", "http://alertmanager:9093/api/v2/alerts", [alert])
    return probe


def received(probe):
    logs = kube("-n", OBS, "logs", "deploy/alert-receiver", "--since=3m")
    for line in logs.splitlines():
        if line.startswith("{"):
            delivery = json.loads(line)
            if any(alert["labels"].get("probe_id") == probe for alert in delivery["payload"]["alerts"]):
                return bool(delivery["received_at"])
    return False


def main():
    checks = {}
    kube("-n", OBS, "exec", "deploy/prometheus", "--", "promtool", "check", "rules", "/config/rules.yaml")
    stamp = time.time_ns()
    for lane in LANES:
        probe = uuid.uuid4().hex
        trace_id = uuid.uuid4().hex
        emit(lane, probe, trace_id, stamp)
        checks[lane] = {"probe": probe, "trace_id": trace_id}
    alert = webhook(uuid.uuid4().hex)
    for lane, other in (LANES, LANES[::-1]):
        checks[lane]["isolation"] = isolation(lane, other)
    for lane, other in (LANES, LANES[::-1]):
        check = checks[lane]
        for attempt in range(3):
            try:
                check["grafana"] = grafana(lane, other, check["probe"], check["trace_id"], stamp)
                check["signoz"] = signoz(lane, other, check["probe"], check["trace_id"], stamp)
            except subprocess.CalledProcessError:
                if attempt == 2:
                    raise
            else:
                if parity(lane, check):
                    break
            if attempt < 2:
                time.sleep(5)
    webhook_received = received(alert)
    for _ in range(4):
        if webhook_received:
            break
        time.sleep(5)
        webhook_received = received(alert)
    report = {"timestamp_ns": stamp, "lanes": checks, "rules_valid": True, "webhook_received": webhook_received}
    report["passed"] = report["webhook_received"] and all(
        check["isolation"]["passed"] and parity(lane, check)
        for lane, check in checks.items()
    )
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
