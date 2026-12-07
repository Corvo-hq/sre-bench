"""Publish synthetic black-box measurements without access to fault state."""
from bisect import bisect_left
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from math import ceil
import json
from threading import BoundedSemaphore
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

if __package__:
    from infra.otlp import counter, histogram_totals, payload, point, post
    from .api import LANE, LEDGER, OBSERVATIONS, STATUS, read, resource, update
else:
    from api import LANE, LEDGER, OBSERVATIONS, STATUS, read, resource, update
    from otlp import counter, histogram_totals, payload, point, post

BUCKET = 15
EVIDENCE_WAIT_SECONDS = 90
# Leave one extra bucket for publication and the reader's polling interval.
OBSERVATION_PUBLICATION_GRACE = EVIDENCE_WAIT_SECONDS + BUCKET
SAMPLE_MINIMUM = 12
RETENTION = 240
CHECKOUT_BURSTS = {"checkout-burst": 6, "checkout-retry-burst": 3}
PRODUCTS = ("0PUK6V6EV0", "1YMWWN1N4O", "OLJCESPC7Z")
CARD = {"creditCardNumber": "4432801561520454", "creditCardCvv": 123,
        "creditCardExpirationYear": 2099, "creditCardExpirationMonth": 1}
ADDRESS = {"streetAddress": "1 Benchmark Way", "city": "Taipei", "state": "Taipei",
           "country": "TWN", "zipCode": "100"}
FRONTEND = "http://frontend-proxy:8080"
CHECKOUT_BOUNDS = (0.05, 0.1, 0.25, 0.5, 0.75, 1, 2, 5)
NANOSECONDS = 1_000_000_000


class CheckoutMetrics:
    def __init__(self):
        self.last_bucket = -1
        self.generation = None

    def observe(self, bucket, generation, orders):
        if bucket <= self.last_bucket:
            return
        if generation != self.generation:
            self.generation = generation
            self.started = bucket * NANOSECONDS
            self.buckets = [0] * (len(CHECKOUT_BOUNDS) + 1)
            self.error_count = 0
            self.duration_sum = 0
        for order in orders:
            if order["order"]:
                duration = order["latency"]
                self.buckets[bisect_left(CHECKOUT_BOUNDS, duration)] += 1
                self.duration_sum += duration
            else:
                self.error_count += 1
        self.last_bucket = bucket
        ended = (bucket + BUCKET) * NANOSECONDS
        success = point(generation, self.started, ended, outcome="success")
        error = point(generation, self.started, ended, outcome="error")
        metrics = [
            counter("srebench.checkout.requests", [
                dict(success, asInt=str(sum(self.buckets))), dict(error, asInt=str(self.error_count)),
            ]),
            histogram_totals("srebench.checkout.duration", success, self.buckets,
                             self.duration_sum, CHECKOUT_BOUNDS),
        ]
        try:
            post("metrics", payload("checkout-probe", metrics))
        except (OSError, ValueError, RuntimeError) as error:
            # A later cumulative sample includes these counts when export resumes.
            print(f"Checkout metric export deferred: {type(error).__name__}", flush=True)


def http(url, body=None, headers=None):
    headers = {"Content-Type": "application/json", **(headers or {})}
    started = time.monotonic()
    try:
        request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with urlopen(request, timeout=4) as response:
            data = response.read(8_000_001)
            if len(data) > 8_000_000:
                return 0, None, time.monotonic() - started
            return response.status, json.loads(data), time.monotonic() - started
    except HTTPError as error:
        error.close()
        return error.code, None, time.monotonic() - started
    except (OSError, ValueError):
        return 0, None, time.monotonic() - started


def checkout(generation, product):
    token = uuid4().hex
    user = f"k656-harness-{generation}-{token}"
    tenant = "6546560a" if int(token[-1], 16) % 2 == 0 else "6546560b"
    trace = tenant + generation[:8] + token[16:]
    status, _, _ = http(f"{FRONTEND}/api/cart", {"userId": user, "item": {"productId": product, "quantity": 1}})
    if status != 200:
        return {"trace": trace, "order": None, "status": status, "latency": 0, "stage": "cart"}
    started = time.time()
    dataset = 1 if tenant.endswith("a") else 2
    order_address = ADDRESS | {"streetAddress": f"{dataset} K656 Pilot Way {generation}"}
    status, body, latency = http(f"{FRONTEND}/api/checkout?currencyCode=USD", {
        "userId": user, "userCurrency": "USD", "address": order_address, "email": "shopper@example.invalid",
        "creditCard": CARD,
    }, {"traceparent": f"00-{trace}-0000000000000001-01"})
    order = None
    if status == 200:
        try:
            order = str(UUID(body["orderId"]))
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    return {"trace": trace, "order": order, "status": status, "latency": latency,
            "started": started, "stage": "checkout"}


def shipping(cache_slot=None, region_a=None, date_boundary=False):
    token = uuid4().hex
    if region_a is None:
        region_a = int(token[-1], 16) % 2 == 0
    suffix = token[8:] if cache_slot is None else f"6535{cache_slot:x}" + token[13:]
    trace = ("6546560a" if region_a else "6546560b") + suffix
    address = ADDRESS if region_a else {**ADDRESS, "city": "Seattle", "state": "WA",
                                       "country": "US", "zipCode": "98101"}
    headers = {"traceparent": f"00-{trace}-0000000000000001-01"}
    expected = None
    if date_boundary:
        start = datetime(2027, 1, 5, 19 if region_a else 2, 30, tzinfo=timezone.utc)
        offset = 480 if region_a else -480
        expected = (start.astimezone(timezone(timedelta(minutes=offset))).date() + timedelta(days=2)).isoformat()
        headers.update({"x-sre-bench-dispatch-epoch": str(int(start.timestamp())),
                        "x-sre-bench-dispatch-offset": str(offset)})
    status, value, latency = http("http://shipping:8080/get-quote", {
        "address": address, "items": [{"productId": PRODUCTS[0], "quantity": 1}],
    }, headers)
    if status != 200 or not isinstance(value, dict):
        return False, latency, None
    cost = value.get("cost_usd")
    if not (isinstance(cost, dict) and cost.get("currency_code") == "USD"
            and all(type(cost.get(key)) is int for key in ("units", "nanos"))):
        return False, latency, "shipping.mixed_schema_error" if "costUsd" in value else None
    if expected and value.get("expected_delivery_date") != expected:
        signal = "shipping.incorrect_delivery_date" if value.get("expected_delivery_date") else None
        return False, latency, signal
    return True, latency, None


def p95(values):
    values = sorted(values)
    return values[ceil(len(values) * 0.95) - 1] if values else None


def window(start, orders, quotes, payments, ledger, signals, payment_failures):
    measured, breached = set(), set()
    successes = [row for row in orders if row["order"]]
    checkout_p95 = p95([row["latency"] for row in successes])
    if len(orders) >= SAMPLE_MINIMUM:
        measured.add("checkout")
        if len(successes) / len(orders) < 0.99 or (checkout_p95 is not None and checkout_p95 > 0.75):
            breached.add("checkout")

    shipping_p95 = p95([latency for ok, latency, _ in quotes if ok])
    if len(quotes) >= SAMPLE_MINIMUM:
        measured.add("shipping")
        if sum(ok for ok, _, _ in quotes) / len(quotes) < 0.99 or (
            shipping_p95 is not None and shipping_p95 > 0.25
        ):
            breached.add("shipping")

    count = Counter(payments) if payments is not None else Counter()
    missing_payment = sum(count[row["trace"]] != 1 for row in successes)
    accidental_payment = sum(count[row["trace"]] != 0 for row in orders if not row["order"])
    if payments is not None and len(orders) >= SAMPLE_MINIMUM:
        measured.add("payment")
        payment_attempts = len(successes) + payment_failures
        if missing_payment or accidental_payment or (
            payment_attempts and len(successes) / payment_attempts < 0.99
        ):
            breached.add("payment")

    on_time = 0
    if ledger is not None and len(successes) >= SAMPLE_MINIMUM:
        measured.add("ledger")
        for row in successes:
            item = ledger.get(row["order"])
            if item and item["shipping"] == item["items"] == 1:
                elapsed = item["recorded"] - row["started"]
                on_time += -1 <= elapsed <= 30
        if on_time / len(successes) < 0.95:
            breached.add("ledger")

    shipping_signals = {signal for _, _, signal in quotes if signal}
    return {"lane": LANE, "start": start, "end": start + BUCKET, "signals": sorted(set(signals) | shipping_signals),
            "breached": sorted(breached), "measured": sorted(measured),
            "invariants_ok": not (missing_payment or accidental_payment or "ledger" in breached)
            and {"payment", "ledger"} <= measured,
            "counts": {"checkout": len(orders), "orders": len(successes), "shipping": len(quotes),
                       "checkout_p95_ms": round(checkout_p95 * 1000, 1) if checkout_p95 is not None else None,
                       "shipping_p95_ms": round(shipping_p95 * 1000, 1) if shipping_p95 is not None else None,
                       "ledger_on_time": on_time, "missing_payment": missing_payment,
                       "accidental_payment": accidental_payment, "payment_failures": payment_failures}}


def publish(bucket, generation, orders, quotes, offered, metrics):
    evidence = read(resource(LEDGER), "evidence.json", {}).get(str(bucket), {})
    if "receipts" not in evidence and time.time() < bucket + BUCKET + EVIDENCE_WAIT_SECONDS:
        return False
    value = window(bucket, orders, quotes, evidence.get("receipts"), evidence.get("orders"),
                   evidence.get("signals", []), evidence.get("payment_failures", 0))
    value["counts"].update(offered)
    value["generation"] = generation
    observed = resource(OBSERVATIONS)
    history = {row["start"]: row for row in read(observed, "windows.json", [])
               if row["start"] >= bucket - BUCKET * RETENTION}
    history[bucket] = value
    update(observed, "windows.json", [history[key] for key in sorted(history)])
    print("OBSERVATION " + json.dumps(value), flush=True)
    metrics.observe(bucket, generation, orders)
    return True


def main():
    generation = None
    traffic = "steady"
    work = {}
    logged = set()
    next_sample = time.monotonic()
    sample = 0
    publication = None
    retry_at = 0
    metrics = CheckoutMetrics()
    slots = BoundedSemaphore(96)
    with ThreadPoolExecutor(max_workers=24) as pool, ThreadPoolExecutor(max_workers=1) as publisher:
        def submit(task, *args):
            if not slots.acquire(blocking=False):
                return None
            future = pool.submit(task, *args)
            future.add_done_callback(lambda _future: slots.release())
            return future

        while True:
            monotonic = time.monotonic()
            if monotonic < next_sample:
                time.sleep(next_sample - monotonic)
                continue
            now = time.time()
            start = int(now) // BUCKET * BUCKET
            if start not in work:
                try:
                    status = read(resource(STATUS), "status.json") or {}
                    generation = status.get("generation", generation)
                    traffic = status.get("traffic", "steady")
                except (OSError, ValueError, KeyError, RuntimeError):
                    pass
                if generation is not None:
                    work[start] = (generation, [], [], {"checkout_offered": 0, "browse_offered": 0,
                                                        "load_dropped": 0})
            interval = 1 / 6 if traffic == "checkout-step" else 0.5
            # Recover from a scheduling pause without issuing a catch-up burst.
            next_sample = max(next_sample + interval, monotonic + interval / 2)
            regular_sample = traffic != "checkout-step" or sample % 3 == 0
            sample += 1
            if start in work:
                sample_generation, orders, quotes, offered = work[start]
                product_index = 0 if traffic == "checkout-step" else len(orders) % len(PRODUCTS)
                for index in range(CHECKOUT_BURSTS.get(traffic, 1)):
                    product = PRODUCTS[product_index if index == 0 else 0]
                    offered["checkout_offered"] += 1
                    if order := submit(checkout, sample_generation, product):
                        orders.append(order)
                    else:
                        offered["load_dropped"] += 1
                if traffic == "shipping-peak" and int(now * 2) % 2 == 0:
                    quotes.extend(result for _ in range(6) if (result := submit(shipping)))
                elif traffic == "quote-expiry" and int(now * 2) % 8 == 0:
                    quotes.extend(result for slot in range(16)
                                  if (result := submit(shipping, slot, int(now / 4) % 2 == 0)))
                elif regular_sample and traffic not in {"shipping-peak", "quote-expiry"} and (
                    quote := submit(shipping, None, None, traffic == "shipping-date")
                ):
                    quotes.append(quote)
                if traffic in {"browse-peak", "browse-step"}:
                    for _ in range(17 if traffic == "browse-step" else 7):
                        offered["browse_offered"] += 1
                        if submit(http, f"{FRONTEND}/api/products?currencyCode=USD") is None:
                            offered["load_dropped"] += 1
            if publication and publication[1].done():
                bucket, result = publication
                try:
                    if result.result():
                        del work[bucket]
                        logged.discard(bucket)
                except (OSError, ValueError, KeyError, RuntimeError) as error:
                    print(f"Observation publish deferred: {type(error).__name__}", flush=True)
                publication = None
                retry_at = time.monotonic() + 1
            for bucket, (sample_generation, old_orders, old_quotes, offered) in list(work.items()):
                if now >= bucket + BUCKET + 6 and all(f.done() for f in old_orders + old_quotes):
                    if bucket not in logged:
                        print("\n".join("CHECKOUT " + json.dumps({"window": bucket, "generation": sample_generation,
                                                                **f.result()}) for f in old_orders), flush=True)
                        logged.add(bucket)
                    if publication is None and monotonic >= retry_at and now >= bucket + BUCKET + 42:
                        publication = (bucket, publisher.submit(publish, bucket, sample_generation,
                                                               [f.result() for f in old_orders],
                                                               [f.result() for f in old_quotes], offered.copy(),
                                                               metrics))


if __name__ == "__main__":
    main()
