#!/usr/bin/env python3
"""Measure order completion and payment integrity against the pinned lane."""

import argparse
import json
import math
import os
import sys
import subprocess
import time
import uuid

import yaml

from render import LANES, LOCUST_IMAGE, ROOT, config_map, config_volume, mount
from render import network_policy, pin_documents, resource
from otlp import histogram, payload, point

def kube(*args, input_text=None):
    return subprocess.run(
        ["kubectl", "--context", os.environ["SRE_BENCH_CONTEXT"], *args], input=input_text,
        check=True, text=True, stdout=subprocess.PIPE,
    ).stdout


def apply(*docs):
    kube("apply", "-f", "-", input_text=yaml.safe_dump_all(pin_documents(docs)))


def sql(namespace, query):
    return kube("-n", namespace, "exec", "-i", "deploy/astronomy-db", "--",
                "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                "-d", "astronomy_db", input_text=query)


def quantile(values, fraction):
    return round(sorted(values)[math.ceil(len(values) * fraction) - 1], 3) if values else None


def payment_receipt_counts(namespace, rows):
    trace_ids = sorted({row["trace_id"] for row in rows})
    # Keep verification bounded by this run, even after many runs on the same PVC.
    query = '''
import json
import sqlite3
import sys

with sqlite3.connect("file:/data/payment.sqlite3?mode=ro", uri=True) as db:
    query = "SELECT COUNT(*) FROM payments WHERE trace_id = ?"
    counts = {trace_id: db.execute(query, (trace_id,)).fetchone()[0]
              for trace_id in json.load(sys.stdin)}
print(json.dumps(counts))
'''
    return json.loads(kube("-n", namespace, "exec", "-i", "deploy/payment-mock", "--",
                           "python", "-c", query, input_text=json.dumps(trace_ids)))


def generate_load(namespace, lane, address, seconds, run):
    job_name = f"baseline-{run.hex[:12]}"
    name = "baseline"
    apply(
        config_map(job_name, namespace, {"locustfile.py": (ROOT / "lane" / "locustfile.py").read_text(),
                                         "otlp.py": (ROOT / "otlp.py").read_text()}),
        network_policy(
            namespace, "locust-gateway", {"sre-bench-app": name}, [],
            [{"to": [{"ipBlock": {"cidr": address + "/32"}}], "ports": [{"port": 80}]}],
        ),
        resource(
            "batch/v1", "Job", job_name, namespace,
            spec={"backoffLimit": 0, "activeDeadlineSeconds": seconds + 180,
                  "ttlSecondsAfterFinished": 600,
                  "template": {
                      "metadata": {"labels": {"sre-bench-app": name}},
                      "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                               "volumes": [config_volume("locust", job_name)],
                               "containers": [{
                                   "name": "locust", "image": LOCUST_IMAGE,
                                   "command": ["locust"],
                                   "args": ["-f", "/bench/locustfile.py", "--headless",
                                            "--host", f"http://{address}", "-u", "5", "-r", "5",
                                            "-t", f"{seconds}s", "--stop-timeout", "10",
                                            "--exit-code-on-error", "0", "--only-summary"],
                                   "volumeMounts": [mount("locust", "/bench", readOnly=True)],
                                   "env": [{"name": key, "value": value} for key, value in {
                                       "BENCH_HOST": f"{lane}.sre-bench.test", "BENCH_RUN": str(run),
                                       "BENCH_SEED": "656", "COLUMNS": "120", "PYTHONPATH": "/bench",
                                   }.items()],
                                   "resources": {"requests": {"cpu": "150m", "memory": "96Mi"},
                                                 "limits": {"memory": "256Mi"}}}],
                               }}},
        ),
    )
    return job_name


def checkout_rows(namespace, job):
    logs = kube("-n", namespace, "logs", f"job/{job}")
    return [json.loads(line.split(" ", 1)[1]) for line in logs.splitlines()
            if line.startswith("K656_CHECKOUT ")]


def ledger_rows(namespace, successes):
    ids = [str(uuid.UUID(row["order_id"])) for row in successes]
    where = "WHERE o.order_id IN (" + ", ".join(f"'{value}'" for value in ids) + ")" if ids else "WHERE false"
    raw = sql(namespace, f"""
        SELECT COALESCE(json_object_agg(order_id, stats), '{{}}') FROM (
            SELECT o.order_id, json_build_object('recorded', extract(epoch FROM o.k656_recorded_at),
                'shipping', (SELECT count(*) FROM accounting.shipping s WHERE s.order_id=o.order_id),
                'items', (SELECT count(*) FROM accounting.orderitem i WHERE i.order_id=o.order_id)) AS stats
            FROM accounting."order" o {where}
        ) orders;
    """)
    return json.loads(raw)


def completed_delays(successes, ledger):
    return [max(0, data["recorded"] - row["started"]) for row in successes
            if (data := ledger.get(row["order_id"])) and data["shipping"] == 1 and data["items"] >= 1]


def export_ledger(namespace, run, started, rows):
    successes = [row for row in rows if row["order_id"]]
    ledger = ledger_rows(namespace, successes) if successes else {}
    delays = completed_delays(successes, ledger)
    metric = histogram("srebench.ledger.delay", point(run.hex, started, time.time_ns()),
                       delays, [1, 2, 5, 10, 20, 30, 60, 120])
    kube("-n", namespace, "exec", "-i", "deploy/quote", "--", "python", "-c",
         "import sys, urllib.request; urllib.request.urlopen(urllib.request.Request("
         "'http://otel-collector:4318/v1/metrics', sys.stdin.buffer.read(), "
         "{'Content-Type': 'application/json'}), timeout=5).close()",
         input_text=json.dumps(payload("ledger-probe", [metric])))


def run_baseline(lane, address, seconds):
    ns = f"sre-bench-{lane}"
    run = uuid.uuid4()
    for workload in ("kafka", "astronomy-db", "accounting", "checkout", "payment",
                     "payment-mock", "quote", "frontend-proxy", "otel-collector"):
        kube("-n", ns, "rollout", "status", f"deploy/{workload}", "--timeout=180s")
    sql(ns, 'ALTER TABLE accounting."order" ADD COLUMN IF NOT EXISTS '
            'k656_recorded_at timestamptz NOT NULL DEFAULT clock_timestamp();')
    job = generate_load(ns, lane, address, seconds, run)
    started = time.time_ns()
    try:
        kube("-n", ns, "wait", "--for=create", "pod", "-l", f"job-name={job}", "--timeout=30s")
        kube("-n", ns, "wait", "--for=condition=Ready", "pod", "-l", f"job-name={job}", "--timeout=180s")
        deadline = time.monotonic() + seconds + 40
        while time.monotonic() < deadline:
            try:
                export_ledger(ns, run, started, checkout_rows(ns, job))
            except subprocess.CalledProcessError as error:
                print(f"{lane}: ledger metric export failed: {error.returncode}", file=sys.stderr)
            time.sleep(min(15, max(0, deadline - time.monotonic())))
        kube("-n", ns, "wait", "--for=condition=complete", f"job/{job}", "--timeout=45s")
        rows = checkout_rows(ns, job)
        if not rows:
            raise RuntimeError(f"{lane}: Locust did not submit checkouts")
        return verify_orders(ns, lane, seconds, run, rows)
    finally:
        kube("-n", ns, "delete", "configmap", job, "--ignore-not-found")


def verify_orders(ns, lane, seconds, run, rows):
    successes = [row for row in rows if row["order_id"]]
    # UUID validation prevents untrusted HTTP values from becoming SQL fragments.
    ids = [str(uuid.UUID(row["order_id"])) for row in successes]
    ledger = ledger_rows(ns, successes)
    payment_counts = payment_receipt_counts(ns, rows)
    ledger_delays = completed_delays(successes, ledger)
    duplicate_orders = len(ids) - len(set(ids))
    checkout_rate = len(successes) / len(rows)
    checkout_p95 = quantile([row["latency_ms"] for row in successes], .95)
    ledger_p95 = quantile(ledger_delays, .95)
    missing = len(successes) - len(ledger_delays)
    payment_errors = sum(payment_counts[row["trace_id"]] != 1 for row in successes)
    paid_failed = sum(payment_counts[row["trace_id"]] for row in rows if not row["order_id"])
    report = {
        "lane": lane, "run": str(run), "seed": 656, "seconds": seconds,
        "attempts": len(rows), "checkout_success_rate": checkout_rate,
        "checkout_p95_ms": checkout_p95, "ledger_p95_seconds": ledger_p95,
        "ledger_missing_or_incomplete": missing, "duplicate_checkout_order_ids": duplicate_orders,
        "successful_checkouts_without_one_payment": payment_errors, "payments_for_failed_checkouts": paid_failed,
        "passed": bool(checkout_rate >= .99 and checkout_p95 is not None and checkout_p95 <= 750
                       and ledger_p95 is not None and ledger_p95 <= 30
                       and not any((missing, duplicate_orders, payment_errors, paid_failed))),
    }
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lane", choices=LANES, required=True)
    parser.add_argument("--seconds", type=int, default=600)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    address = kube("-n", "sre-bench-edge", "get", "gateway", "sre-bench",
                   "-o", "jsonpath={.status.addresses[0].value}")
    if not address:
        raise RuntimeError("The internal Gateway has no address")
    report = run_baseline(args.lane, address, args.seconds)
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
