"""Publish read-only ledger joins and lane-scoped kernel observations."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
import time
from uuid import UUID

from injector.control import KubeConfigMaps, Lane

from .api import LEGACY_EVIDENCE, OBSERVER_EVIDENCE
from .observer import query
from .postgres_lock import waiting
from .receipts import read_receipts

COUNTER = "container_cpu_cfs_throttled_periods_total"
INTERVAL = 5
MAX_WINDOW_AGE = 120
EVIDENCE_LOG_LOOKBACK = f"--since={MAX_WINDOW_AGE + 30}s"

# The observer accepts both the old and current variant image protocols.
MARKER_CODES = {
    "K656_OBS_01": "PAYMENT_DEADLINE",
    "K656_OBS_02": "CHECKOUT_SHIPPING_POOL_WAIT",
    "K656_OBS_03": "CHECKOUT_KAFKA_QUEUE",
    "K656_OBS_04": "KAFKA_PRODUCER_THROTTLE",
    "K656_OBS_05": "SHIPPING_QUOTE_RETRY",
    "K656_OBS_06": "CATALOG_COMPRESSION_WAIT",
    "K656_OBS_07": "ACCOUNTING_POOL_WAIT",
    "K656_OBS_08": "CART_VERSION_MISSING",
    "K656_OBS_09": "CART_VERSION_EVICTIONS",
    "K656_OBS_10": "PAYMENT_HOP_DELAY",
    "K656_OBS_11": "CATALOG_CGROUP_CPU",
    "K656_OBS_12": "PAYMENT_LIMIT",
    "K656_OBS_13": "TRANSPORT",
    "K656_OBS_14": "SHIPPING_VERSION",
    "K656_OBS_15": "CARRIER_LATENCY",
    "K656_OBS_16": "QUOTE_RESET",
    "K656_OBS_17": "QUOTE_RETRY_ERROR",
    "K656_OBS_18": "QUOTE_ORIGIN_PRESSURE",
}


def cmd(client, lane, *args, sql=None):
    result = subprocess.run([*client.command, "--namespace", lane.namespace, *args],
                            input=sql, check=True, text=True, capture_output=True, timeout=18)
    return result.stdout


def checkout_samples(lines, *, allow_partial=False):
    windows = defaultdict(list)
    for line in lines:
        if line.startswith("CHECKOUT "):
            try:
                row = json.loads(line[9:])
            except json.JSONDecodeError:
                if not allow_partial:
                    raise
                continue
            windows[row["window"]].append(row)
    return windows


def samples(client, lane, since="60s"):
    stdout = cmd(client, lane, "logs", "deployment/sre-bench-publisher", "--since=" + since)
    return checkout_samples(stdout.splitlines())


class CheckoutLog:
    """Keep a local copy of probe rows as the kubelet rotates container logs."""

    def __init__(self, client, lane, directory):
        self.output = TemporaryFile(mode="w+t", encoding="utf-8", dir=directory)
        self.command = [*client.command, "--request-timeout=0", "--namespace", lane.namespace,
                        "logs", "deployment/sre-bench-publisher", "--follow", "--since=120s"]
        self.process = None

    def follow(self):
        if self.process is None or self.process.poll() is not None:
            if self.process is not None:
                self.output.write("\n")
                self.output.flush()
            self.process = subprocess.Popen(self.command, stdout=self.output, stderr=subprocess.DEVNULL)

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def windows(self):
        self.stop()
        self.output.seek(0)
        return merge_samples(checkout_samples(self.output, allow_partial=True))

    def close(self):
        try:
            self.stop()
        finally:
            self.output.close()


def merge_samples(*histories):
    windows = defaultdict(dict)
    for history in histories:
        for bucket, rows in history.items():
            for row in rows:
                # Reconnecting to the log can replay exact probe records.
                windows[bucket][(row["generation"], row["trace"], row["order"])] = row
    return {bucket: list(rows.values()) for bucket, rows in windows.items()}


def observation_line(line):
    marker, _, payload = line.partition(" ")
    return MARKER_CODES.get(marker, marker), payload


def proxy_events(workload, lines, markers):
    for line in lines.splitlines():
        marker, payload = observation_line(line)
        if marker in markers:
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                print(f"Malformed dependency event in {workload}: {marker}", flush=True)
                continue
            yield marker, event


def declined_payments(client, lane):
    workload = "sre-bench-payment-proxy"
    try:
        stdout = cmd(client, lane, "logs", f"deployment/{workload}", EVIDENCE_LOG_LOOKBACK)
    except subprocess.CalledProcessError:
        return set()
    return {event["trace"] for _, event in proxy_events(workload, stdout, {"PAYMENT_LIMIT"})}


def dependency_signals(client, lane):
    signals = defaultdict(set)
    resets = defaultdict(set)
    shipping_versions = defaultdict(set)
    proxy_markers = (
        ("sre-bench-shipping-proxy", {"TRANSPORT": "shipping.connection_rejected"}),
        ("sre-bench-quote-proxy", {"CARRIER_LATENCY": "quote.carrier_tail", "QUOTE_RESET": "quote.hop_resets",
                                  "QUOTE_RETRY_ERROR": "quote.retryable_error",
                                  "QUOTE_ORIGIN_PRESSURE": "quote.aligned_expiry_origin_pressure"}),
    )
    app_markers = (
        ("checkout", {"PAYMENT_DEADLINE": "checkout.payment_deadline",
                      "CHECKOUT_SHIPPING_POOL_WAIT": "checkout.shipping_pool_wait",
                      "CHECKOUT_KAFKA_QUEUE": "checkout.worker_queue",
                      "KAFKA_PRODUCER_THROTTLE": "kafka.producer_throttled"}),
        ("shipping", {"SHIPPING_QUOTE_RETRY": "shipping.retry_amplification"}),
        ("product-catalog", {"CATALOG_COMPRESSION_WAIT": "catalog.compression_contention"}),
        ("accounting", {"ACCOUNTING_POOL_WAIT": "accounting.pool_wait"}),
    )

    def logs(workload, *, proxy=False):
        container = () if proxy else ("-c", workload)
        try:
            return cmd(client, lane, "logs", f"deployment/{workload}", *container, EVIDENCE_LOG_LOOKBACK)
        except subprocess.CalledProcessError:
            if not proxy:
                raise
            return ""

    with ThreadPoolExecutor(max_workers=4) as pool:
        proxy_logs = {name: pool.submit(logs, name, proxy=True) for name in (
            "sre-bench-shipping-proxy", "sre-bench-quote-proxy", "sre-bench-svc-d-proxy",
        )}
        app_logs = {name: pool.submit(logs, name) for name in (
            *dict(app_markers), "cart",
        )}
    for workload, markers in proxy_markers:
        accepted = set(markers)
        if workload == "sre-bench-shipping-proxy":
            accepted.add("SHIPPING_VERSION")
        for marker, event in proxy_events(workload, proxy_logs[workload].result(), accepted):
            start = int(event["time"]) // 15 * 15
            if marker == "SHIPPING_VERSION":
                shipping_versions[start].add(event["version"])
            else:
                signals[start].add(markers[marker])
                if marker in {"QUOTE_RESET", "QUOTE_RETRY_ERROR"}:
                    resets[start].add(event["trace"])
    for start, versions in shipping_versions.items():
        if {"legacy", "variant"} <= versions:
            signals[start].add("shipping.mixed_backends")
    for workload, markers in app_markers:
        lines = app_logs[workload].result().splitlines()
        if workload == "product-catalog":
            for start in catalog_throttled_windows(lines):
                signals[start].add("catalog.cpu_throttled")
        for line in lines:
            marker, content = observation_line(line)
            if marker in markers:
                trace, stamp = content.split()
                start = int(stamp) // 15 * 15
                if workload != "shipping" or any(trace in resets[window] for window in (start, start - 15)):
                    signals[start].add(markers[marker])
    misses, evictions = set(), set()
    for line in app_logs["cart"].result().splitlines():
        marker, payload = observation_line(line)
        if marker == "CART_VERSION_MISSING":
            tenant, stamp = payload.split()
            misses.add((tenant, int(stamp) // 15 * 15))
        elif marker == "CART_VERSION_EVICTIONS":
            tenant, stamp, count = payload.split()
            if int(count) > 0:
                evictions.add((tenant, int(stamp) // 15 * 15))
    for tenant, start in misses:
        if {(tenant, start), (tenant, start - 15)} & evictions:
            signals[start].add("cart.version_key_evicted")
    for line in proxy_logs["sre-bench-svc-d-proxy"].result().splitlines():
        marker, payload = observation_line(line)
        if marker == "PAYMENT_HOP_DELAY":
            stamp, handler_ms, hop_ms = payload.split()
            if int(hop_ms) - int(handler_ms) >= 150:
                signals[int(stamp) // 15 * 15].add("payment.hop_rtt_tail")
    return signals


def ledger(client, lane, rows, *, observer=False):
    ids = sorted({str(UUID(row["order"])) for row in rows if row["order"]})
    if not ids:
        return {}
    filters = ", ".join(f"'{uid}'" for uid in ids)
    sql = f"""
        WITH requested AS (SELECT unnest(ARRAY[{filters}]::text[]) AS order_id),
        shipping_counts AS (
            SELECT s.order_id, count(*) AS total
            FROM accounting.shipping s JOIN requested r ON s.order_id = r.order_id
            GROUP BY s.order_id
        )
        SELECT COALESCE(json_object_agg(o.order_id, json_build_object(
            'recorded', extract(epoch FROM o.k656_recorded_at),
            'shipping', COALESCE(s.total, 0),
            'items', (SELECT count(*) FROM accounting.orderitem i WHERE i.order_id = o.order_id)
        )), '{{}}')
        FROM requested r JOIN accounting."order" o ON o.order_id = r.order_id
        LEFT JOIN shipping_counts s ON s.order_id = o.order_id;
    """
    if observer:
        return query(client, lane, "sql", sql)
    return json.loads(cmd(client, lane, "exec", "-i", "deploy/astronomy-db", "--",
        "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "astronomy_db", sql=sql))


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


def observer_lock_wait(client, lane):
    return query(client, lane, "sql", """SELECT to_json(EXISTS (
        SELECT FROM pg_stat_activity writer
        JOIN pg_stat_activity holder ON holder.pid = ANY(pg_blocking_pids(writer.pid))
        WHERE writer.datname=current_database() AND holder.datname=current_database()
          AND holder.application_name ~ '^k656-session-[0-9a-f]{32}$'
    ));""")


def throttled_windows(previous, current):
    """Attribute positive deltas only when both scrapes fall inside the same bucket."""
    windows = set()
    for pod, (stamp, value) in current.items():
        if pod in previous:
            prior_stamp, prior_value = previous[pod]
            bucket = stamp // 15_000 * 15
            if prior_stamp < stamp and prior_stamp // 15_000 * 15 == bucket and value > prior_value:
                windows.add(bucket)
    return windows


def catalog_cpu_frames(lines):
    for line in lines:
        marker, payload = observation_line(line)
        if marker != "CATALOG_CGROUP_CPU":
            continue
        try:
            series, stamp, limit, counter, *extra = payload.split()
            stamp, limit, counter = int(stamp), int(limit), int(counter)
            periods = int(extra[0]) if len(extra) == 1 else None
        except ValueError:
            continue
        if stamp > 0 and limit >= 0 and counter >= 0 and len(extra) <= 1 and (periods is None or periods >= 0):
            yield series, stamp, limit, counter, periods


def catalog_cpu_samples(lines):
    for series, stamp, limit, counter, _ in catalog_cpu_frames(lines):
        yield series, stamp, limit, counter


def catalog_cfs_windows(frames, start, end):
    """Seal paired counter deltas for each complete 15-second SLO window."""
    if start % 15 or end % 15 or start >= end:
        raise ValueError("Expected complete 15-second CFS windows")
    buckets = defaultdict(set)
    for frame in frames:
        series, stamp, limit, throttled, periods = frame
        if start * 1000 <= stamp < end * 1000 and limit > 0 and periods is not None:
            buckets[stamp // 15_000 * 15].add(frame)
    windows = []
    for bucket in range(start, end, 15):
        rows = sorted(buckets[bucket], key=lambda row: row[1])
        if (len(rows) < 2 or rows[-1][1] - rows[0][1] < 10_000
                or len({(row[0], row[2]) for row in rows}) != 1):
            raise ValueError(f"Missing or mixed Catalog CFS samples in window {bucket}")
        for left, right in zip(rows, rows[1:]):
            if right[1] <= left[1] or not 0 <= right[3] - left[3] <= right[4] - left[4]:
                raise ValueError(f"Invalid Catalog counter sequence in window {bucket}")
        series, first, quota, initial_throttled, initial_periods = rows[0]
        _, last, _, final_throttled, final_periods = rows[-1]
        if final_periods <= initial_periods:
            raise ValueError(f"No Catalog CFS periods in window {bucket}")
        windows.append(dict(start=bucket, series=series, quota_us=quota, first_ms=first, last_ms=last,
                            throttled=final_throttled - initial_throttled, periods=final_periods - initial_periods))
    if len({(row["series"], row["quota_us"]) for row in windows}) != 1:
        raise ValueError("Catalog cgroup or quota changed during the sealed observation")
    return windows


def catalog_throttled_windows(lines):
    previous = {}
    windows = set()
    for series, stamp, limit, counter in catalog_cpu_samples(lines):
        if limit == 0:
            continue
        key = (series, limit)
        current = {key: (stamp, counter)}
        windows.update(throttled_windows(previous, current))
        previous.update(current)
    return windows


class Evidence:
    def __init__(self, client, lane, observer=False):
        self.client = client
        self.lane = lane
        self.observer = observer
        self.cpu = {}
        self.signals = defaultdict(set)
        self.checkout = {}

    def publish(self):
        now = time.time()
        bucket = int(now) // 15 * 15
        with ThreadPoolExecutor(max_workers=4) as pool:
            cpu_result = (pool.submit(query, self.client, self.lane, "cpu") if self.observer
                          else pool.submit(cpu_counters, self.client, self.lane))
            lock_result = pool.submit(observer_lock_wait if self.observer else waiting, self.client, self.lane)
            report_result = pool.submit(samples, self.client, self.lane, since="150s")
            config_result = pool.submit(self.client._get, self.lane,
                                        OBSERVER_EVIDENCE if self.observer else LEGACY_EVIDENCE)
            # kubectl logs only reads the current file. Keep samples seen before they are eligible to join.
            self.checkout = {start: rows for start, rows in merge_samples(self.checkout, report_result.result()).items()
                             if now - MAX_WINDOW_AGE <= start <= bucket}
            obj = config_result.result()
            try:
                counters = cpu_result.result()
                if self.observer:
                    for start in throttled_windows(self.cpu, counters):
                        self.signals[start].add("catalog.cpu_throttled")
                elif any(value > self.cpu.get(dimensions, value) for dimensions, value in counters.items()):
                    self.signals[bucket].add("catalog.cpu_throttled")
                self.cpu = counters
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self.cpu = {}
            if lock_result.result():
                self.signals[bucket].add("postgres.accounting_row_lock_wait")
        data = json.loads(obj.get("data", {}).get("evidence.json", "{}"))
        new = {key: value for key, value in data.items() if int(key) >= bucket - 150}
        fresh = {start: rows for start, rows in self.checkout.items()
                 if start <= now - 48 and "receipts" not in new.get(str(start), {})}
        if fresh:
            rows = [row for samples_at_start in fresh.values() for row in samples_at_start]
            with ThreadPoolExecutor(max_workers=4) as pool:
                declines = pool.submit(declined_payments, self.client, self.lane)
                mechanisms = pool.submit(dependency_signals, self.client, self.lane)
                payments = pool.submit(read_receipts, self.client, self.lane, (row["trace"] for row in rows))
                orders = ledger(self.client, self.lane, rows, observer=self.observer)
                receipts = set(payments.result())
                declined = declines.result()
                dependency = mechanisms.result()
            for start, samples_at_start in fresh.items():
                payment_failures = sum(row["trace"] in declined for row in samples_at_start)
                signals = dependency[start] | self.signals[start]
                if payment_failures:
                    signals.add("payment.mock_rate_limited")
                new[str(start)] = {"orders": {row["order"]: orders[row["order"]] for row in samples_at_start
                                              if row["order"] in orders},
                                   "receipts": sorted({row["trace"] for row in samples_at_start
                                                       if row["trace"] in receipts}),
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
    parser.add_argument("--observer", action="store_true", help="Read ledger and CPU data using the lane observer")
    parser.add_argument("lane", type=Lane)
    args = parser.parse_args()
    bridge = Evidence(KubeConfigMaps(args.kubeconfig, args.context, writable=True), args.lane, args.observer)
    while True:
        started = time.monotonic()
        try:
            bridge.publish()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"Ledger evidence unavailable: {type(error).__name__}", flush=True)
        time.sleep(max(0, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
