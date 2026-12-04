"""Publish read-only ledger joins and lane-scoped kernel observations."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import time
from uuid import UUID

from injector.control import KubeConfigMaps, Lane

from .postgres_lock import waiting

LEDGER = "sre-bench-ledger-evidence"
COUNTER = "container_cpu_cfs_throttled_periods_total"
INTERVAL = 5


def cmd(client, lane, *args, sql=None):
    result = subprocess.run([*client.command, "--namespace", lane.namespace, *args],
                            input=sql, check=True, text=True, capture_output=True, timeout=18)
    return result.stdout


def samples(client, lane, since="60s"):
    stdout = cmd(client, lane, "logs", "deployment/sre-bench-publisher", "--since=" + since)
    windows = defaultdict(list)
    for line in stdout.splitlines():
        if line.startswith("CHECKOUT "):
            row = json.loads(line[9:])
            windows[row["window"]].append(row)
    return windows


def declined_payments(client, lane):
    try:
        stdout = cmd(client, lane, "logs", "deployment/sre-bench-payment-proxy", "--since=90s")
    except subprocess.CalledProcessError:
        return set()
    return {json.loads(line[14:])["trace"] for line in stdout.splitlines() if line.startswith("PAYMENT_LIMIT ")}


def dependency_signals(client, lane):
    signals = defaultdict(set)
    resets = defaultdict(set)
    for workload, markers in (
        ("sre-bench-shipping-proxy", {"TRANSPORT": "shipping.connection_rejected"}),
        ("sre-bench-quote-proxy", {"CARRIER_LATENCY": "quote.carrier_tail", "QUOTE_RESET": "quote.hop_resets",
                                  "QUOTE_ORIGIN_PRESSURE": "quote.aligned_expiry_origin_pressure"}),
    ):
        try:
            logs = cmd(client, lane, "logs", f"deployment/{workload}", "--since=90s")
        except subprocess.CalledProcessError:
            continue
        for line in logs.splitlines():
            marker, _, payload = line.partition(" ")
            if marker in markers:
                event = json.loads(payload)
                start = int(event["time"]) // 15 * 15
                signals[start].add(markers[marker])
                if marker == "QUOTE_RESET":
                    resets[start].add(event["trace"])
    for workload, marker, signal in (
        ("checkout", "PAYMENT_DEADLINE ", "checkout.payment_deadline"),
        ("shipping", "SHIPPING_QUOTE_RETRY ", "shipping.retry_amplification"),
    ):
        logs = cmd(client, lane, "logs", f"deployment/{workload}", "--since=90s")
        for line in logs.splitlines():
            if line.startswith(marker):
                _, trace, stamp = line.split()
                start = int(stamp) // 15 * 15
                if workload == "checkout" or trace in resets[start]:
                    signals[start].add(signal)
    return signals


def ledger(client, lane, rows):
    ids = sorted({str(UUID(row["order"])) for row in rows if row["order"]})
    if not ids:
        return {}
    filters = ", ".join(f"'{uid}'" for uid in ids)
    return json.loads(cmd(client, lane, "exec", "-i", "deploy/astronomy-db", "--",
        "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "astronomy_db", sql=f"""
        SELECT COALESCE(json_object_agg(order_id, stats), '{{}}') FROM (
            SELECT o.order_id, json_build_object(
                'recorded', extract(epoch FROM o.k656_recorded_at),
                'shipping', (SELECT count(*) FROM accounting.shipping s WHERE s.order_id=o.order_id),
                'items', (SELECT count(*) FROM accounting.orderitem i WHERE i.order_id=o.order_id)
            ) AS stats
            FROM accounting."order" o WHERE o.order_id IN ({filters})
        ) AS orders;
        """))


def cpu_counters(client, lane):
    nodes = cmd(client, lane, "get", "pods", "-l",
                "app.kubernetes.io/name=product-catalog", "-o", "jsonpath={.items[*].spec.nodeName}")
    series = {}
    for node in set(nodes.split()):
        if not node.startswith("gke-sre-bench-k656-"):
            raise ValueError("Catalog scheduled outside K656")
        metrics = cmd(client, lane, "get", "--raw", f"/api/v1/nodes/{node}/proxy/metrics/cadvisor")
        for line in metrics.splitlines():
            if line.startswith(COUNTER + "{") and f'namespace="{lane.namespace}"' in line and (
                'container="product-catalog"' in line
            ):
                name, _, values = line.rpartition("} ")
                if name:
                    series[name] = float(values.split()[0])
    return series


class Evidence:
    def __init__(self, client, lane):
        self.client = client
        self.lane = lane
        self.cpu = {}
        self.signals = defaultdict(set)

    def publish(self):
        now = time.time()
        bucket = int(now) // 15 * 15
        try:
            counters = cpu_counters(self.client, self.lane)
            if any(value > self.cpu.get(dimensions, value) for dimensions, value in counters.items()):
                self.signals[bucket].add("catalog.cpu_throttled")
            self.cpu = counters
        except (OSError, ValueError, subprocess.SubprocessError):
            self.cpu = {}
        if waiting(self.client, self.lane):
            self.signals[bucket].add("postgres.accounting_row_lock_wait")
        obj = self.client._get(self.lane, LEDGER)
        data = json.loads(obj.get("data", {}).get("evidence.json", "{}"))
        new = {key: value for key, value in data.items() if int(key) >= bucket - 150}
        reported = samples(self.client, self.lane)
        fresh = {start: rows for start, rows in reported.items()
                 if now >= start + 15 + 33 and "payment_failures" not in new.get(str(start), {})}
        if fresh:
            declined = declined_payments(self.client, self.lane)
            dependency = dependency_signals(self.client, self.lane)
            for start, samples_at_start in fresh.items():
                payment_failures = sum(row["trace"] in declined for row in samples_at_start)
                signals = dependency[start] | self.signals[start]
                if payment_failures:
                    signals.add("payment.mock_rate_limited")
                new[str(start)] = {"orders": ledger(self.client, self.lane, samples_at_start),
                                   "signals": sorted(signals), "payment_failures": payment_failures}
        for start in list(self.signals):
            if start < bucket - 150:
                del self.signals[start]
        if data != new:
            obj["data"]["evidence.json"] = json.dumps(new, separators=(",", ":"), sort_keys=True)
            self.client._call(self.lane, ["replace", "-f", "-", "-o", "json"], obj)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    args = parser.parse_args()
    bridge = Evidence(KubeConfigMaps(args.kubeconfig, args.context, writable=True), args.lane)
    while True:
        started = time.monotonic()
        try:
            bridge.publish()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"Ledger evidence unavailable: {type(error).__name__}", flush=True)
        time.sleep(max(0, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
