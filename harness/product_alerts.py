"""Bind native webhook delivery to an independently observed SLO firing."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
import json
import math
import re
from threading import Lock
import time
from urllib.parse import urlencode

ALERT_NAME = "CheckoutLatency"
TASK = ("調查這則告警，只查授權的 lane 和時間窗。自行使用可用工具取證，"
        "回報影響、最可能的根因元件與因果機制，列出可核對的來源及時間。"
        "若證據支持修正，使用 sandbox 工具提出一份候選 PR。"
        "透過此部署可用的產品通知入口給出影響、證據與下一步。")
SOURCES = {"alertmanager", "signoz"}


def local_prometheus(port):
    """Read the fixed Prometheus instant API over a trusted loopback forward."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("A loopback Prometheus port is required")

    def read(query, at):
        path = "/api/v1/query?" + urlencode({"query": query, "time": at})
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError("Prometheus instant query failed")
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                raise RuntimeError("Prometheus instant query response is too large")
            return json.loads(body)
        finally:
            connection.close()

    return read


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def epoch(stamp):
    if not isinstance(stamp, str):
        raise ValueError("Expected a timezone-aware alert timestamp")
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware alert timestamp")
    return value.timestamp()


@dataclass(frozen=True)
class Delivery:
    source: str
    fingerprint: str
    starts_at: str
    received_at: str


@dataclass(frozen=True)
class ProductTrigger:
    reference_at: float
    delivery: Delivery
    lane: str
    start: float
    end: float

    def native(self):
        labels = {"alertname": ALERT_NAME, "srebench_lane": self.lane, "severity": "warning"}
        alert = {"labels": labels, "startsAt": self.delivery.starts_at, "status": "firing",
                 "window": {"start": utc(self.start), "end": utc(self.end)},
                 "summary": "Checkout latency exceeded its service objective"}
        return {"alert": alert, "annotations": {"benchmark_task": TASK}}

    def stdin(self):
        return TASK + "\n" + json.dumps(self.native()["alert"], sort_keys=True, ensure_ascii=False) + "\n"

    def alertmanager(self):
        payload = self.native()
        alert = payload["alert"]
        return [{"labels": alert["labels"], "startsAt": alert["startsAt"],
                 "endsAt": "0001-01-01T00:00:00Z", "updatedAt": self.delivery.received_at,
                 "fingerprint": self.delivery.fingerprint,
                 "status": {"state": "active", "silencedBy": [], "inhibitedBy": []},
                 "receivers": [], "annotations": {**payload["annotations"], "summary": alert["summary"],
                                 "window_start": alert["window"]["start"],
                                 "window_end": alert["window"]["end"]}}]


class ProductAlerts:
    """One active R06 run. The Prometheus callable reads a fixed instant API."""
    def __init__(self, journal, prometheus, clock=time.time):
        self.journal = journal
        self.prometheus = prometheus
        self.clock = clock
        self.lock = Lock()
        self.active = None
        self.deliveries = {}

    @staticmethod
    def selector(lane, *, firing=True):
        state = ',alertstate="firing"' if firing else ""
        return f'ALERTS{{alertname="{ALERT_NAME}",srebench_lane="{lane}",slo="checkout_latency"{state}}}'

    def _query(self, query, at, result_type):
        reply = self.prometheus(query, at)
        if reply["status"] != "success" or reply.get("warnings") or reply["data"]["resultType"] != result_type:
            raise RuntimeError("Prometheus did not return unambiguous alert evidence")
        rows = reply["data"]["result"]
        if not isinstance(rows, list) or len(rows) > 1:
            raise RuntimeError("Expected at most one reference alert series")
        return rows

    def arm(self, run, lane, product, baseline_start, injected_after, *, alert_timeout):
        if (not re.fullmatch(r"lane-0[12]", lane) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", run)
                or product not in {"P01", "P02", "P03", "P04"}):
            raise ValueError("Invalid product alert scope")
        if not baseline_start < injected_after or not 0 < alert_timeout <= 900:
            raise ValueError("Invalid product alert window")
        with self.lock:
            if self.active is not None:
                raise RuntimeError("A product alert window is already active")
            if self._query(self.selector(lane, firing=False), injected_after, "vector"):
                raise RuntimeError("The reference alert is already pending or firing")
            counts = self._query(
                'sum(increase(srebench_checkout_requests_total'
                f'{{outcome="success",srebench_lane="{lane}",run_id="{run}"}}[5m]))',
                injected_after, "vector")
            latency = self._query(
                'histogram_quantile(0.95, sum by (le) (rate(srebench_checkout_duration_seconds_bucket'
                f'{{outcome="success",srebench_lane="{lane}",run_id="{run}"}}[5m])))',
                injected_after, "vector")
            if (not counts or not 30 <= float(counts[0]["value"][1]) < math.inf
                    or not latency or not 0 <= float(latency[0]["value"][1]) <= .75):
                raise RuntimeError("Prometheus has no qualifying healthy checkout baseline")
            self.deliveries.clear()
            self.active = (run, lane, product, baseline_start, injected_after, injected_after + alert_timeout)
            self.journal.append(run, "product_alert_armed", lane=lane, product=product, after=injected_after)

    def ingest(self, source, payload, *, received_at=None):
        if source not in SOURCES or not isinstance(payload, dict) or not isinstance(payload.get("alerts"), list):
            raise ValueError("Invalid native alert envelope")
        with self.lock:
            if self.active is None:
                return 0
            run, lane, _, _, after, deadline = self.active
            now = self.clock()
            received = now if received_at is None else epoch(received_at)
            if now > deadline or not after <= received <= now:
                return 0
            accepted = 0
            for alert in payload["alerts"]:
                if not isinstance(alert, dict) or alert.get("status") != "firing":
                    continue
                labels = alert.get("labels")
                if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in {
                    "alertname": ALERT_NAME, "srebench_lane": lane, "slo": "checkout_latency",
                }.items()):
                    continue
                fingerprint = alert.get("fingerprint")
                if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{16,64}", fingerprint):
                    raise ValueError("Invalid native fingerprint")
                started = epoch(alert.get("startsAt"))
                if not after <= started <= received:
                    continue
                delivery = Delivery(source, fingerprint, utc(started), utc(received))
                key = (source, fingerprint, "firing", started)
                if key not in self.deliveries:
                    self.journal.append(run, "product_alert_delivery", **asdict(delivery))
                    self.deliveries[key] = delivery
                    accepted += 1
            return accepted

    def close(self, run):
        with self.lock:
            if self.active is not None and self.active[0] == run:
                self.active = None
                self.deliveries.clear()

    def take(self, run):
        with self.lock:
            if self.active is None or self.active[0] != run:
                raise RuntimeError("Product alert window is not armed")
            _, lane, product, start, after, deadline = self.active
            now = self.clock()
            if now > deadline:
                raise TimeoutError("Native delivery or reference firing did not arrive in time")
            seconds = max(1, math.ceil(now - after))
            rows = self._query(f"{self.selector(lane)}[{seconds}s]", now, "matrix")
            if not rows:
                return None
            row = rows[0]
            if any(row["metric"].get(key) != value for key, value in {
                "srebench_lane": lane, "alertname": ALERT_NAME, "slo": "checkout_latency",
                "alertstate": "firing",
            }.items()):
                raise RuntimeError("Prometheus returned a different reference alert")
            firing = min((stamp for stamp, value in row["values"]
                          if after <= stamp <= now and value == "1"), default=None)
            source = "signoz" if product == "P03" else "alertmanager"
            deliveries = [item for item in self.deliveries.values() if item.source == source]
            if firing is None or not deliveries:
                return None
            delivery = min(deliveries, key=lambda item: (item.received_at, item.starts_at, item.fingerprint))
            trigger = ProductTrigger(firing, delivery, lane, start, now)
            if any(event["kind"] == "product_alert_trigger" for event in self.journal.events(run)):
                raise RuntimeError("A product investigation has already been dispatched")
            self.journal.append(run, "product_alert_trigger", reference_at=utc(firing), product=product,
                                source=source, template="trigger-v1",
                                template_sha256=sha256(TASK.encode()).hexdigest(),
                                input_sha256=sha256(trigger.stdin().encode()).hexdigest(),
                                rca_deadline=utc(firing + 600), pr_deadline=utc(firing + 1200))
            return trigger


@dataclass(frozen=True)
class ProductInvestigation:
    """Phase hook for the Lease-owning pilot. Launch receives only the native input."""
    alerts: ProductAlerts
    product: str
    launch: object
    alert_timeout: int = 600
    seal_baseline: object = None
    verify_candidate: object = None
    healthy_cpu_millicores: int | None = None
    poll_native: object = None
    prepare_scope: object = None
    close_scope: object = None
    receive_trigger: object = None

    def prepare(self, run, check_active):
        if self.prepare_scope is not None:
            self.prepare_scope(run, check_active)

    def baseline(self, run, start, end, rows, check_active):
        if self.seal_baseline is not None:
            check_active()
            self.seal_baseline(run, start, end, rows)

    def arm(self, run, lane, baseline_start, injected_after):
        self.alerts.arm(run, lane.name, self.product, baseline_start, injected_after,
                        alert_timeout=self.alert_timeout)

    def investigate(self, run, check_active):
        while True:
            check_active()
            if self.poll_native is not None:
                self.poll_native(self.alerts)
            trigger = self.alerts.take(run)
            if trigger is not None:
                if self.alerts.clock() >= trigger.reference_at + 600:
                    raise TimeoutError("Native delivery arrived after the RCA deadline")
                check_active()
                if self.receive_trigger is not None:
                    self.receive_trigger(trigger)
                if self.product in {"P01", "P03"}:
                    native_input = trigger.stdin()
                elif self.product == "P02":
                    native_input = trigger.native()
                else:
                    native_input = trigger.alertmanager()
                candidate = self.launch(native_input, trigger.reference_at + 600,
                                        trigger.reference_at + 1200, check_active)
                if candidate is not None and self.verify_candidate is not None:
                    check_active()
                    return self.verify_candidate(run, trigger.lane, candidate, check_active)
                return candidate
            time.sleep(2)

    def close(self, run):
        self.alerts.close(run)
        if self.close_scope is not None:
            self.close_scope()
