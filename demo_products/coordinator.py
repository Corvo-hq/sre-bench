"""Coordinate diagnostic-only product runs using the benchmark gateway."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import json
from secrets import token_urlsafe
import sys
import time

from . import adapters
from .isolated import ProductRuntime
from .process import environment
from .telemetry import SpanAliases
from .results import PRODUCTS, RUN_SECONDS, Results, budget_run, project_observations, require_run, summary_text

OUTPUT_TOKENS = 1000


def from_journal(path, run_id):
    """Project the sealed windows of a qualified formal pilot."""
    require_run(run_id)
    events = {}
    with closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as db:
        for kind, stamp, payload in db.execute("""
            SELECT kind, stamp, payload FROM events WHERE run_id=? AND kind IN
              ('inject','qualified','pilot_observations','pilot_lease_released') ORDER BY seq
        """, (run_id,)):
            events[kind] = (stamp, json.loads(payload))
    if "pilot_lease_released" not in events or "pilot_observations" not in events:
        raise ValueError("Pilot has not sealed its observation windows")
    qualified_at, qualified = events["qualified"]
    injected = events["inject"][1]
    if injected["lane"] != qualified["lane"]:
        raise ValueError("Pilot observation lane changed")
    return project_observations(run_id, qualified["lane"], injected["started"],
                                qualified["breach_start"], qualified_at, events["pilot_observations"][1]["windows"])


def model_service(gateway, journal, kill):
    from harness.service import RunService

    class ProductService(RunService):
        def dispatch(self, path, token, payload, *, headers=None):
            # The product runtimes submit their usual client metadata and tool lists.
            # Keep the declared model and text conversation while bounding output.
            if path in {"/v1/messages?beta=true", "/v1/messages/count_tokens?beta=true"}:
                path = path.split("?", 1)[0]
            accepted = {"model", "messages", "system", "stream"}
            clean = {key: value for key, value in payload.items() if key in accepted}
            maximum = payload.get("max_tokens", OUTPUT_TOKENS)
            if type(maximum) is not int or maximum < 1:
                raise ValueError("Invalid output token limit")
            clean["max_tokens"] = min(maximum, OUTPUT_TOKENS)
            return super().dispatch(path, token, clean, headers=headers)

    return ProductService(gateway, journal, kill, {}, token_urlsafe(32))


def analyze(run_id, snapshot, launcher, reader, results, gateway, journal, kill, product_ids=PRODUCTS):
    """Run each adapter once and retain its console-facing response."""
    require_run(run_id)
    if not product_ids or len(set(product_ids)) != len(product_ids) or set(product_ids) - set(PRODUCTS):
        raise ValueError("Invalid product selection")
    for product_id in product_ids:
        launcher.validate(product_id)
    gateway.budget.preflight()
    kill.check()
    service = model_service(gateway, journal, kill)
    read_sample = reader.traces(snapshot, limit=12) if any(p != "signoz-agent" for p in product_ids) else []
    aliases = SpanAliases()
    question = adapters.prompt(snapshot, aliases.rows(read_sample))

    def one(product_id):
        if not results.claim(run_id, product_id):
            return
        attempt = budget_run(run_id, product_id)
        deadline = time.time() + RUN_SECONDS - 5
        process_deadline = time.monotonic() + RUN_SECONDS - 5

        def check():
            if time.time() >= deadline:
                raise TimeoutError("Product grant expired")
            kill.check()

        answer = None
        try:
            run = SimpleNamespace(id=attempt, case=SimpleNamespace(id="demo"), track="common")
            grant = service.open(run, None, None, deadline, check)
            def record(identity, image):
                journal.append(run_id, "demo_product_runtime", product_id=product_id, attempt_id=attempt,
                               model=service.model, prompt_sha256=sha256(adapters.QUESTION.encode()).hexdigest(),
                               prompt_schema="diagnosis-v1", identity=identity, image=image)

            runtime = ProductRuntime(launcher, product_id, record)
            workdir = Path("/tmp/product")
            env = environment(workdir, "/opt/product/bin:/usr/local/bin:/usr/bin:/bin")
            adapter = {
                "opensre": adapters.opensre, "nuphos-claude": adapters.nuphos,
                "signoz-agent": adapters.signoz, "holmesgpt": adapters.holmes,
            }[product_id]
            args = runtime, env, process_deadline, grant
            if product_id == "signoz-agent":
                answer = adapter(*args, snapshot, service.model, reader, aliases)
            else:
                answer = adapter(*args, question, service.model)
            answer = summary_text(answer)
        except Exception as error:
            answer = None
            print(f"{product_id}: {type(error).__name__}", file=sys.stderr)
        finally:
            service.close(attempt)
            results.finish(run_id, product_id, answer)

    with service.listen(), ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(one, product_ids))
    return results.list(run_id)


def records(path, run_id):
    """Read the console data from the private result store."""
    return Results(path, readonly=True).list(run_id)
