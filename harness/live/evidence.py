"""Publish read-only ledger joins and lane-scoped kernel observations."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import time
from uuid import UUID

from injector.control import KubeConfigMaps, Lane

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
                name, value, *_ = line.rsplit(maxsplit=2)
                series[name] = float(value)
    return series


class Evidence:
    def __init__(self, client, lane):
        self.client = client
        self.lane = lane
        self.cpu = {}
        self.signal_buckets = set()

    def publish(self):
        now = time.time()
        bucket = int(now) // 15 * 15
        try:
            counters = cpu_counters(self.client, self.lane)
            if any(value > self.cpu.get(dimensions, value) for dimensions, value in counters.items()):
                self.signal_buckets.add(bucket)
            self.cpu = counters
        except (OSError, ValueError, subprocess.SubprocessError):
            self.cpu = {}
        obj = self.client._get(self.lane, LEDGER)
        data = json.loads(obj.get("data", {}).get("evidence.json", "{}"))
        new = {key: value for key, value in data.items() if int(key) >= bucket - 150}
        reported = samples(self.client, self.lane)
        declined = declined_payments(self.client, self.lane)
        for start, samples_at_start in reported.items():
            key = str(start)
            if now >= start + 15 + 33 and "payment_failures" not in new.get(key, {}):
                payment_failures = sum(row["trace"] in declined for row in samples_at_start)
                signals = []
                if start in self.signal_buckets:
                    signals.append("catalog.cpu_throttled")
                if payment_failures:
                    signals.append("payment.mock_rate_limited")
                new[key] = {"orders": ledger(self.client, self.lane, samples_at_start),
                            "signals": signals, "payment_failures": payment_failures}
        self.signal_buckets = {start for start in self.signal_buckets if start >= bucket - 150}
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
