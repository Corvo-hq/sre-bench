"""Seeded synthetic healthy traffic via the internal Gateway."""

import itertools
import json
import os
import random
import time
import uuid

import gevent
from locust import HttpUser, constant_throughput, events, task

from otlp import counter, histogram, payload, point, post

SEED = int(os.environ.get("BENCH_SEED", "656"))
random.seed(SEED)
RUN = uuid.UUID(os.environ["BENCH_RUN"])
HOST = os.environ["BENCH_HOST"]
USERS = itertools.count()
PRODUCTS = ("0PUK6V6EV0", "1YMWWN1N4O", "OLJCESPC7Z")
CARD = {
    "creditCardNumber": "4432801561520454",
    "creditCardCvv": 123,
    "creditCardExpirationYear": 2099,
    "creditCardExpirationMonth": 1,
}
ADDRESS = {
    "streetAddress": "1 Benchmark Way",
    "city": "Taipei",
    "state": "Taipei",
    "country": "TWN",
    "zipCode": "100",
}
CHECKOUT = {"success": [], "error": []}


def export_checkout(started):
    now = time.time_ns()
    metrics = [
        counter("srebench.checkout.requests", [dict(point(RUN.hex, started, now, outcome=outcome),
                                                     asInt=str(len(samples)))
                                               for outcome, samples in CHECKOUT.items()]),
        histogram("srebench.checkout.duration", point(RUN.hex, started, now, outcome="success"),
                  CHECKOUT["success"], [.05, .1, .25, .5, .75, 1, 2, 5]),
    ]
    try:
        post("metrics", payload("locust", metrics))
    except (OSError, RuntimeError) as error:
        print(f"Checkout metric export failed: {error}", flush=True)


@events.test_start.add_listener
def start_metrics(environment, **kwargs):
    environment.k656_started = time.time_ns()

    def export():
        while True:
            export_checkout(environment.k656_started)
            gevent.sleep(10)

    environment.k656_exporter = gevent.spawn(export)


@events.test_stop.add_listener
def end_metrics(environment, **kwargs):
    environment.k656_exporter.kill()
    export_checkout(environment.k656_started)


class Shopper(HttpUser):
    wait_time = constant_throughput(4)

    def on_start(self):
        index = next(USERS)
        self.random = random.Random(SEED + index)
        self.user_id = f"{RUN}-{index}"
        self.requests = itertools.count()
        self.client.headers["Host"] = HOST

    @task(7)
    def browse(self):
        self.client.get("/api/products", params={"currencyCode": "USD"}, timeout=5, name="/api/products")

    @task(2)
    def cart(self):
        self.client.get("/api/cart", params={"sessionId": self.user_id, "currencyCode": "USD"},
                        timeout=5, name="/api/cart")

    @task(1)
    def checkout(self):
        self.client.post(
            "/api/cart", json={"userId": self.user_id, "item": {
                "productId": self.random.choice(PRODUCTS), "quantity": 1}},
            timeout=5,
        )
        trace_id = uuid.uuid5(RUN, f"{self.user_id}:{next(self.requests)}").hex
        started = time.time()
        with self.client.post(
            "/api/checkout?currencyCode=USD",
            json={"userId": self.user_id, "userCurrency": "USD", "address": ADDRESS,
                  "email": "shopper@example.invalid", "creditCard": CARD},
            headers={"traceparent": f"00-{trace_id}-0000000000000001-01"},
            catch_response=True, timeout=5, name="/api/checkout",
        ) as response:
            order_id = None
            if response.status_code == 200:
                try:
                    order_id = response.json()["orderId"]
                    uuid.UUID(order_id)
                except (KeyError, ValueError, TypeError):
                    response.failure("Checkout response did not contain a valid order ID")
                    order_id = None
            latency = time.time() - started
            CHECKOUT["success" if order_id else "error"].append(latency)
            print("K656_CHECKOUT " + json.dumps({
                "trace_id": trace_id, "order_id": order_id, "status": response.status_code,
                "started": started, "latency_ms": latency * 1000,
            }), flush=True)
