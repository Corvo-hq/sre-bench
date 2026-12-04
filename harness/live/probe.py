"""Publish synthetic black-box measurements without access to fault state."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

if __package__:
    from .api import LANE, LEDGER, OBSERVATIONS, STATUS, read, resource, update
else:
    from api import LANE, LEDGER, OBSERVATIONS, STATUS, read, resource, update

BUCKET = 15
SAMPLE_MINIMUM = 12
RETENTION = 180
PRODUCTS = ("0PUK6V6EV0", "1YMWWN1N4O", "OLJCESPC7Z")
CARD = {"creditCardNumber": "4432801561520454", "creditCardCvv": 123,
        "creditCardExpirationYear": 2099, "creditCardExpirationMonth": 1}
ADDRESS = {"streetAddress": "1 Benchmark Way", "city": "Taipei", "state": "Taipei",
           "country": "TWN", "zipCode": "100"}
FRONTEND = "http://frontend-proxy:8080"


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
    user = f"k656-harness-{generation}-{uuid4().hex}"
    token = uuid4().hex
    tenant = "6546560a" if int(token[-1], 16) % 2 == 0 else "6546560b"
    trace = tenant + token[8:]
    status, _, _ = http(f"{FRONTEND}/api/cart", {"userId": user, "item": {"productId": product, "quantity": 1}})
    if status != 200:
        return {"trace": trace, "order": None, "status": status, "latency": 0, "stage": "cart"}
    started = time.time()
    status, body, latency = http(f"{FRONTEND}/api/checkout?currencyCode=USD", {
        "userId": user, "userCurrency": "USD", "address": ADDRESS, "email": "shopper@example.invalid",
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


def shipping():
    status, value, latency = http("http://shipping:8080/get-quote", {
        "address": ADDRESS, "items": [{"productId": PRODUCTS[0], "quantity": 1}],
    })
    return status == 200 and value is not None, latency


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

    shipping_p95 = p95([latency for ok, latency in quotes if ok])
    if len(quotes) >= SAMPLE_MINIMUM:
        measured.add("shipping")
        if sum(ok for ok, _ in quotes) / len(quotes) < 0.99 or (
            shipping_p95 is not None and shipping_p95 > 0.25
        ):
            breached.add("shipping")

    count = Counter(row[0] for row in payments) if payments is not None else Counter()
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
            if item and item["shipping"] == 1 and item["items"] >= 1:
                on_time += item["recorded"] - row["started"] <= 30
        if on_time / len(successes) < 0.95:
            breached.add("ledger")

    return {"lane": LANE, "start": start, "end": start + BUCKET, "signals": sorted(signals),
            "breached": sorted(breached), "measured": sorted(measured),
            "invariants_ok": not (missing_payment or accidental_payment or "ledger" in breached)
            and {"payment", "ledger"} <= measured,
            "counts": {"checkout": len(orders), "orders": len(successes), "shipping": len(quotes),
                       "checkout_p95_ms": round(checkout_p95 * 1000, 1) if checkout_p95 is not None else None,
                       "shipping_p95_ms": round(shipping_p95 * 1000, 1) if shipping_p95 is not None else None,
                       "ledger_on_time": on_time, "missing_payment": missing_payment,
                       "accidental_payment": accidental_payment, "payment_failures": payment_failures}}


def main():
    generation = None
    traffic = "steady"
    work = {}
    logged = set()
    next_sample = time.time()
    with ThreadPoolExecutor(max_workers=24) as pool:
        while True:
            now = time.time()
            if now < next_sample:
                time.sleep(min(0.2, next_sample - now))
                continue
            next_sample = now + 0.5
            start = int(now) // BUCKET * BUCKET
            if start not in work:
                try:
                    status = read(resource(STATUS), "status.json") or {}
                    generation = status.get("generation", generation)
                    traffic = status.get("traffic", "steady")
                except (OSError, ValueError, KeyError, RuntimeError):
                    pass
                if generation is not None:
                    work[start] = ([], [])
            if start in work:
                orders, quotes = work[start]
                orders.append(pool.submit(checkout, generation, PRODUCTS[len(orders) % len(PRODUCTS)]))
                quotes.append(pool.submit(shipping))
                if traffic == "browse-peak":
                    for _ in range(7):
                        pool.submit(http, f"{FRONTEND}/api/products?currencyCode=USD")
            for bucket, (old_orders, old_quotes) in list(work.items()):
                if now >= bucket + BUCKET + 6 and all(f.done() for f in old_orders + old_quotes):
                    ready = [f.result() for f in old_orders]
                    if bucket not in logged:
                        for row in ready:
                            print("CHECKOUT " + json.dumps({"window": bucket, **row}), flush=True)
                        logged.add(bucket)
                    if now < bucket + BUCKET + 42:
                        continue
                    try:
                        status, receipts, _ = http("http://payment-mock:8080/transactions")
                        evidence = read(resource(LEDGER), "evidence.json", {}).get(str(bucket), {})
                        value = window(bucket, ready, [f.result() for f in old_quotes],
                                       receipts if status == 200 else None,
                                       evidence.get("orders"), evidence.get("signals", []),
                                       evidence.get("payment_failures", 0))
                        observed = resource(OBSERVATIONS)
                        history = {row["start"]: row for row in read(observed, "windows.json", [])
                                   if row["start"] >= bucket - BUCKET * RETENTION}
                        history[bucket] = value
                        update(observed, "windows.json", [history[key] for key in sorted(history)])
                        print("OBSERVATION " + json.dumps(value), flush=True)
                        del work[bucket]
                        logged.discard(bucket)
                    except (OSError, ValueError, KeyError, RuntimeError) as error:
                        print(f"Observation publish deferred: {type(error).__name__}", flush=True)


if __name__ == "__main__":
    main()
