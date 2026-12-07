"""Budgeted Anthropic Messages transport with classified, durable receipts."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
import urllib.error
import urllib.request
from uuid import uuid4

from .product_model_policy import MAX_OUTPUT_TOKENS, MESSAGE_FIELDS
from .storage import Journal

PILOT_USD_MICRO = 350_000_000
PRODUCT_RUN_USD_MICRO = 2_000_000
PRODUCT_FORMAL_USD_MICRO = 4 * PRODUCT_RUN_USD_MICRO
PRODUCT_EXPENSE_CAPS = {"smoke": 1_000_000, "ux": 2_000_000, "signoz_capacity": 2_000_000}
PRODUCT_MODEL_UX_USD_MICRO = PRODUCT_FORMAL_USD_MICRO + PRODUCT_EXPENSE_CAPS["smoke"] + PRODUCT_EXPENSE_CAPS["ux"]
PRODUCT_CAMPAIGN_USD_MICRO = PRODUCT_MODEL_UX_USD_MICRO + PRODUCT_EXPENSE_CAPS["signoz_capacity"]
PRODUCT_CUTOFFS = {"product_run_limit", "product_campaign_limit", "combined_budget", "reservation_exceeded"}
SONNET = "claude-sonnet-4-6"
HAIKU = "claude-haiku-4-5-20251001"
SCHEMA = """
CREATE TABLE IF NOT EXISTS model_requests (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, model TEXT NOT NULL,
    reserved_input INTEGER NOT NULL, reserved_output INTEGER NOT NULL,
    reserved_cost INTEGER NOT NULL, input_used INTEGER, output_used INTEGER, cost INTEGER
);
CREATE TABLE IF NOT EXISTS cloud_budget (
    id INTEGER PRIMARY KEY CHECK(id=1), accrued INTEGER NOT NULL, reserved INTEGER NOT NULL,
    recorded_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS product_round_holds (run_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS product_campaign_expenses (
    id TEXT PRIMARY KEY, category TEXT NOT NULL, reserved INTEGER NOT NULL, cost INTEGER
);
CREATE TABLE IF NOT EXISTS budget_alerts (threshold INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS gateway_stop (id INTEGER PRIMARY KEY CHECK(id=1));
"""


class BudgetLimit(RuntimeError):
    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


class ProductBudgetLimit(BudgetLimit):
    """A native product has reached a terminal benchmark budget cutoff."""


class ProductBudgetUnavailable(BudgetLimit):
    """The native budget guard cannot safely admit requests at present."""


class UpstreamFailure(RuntimeError):
    def __init__(self, status: int | None = None, request_id: str | None = None):
        super().__init__("Model upstream request failed")
        self.status = status
        self.request_id = request_id


@dataclass(frozen=True)
class Usage:
    input: int
    output: int
    cache_write: int = 0
    cache_read: int = 0
    cache_write_1h: int = 0
    reasoning: int | None = None

    @classmethod
    def parse(cls, value: dict):
        writes = value.get("cache_creation") or {}
        cache_write = value.get("cache_creation_input_tokens", 0)
        short_write = writes.get("ephemeral_5m_input_tokens")
        long_write = writes.get("ephemeral_1h_input_tokens")
        split_writes = [part for part in (short_write, long_write) if part is not None]
        if any(type(part) is not int or part < 0 for part in (cache_write, *split_writes)):
            raise ValueError("Invalid provider cache usage")
        # Charge unspecified writes at the longer TTL when the receipt has no breakdown.
        if long_write is None:
            long_write = cache_write - (short_write or 0)
        fields = [value["input_tokens"], value["output_tokens"], cache_write,
                  value.get("cache_read_input_tokens", 0), long_write]
        reasoning = value.get("reasoning_tokens")
        if any(type(field) is not int or field < 0 for field in fields) or not (
            long_write <= cache_write
        ) or (short_write is not None and short_write + long_write != cache_write
        ) or (reasoning is not None and (type(reasoning) is not int or reasoning < 0)):
            raise ValueError("Invalid provider usage")
        return cls(*fields, reasoning)

    @property
    def equivalent_input(self):
        # Reads count in full against the input quota, and writes use their price multiplier.
        return self.input + self.cache_read + self.cache_write_1h * 2 + math.ceil(
            (self.cache_write - self.cache_write_1h) * 1.25
        )


@dataclass(frozen=True)
class Price:
    input: int
    output: int

    def cost(self, usage: Usage) -> int:
        short_write = usage.cache_write - usage.cache_write_1h
        # Keep the cache weights exact and round up once per receipt.
        input_twentieths = 20 * usage.input + 2 * usage.cache_read + 25 * short_write + 40 * usage.cache_write_1h
        return (self.input * input_twentieths + 20 * self.output * usage.output + 19) // 20


PRICES = {SONNET: Price(3, 15), HAIKU: Price(1, 5)}


class Budget:
    def __init__(self, journal: Journal, cap=PILOT_USD_MICRO, input_limit=120_000,
                 output_limit=12_000, cloud_max_age=900):
        if not 0 < cap <= PILOT_USD_MICRO or not (0 < input_limit <= 120_000 and 0 < output_limit <= 12_000):
            raise ValueError("Pilot budget or run limit exceeds its hard cap")
        self.journal = journal
        self.cap = cap
        self.input_limit = input_limit
        self.output_limit = output_limit
        self.cloud_max_age = cloud_max_age
        with journal.transaction() as db:
            db.executescript(SCHEMA)

    def update_cloud(self, accrued: int, reserved: int, *, source="operator", inventory=None, sampled_at=None):
        if any(type(value) is not int or value < 0 for value in (accrued, reserved)):
            raise ValueError("Cloud amounts must be nonnegative USD microdollars")
        with self.journal.transaction() as db:
            now = self.journal.clock()
            sampled_at = now if sampled_at is None else sampled_at
            if not now - self.cloud_max_age <= sampled_at <= now:
                raise ValueError("Cloud cost sample is stale or in the future")
            previous = db.execute("SELECT * FROM cloud_budget WHERE id=1").fetchone()
            if previous and accrued < previous["accrued"]:
                raise ValueError("Cloud accrued cost cannot decrease")
            if previous and sampled_at < previous["recorded_at"]:
                raise ValueError("Cloud cost sample is older than the current sample")
            db.execute("INSERT OR REPLACE INTO cloud_budget VALUES(1,?,?,?)",
                       (accrued, reserved, sampled_at))
            self.journal.record(db, "", "cloud_budget", accrued=accrued, reserved=reserved,
                                source=source, inventory=inventory, sampled_at=sampled_at)
            self._check_thresholds(db, self._exposure(db))

    def _exposure(self, db) -> int:
        model = db.execute("SELECT COALESCE(SUM(COALESCE(cost,reserved_cost)),0) FROM model_requests").fetchone()[0]
        cloud = db.execute("SELECT accrued + reserved FROM cloud_budget WHERE id=1").fetchone()
        return model + (cloud[0] if cloud else 0)

    @staticmethod
    def _held_round_budget(db, run_id=""):
        # A hold covers the part of a run's USD 2 not already present in model_requests.
        return db.execute("""SELECT COALESCE(SUM(MAX(0, ? - COALESCE((
                                  SELECT SUM(COALESCE(m.cost,m.reserved_cost))
                                  FROM model_requests m WHERE m.run_id=h.run_id
                              ),0))),0) FROM product_round_holds h WHERE h.run_id<>?""",
                          (PRODUCT_RUN_USD_MICRO, run_id)).fetchone()[0]

    def _shared_remaining(self, db, run_id=""):
        return max(0, self.cap - self._exposure(db) - self._held_round_budget(db, run_id))

    def start_product_round(self, run_id, *, campaign_start=None):
        """Reserve a full H322 round before taking a lane lease."""
        if not run_id:
            raise ValueError("A native round requires a run ID")
        denial = None
        with self.journal.transaction() as db:
            self._initialize_product_campaign(db, campaign_start)
            if db.execute("SELECT 1 FROM product_round_holds WHERE run_id=?", (run_id,)).fetchone():
                raise ValueError("This native round already holds a budget reservation")
            balance = self._campaign_balance(db)
            remaining = self._campaign_remaining(balance)
            shared = self._shared_remaining(db)
            try:
                self._check_open(db)
                if shared < PRODUCT_RUN_USD_MICRO:
                    raise ProductBudgetLimit("The shared budget cannot fund a full product round",
                                             reason="combined_budget")
                if remaining < PRODUCT_RUN_USD_MICRO:
                    raise ProductBudgetLimit("H322 cannot fund a full product round", reason="product_campaign_limit")
            except BudgetLimit as error:
                denial = error
            if denial is None:
                db.execute("INSERT INTO product_round_holds VALUES(?)", (run_id,))
            self.journal.record(db, "", "product_round_budget", campaign="H322", round_run_id=run_id,
                                **balance, campaign_remaining_usd_micros=remaining,
                                pilot_remaining_usd_micros=shared, required_usd_micros=PRODUCT_RUN_USD_MICRO,
                                admitted=denial is None, reason=denial.reason if denial else None)
        if denial is not None:
            raise denial
        return balance

    def release_product_round(self, run_id):
        with self.journal.transaction() as db:
            if db.execute("DELETE FROM product_round_holds WHERE run_id=?", (run_id,)).rowcount:
                self.journal.record(db, "", "product_round_budget_released", campaign="H322", round_run_id=run_id)

    def _initialize_product_campaign(self, db, campaign_start):
        campaign = self._product_campaign(db)
        if campaign is not None:
            if campaign_start is not None and campaign_start != campaign["started_at"]:
                raise ValueError("The H322 campaign start already recorded in this journal cannot change")
            return
        # Older native rounds have version attestation and lease events but no campaign marker.
        prior = db.execute("""SELECT MIN(COALESCE(
                (SELECT MIN(a.stamp) FROM events a WHERE a.run_id=v.run_id AND a.kind='pilot_lease_acquired'),
                v.stamp))
            FROM events v WHERE v.kind='product_version_verified'""").fetchone()[0]
        now = self.journal.clock()
        started = campaign_start if campaign_start is not None else (prior if prior is not None else now)
        if not math.isfinite(started) or started > now:
            raise ValueError("The H322 campaign start must be a UTC timestamp at or before now")
        if prior is not None and started > prior:
            raise ValueError("The H322 campaign start cannot follow an existing native round")
        self.journal.record(db, "", "product_campaign_started", campaign="H322", started_at=started)

    @staticmethod
    def _product_campaign(db):
        row = db.execute("""SELECT payload FROM events WHERE run_id='' AND kind='product_campaign_started'
                            ORDER BY seq LIMIT 1""").fetchone()
        return json.loads(row["payload"]) if row else None

    def _campaign_balance(self, db, run_id=""):
        campaign = self._product_campaign(db)
        if campaign is None:
            raise ProductBudgetUnavailable("H322 budget has not been initialized", reason="campaign_not_started")
        model = db.execute("""SELECT COALESCE(SUM(COALESCE(m.cost,m.reserved_cost)),0)
                             FROM events e JOIN model_requests m ON m.id=json_extract(e.payload,'$.id')
                             WHERE e.kind='model_reserved' AND e.stamp>=?
                               AND (json_extract(e.payload,'$.product_id') IS NOT NULL OR EXISTS (
                                   SELECT 1 FROM events v WHERE v.run_id=e.run_id
                                   AND v.kind='product_version_verified'
                               ))""", (campaign["started_at"],)).fetchone()[0]
        expenses = dict(db.execute("""SELECT category, SUM(COALESCE(cost,reserved))
                                      FROM product_campaign_expenses GROUP BY category"""))
        return {"model_usd_micros": model, "round_held_usd_micros": self._held_round_budget(db, run_id),
                **{f"{category}_usd_micros": expenses.get(category, 0) for category in PRODUCT_EXPENSE_CAPS}}

    @staticmethod
    def _campaign_remaining(balance):
        formal = balance["model_usd_micros"] + balance["round_held_usd_micros"]
        model_ux = formal + balance["smoke_usd_micros"] + balance["ux_usd_micros"]
        return max(0, min(PRODUCT_FORMAL_USD_MICRO - formal, PRODUCT_MODEL_UX_USD_MICRO - model_ux,
                          PRODUCT_CAMPAIGN_USD_MICRO - model_ux - balance["signoz_capacity_usd_micros"]))

    def reserve_product_expense(self, expense_id, category, amount, *, campaign_start=None):
        if not expense_id or category not in PRODUCT_EXPENSE_CAPS or type(amount) is not int or amount <= 0:
            raise ValueError("An H322 expense needs an ID, an approved category and positive USD microdollars")
        with self.journal.transaction() as db:
            self._initialize_product_campaign(db, campaign_start)
            existing = db.execute("SELECT * FROM product_campaign_expenses WHERE id=?", (expense_id,)).fetchone()
            if existing is not None:
                if (existing["category"], existing["reserved"], existing["cost"]) != (category, amount, None):
                    raise ValueError("H322 expense ID is already in use or settled")
                return
            self._check_open(db)
            if amount > self._shared_remaining(db):
                raise ProductBudgetLimit("The shared budget cannot fund the expense", reason="combined_budget")
            balance = self._campaign_balance(db)
            balance[f"{category}_usd_micros"] += amount
            if balance[f"{category}_usd_micros"] > PRODUCT_EXPENSE_CAPS[category]:
                raise ProductBudgetLimit("Expense exceeds its H322 category budget", reason="product_campaign_limit")
            total = sum(balance.values())
            if total - balance["signoz_capacity_usd_micros"] > PRODUCT_MODEL_UX_USD_MICRO:
                raise ProductBudgetLimit("Expense exceeds the H322 model and UX budget", reason="product_campaign_limit")
            if total > PRODUCT_CAMPAIGN_USD_MICRO:
                raise ProductBudgetLimit("Expense exceeds the H322 campaign budget", reason="product_campaign_limit")
            db.execute("INSERT INTO product_campaign_expenses VALUES(?,?,?,NULL)", (expense_id, category, amount))
            self.journal.record(db, "", "product_campaign_expense_reserved", expense_id=expense_id,
                                category=category, usd_micros=amount)

    def settle_product_expense(self, expense_id, amount):
        if type(amount) is not int or amount < 0:
            raise ValueError("H322 settlement requires nonnegative USD microdollars")
        with self.journal.transaction() as db:
            existing = db.execute("SELECT * FROM product_campaign_expenses WHERE id=?", (expense_id,)).fetchone()
            if existing is None or existing["cost"] not in (None, amount):
                raise ValueError("No matching H322 expense reservation")
            if existing["cost"] is not None:
                return
            db.execute("UPDATE product_campaign_expenses SET cost=? WHERE id=?", (amount, expense_id))
            self.journal.record(db, "", "product_campaign_expense_settled", expense_id=expense_id,
                                category=existing["category"], usd_micros=amount,
                                exceeded_reservation=amount > existing["reserved"])

    def _stop_gateway(self, db, reason):
        if db.execute("INSERT OR IGNORE INTO gateway_stop VALUES(1)").rowcount:
            self.journal.record(db, "", "model_gateway_stopped", reason=reason)

    def _check_thresholds(self, db, exposure):
        for threshold in (70, 85, 100):
            if exposure * 100 >= self.cap * threshold:
                inserted = db.execute("INSERT OR IGNORE INTO budget_alerts VALUES(?)", (threshold,))
                if inserted.rowcount:
                    self.journal.record(db, "", "budget_threshold", percent=threshold, exposure=exposure,
                                        cap=self.cap)
        if exposure >= self.cap:
            self._stop_gateway(db, "combined_budget")

    def preflight(self, run_id=None, *, product_id=None, stage="product_investigation"):
        with self._admit(run_id, product_id, stage):
            pass

    @staticmethod
    def _product_closed(db, run_id):
        return db.execute("""SELECT 1 FROM events WHERE run_id=? AND kind='model_budget_rejected'
                             AND json_extract(payload,'$.budget_exhausted_at') IS NOT NULL LIMIT 1""",
                          (run_id,)).fetchone() is not None

    @staticmethod
    def _run_balance(db, run_id):
        return db.execute("""SELECT COALESCE(SUM(cost),0),
                                    COALESCE(SUM(CASE WHEN cost IS NULL THEN reserved_cost END),0)
                             FROM model_requests WHERE run_id=?""", (run_id,)).fetchone()

    def _record_product_cutoff(self, db, run_id, product_id, reason, stage, balance):
        charged, reserved = self._run_balance(db, run_id)
        usage = db.execute("""SELECT COALESCE(SUM(json_extract(payload,'$.tokens.input')),0) AS input_tokens,
                                    COALESCE(SUM(json_extract(payload,'$.tokens.output')),0) AS output_tokens,
                                    COALESCE(SUM(json_extract(payload,'$.tokens.cache_read')),0) AS cache_read_tokens,
                                    COALESCE(SUM(json_extract(payload,'$.tokens.cache_write')),0) AS cache_write_tokens,
                                    COUNT(*) - COUNT(json_extract(payload,'$.tokens.input')) AS unknown_receipts
                             FROM events WHERE run_id=? AND kind='model_receipt'""", (run_id,)).fetchone()
        completed_tools = db.execute("""SELECT COUNT(DISTINCT json_extract(t.value,'$.id_sha256'))
                                    FROM events e, json_each(e.payload,'$.tool_results') t
                                    WHERE e.run_id=? AND e.kind='model_receipt'
                                      AND json_extract(t.value,'$.error')=0""", (run_id,)).fetchone()[0]
        stamp = self.journal.clock()
        cutoff = datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")
        self.journal.record(db, run_id, "model_budget_rejected", event_stamp=stamp, product_id=product_id, reason=reason,
                            stage=stage, budget_exhausted_at=cutoff,
                            charged=dict(usage) | {"usd_micros": charged},
                            completed_tool_steps=completed_tools,
                            reserved_usd_micros=reserved,
                            remaining_usd_micros=max(0, PRODUCT_RUN_USD_MICRO - charged - reserved),
                            campaign_remaining_usd_micros=self._campaign_remaining(balance) if balance else None,
                            pilot_remaining_usd_micros=self._shared_remaining(db, run_id))

    @contextmanager
    def _admit(self, run_id, product_id, stage="product_investigation"):
        denial = None
        balance = None
        with self.journal.transaction() as db:
            if product_id is not None and self._product_closed(db, run_id):
                raise ProductBudgetLimit("Product model budget is closed", reason="run_closed")
            try:
                now = self.journal.clock()
                self._check_open(db, now=now)
                if product_id is not None:
                    if not db.execute("SELECT 1 FROM product_round_holds WHERE run_id=?", (run_id,)).fetchone():
                        raise ProductBudgetUnavailable("No budget reservation for this H322 round",
                                                       reason="run_budget_not_reserved")
                    balance = self._campaign_balance(db, run_id)
                    if not self._campaign_remaining(balance):
                        raise BudgetLimit("Product campaign budget is exhausted", reason="product_campaign_limit")
                yield db, balance
            except BudgetLimit as error:
                if product_id is None:
                    raise
                if error.reason in PRODUCT_CUTOFFS:
                    if balance is None:
                        try:
                            balance = self._campaign_balance(db, run_id)
                        except ProductBudgetUnavailable:
                            pass
                    self._record_product_cutoff(db, run_id, product_id, error.reason, stage, balance)
                    denial = ProductBudgetLimit(str(error), reason=error.reason)
                else:
                    self.journal.record(db, run_id, "model_budget_unavailable", product_id=product_id,
                                        reason=error.reason, stage=stage)
                    denial = ProductBudgetUnavailable(str(error), reason=error.reason)
        # Commit the guard decision before rejecting the request.
        if denial is not None:
            raise denial

    def demo_decision(self):
        with self.journal.transaction() as db:
            now = self.journal.clock()
            sample = db.execute("SELECT recorded_at FROM cloud_budget WHERE id=1").fetchone()
            try:
                self._check_open(db, now=now)
            except BudgetLimit:
                return False, now, sample["recorded_at"] if sample else None
            return True, now, sample["recorded_at"]

    def _check_open(self, db, *, now=None):
        cloud = db.execute("SELECT recorded_at FROM cloud_budget WHERE id=1").fetchone()
        now = self.journal.clock() if now is None else now
        if cloud is None or not 0 <= now - cloud["recorded_at"] < self.cloud_max_age:
            raise BudgetLimit("Cloud budget update is missing or stale", reason="cloud_sample_unavailable")
        if self._exposure(db) >= self.cap:
            raise BudgetLimit("Combined pilot budget is exhausted", reason="combined_budget")
        if db.execute("SELECT 1 FROM gateway_stop").fetchone():
            stop = db.execute("""SELECT json_extract(payload,'$.reason') FROM events
                                 WHERE run_id='' AND kind='model_gateway_stopped' ORDER BY seq DESC LIMIT 1""").fetchone()
            if stop and stop[0] == "combined_budget":
                raise BudgetLimit("Combined pilot budget reached its hard cap", reason="combined_budget")
            raise BudgetLimit("Pilot gateway is stopped pending reconciliation", reason="gateway_stopped")

    def reserve(self, run_id: str, model: str, inputs: int, outputs: int, *, product_id=None) -> str:
        ident = uuid4().hex
        worst = PRICES[model].input * inputs + PRICES[model].output * outputs
        with self._admit(run_id, product_id) as (db, balance):
            if product_id is None:
                totals = db.execute("""SELECT COALESCE(SUM(COALESCE(input_used,reserved_input)),0),
                                              COALESCE(SUM(COALESCE(output_used,reserved_output)),0)
                                       FROM model_requests WHERE run_id=?""", (run_id,)).fetchone()
                if totals[0] + inputs > self.input_limit or totals[1] + outputs > self.output_limit:
                    raise BudgetLimit("Requested generation exceeds remaining per-run tokens", reason="run_token_limit")
            else:
                charged, reserved = self._run_balance(db, run_id)
                if charged + reserved + worst > PRODUCT_RUN_USD_MICRO:
                    raise BudgetLimit("Requested generation exceeds remaining product run budget",
                                      reason="product_run_limit")
            exposure = self._exposure(db) + worst
            if worst > self._shared_remaining(db, run_id if product_id is not None else ""):
                raise BudgetLimit("Requested generation exceeds the combined pilot budget", reason="combined_budget")
            if balance is not None and worst > self._campaign_remaining(balance):
                raise BudgetLimit("Requested generation exceeds the product campaign budget",
                                  reason="product_campaign_limit")
            db.execute("INSERT INTO model_requests VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",
                       (ident, run_id, model, inputs, outputs, worst))
            self.journal.record(db, run_id, "model_reserved", id=ident, model=model,
                                equivalent_input=inputs, output=outputs, usd_micro=worst,
                                **({"product_id": product_id} if product_id is not None else {}))
            # Access already reserved through the cap can finish; subsequent calls stop while it is in flight.
            if exposure < self.cap:
                self._check_thresholds(db, exposure)
        return ident

    def finish(self, ident: str, request_id: str | None, usage: Usage | None, status: str, *, tool_results=None,
               product_id=None):
        with self.journal.transaction() as db:
            call = db.execute("SELECT * FROM model_requests WHERE id=?", (ident,)).fetchone()
            if not call or call["cost"] is not None:
                raise RuntimeError("No outstanding model reservation")
            model = call["model"]
            if usage is None:
                inputs, outputs, cost = call["reserved_input"], call["reserved_output"], call["reserved_cost"]
                actual_cost = None
                self._stop_gateway(db, "unreconciled_receipt")
            else:
                inputs, outputs, cost = usage.equivalent_input, usage.output, PRICES[model].cost(usage)
                actual_cost = cost
                exceeds_reservation = (inputs > call["reserved_input"] if product_id is None
                                       else cost > call["reserved_cost"])
                if exceeds_reservation or outputs > call["reserved_output"]:
                    self._stop_gateway(db, "reservation_exceeded")
                    status = "reservation_exceeded"
            db.execute("UPDATE model_requests SET input_used=?,output_used=?,cost=? WHERE id=?",
                       (inputs, outputs, cost, ident))
            self.journal.record(db, call["run_id"], "model_receipt", id=ident, upstream_id=request_id, model=model,
                                tokens=asdict(usage) if usage else None, usd_micro=actual_cost,
                                charged_to_guard=cost, status=status,
                                **({"tool_results": tool_results} if tool_results is not None else {}))
            self._check_thresholds(db, self._exposure(db))
            if status == "reservation_exceeded" and product_id is not None:
                if not self._product_closed(db, call["run_id"]):
                    try:
                        balance = self._campaign_balance(db, call["run_id"])
                    except ProductBudgetUnavailable:
                        balance = None
                    self._record_product_cutoff(db, call["run_id"], product_id, status,
                                                "product_investigation", balance)
        if status == "reservation_exceeded":
            error_type = ProductBudgetLimit if product_id is not None else BudgetLimit
            raise error_type("Provider usage exceeded its reservation; the pilot gateway has stopped",
                             reason="reservation_exceeded")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Reply:
    request_id: str
    model: str
    usage: Usage
    content: bytes
    streaming: bool = False


class Anthropic:
    def __init__(self, key: str):
        if not key:
            raise ValueError("Missing gateway credential")
        self._key = key
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    @classmethod
    def from_secret_manager(cls):
        """Use a gateway-only identity authorized for this Secret Manager version."""
        result = subprocess.run(["gcloud", "secrets", "versions", "access", "latest",
                                 "--project=corvo-qa", "--secret=sre-bench-anthropic-api-key",
                                 "--quiet"], capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise RuntimeError("Gateway credential could not be loaded")
        return cls(result.stdout.strip())

    def _post(self, suffix, payload, timeout, check, limit=8_000_000):
        check()
        body = json.dumps(payload, allow_nan=False).encode()
        request = urllib.request.Request("https://api.anthropic.com/v1/messages" + suffix, body, headers={
            "x-api-key": self._key, "anthropic-version": "2023-06-01", "content-type": "application/json",
        })
        try:
            with self._http.open(request, timeout=timeout) as response:
                chunks = []
                size = 0
                request_id = response.headers.get("request-id")
                while chunk := response.readline(limit + 1):
                    check()
                    size += len(chunk)
                    if size > limit:
                        raise UpstreamFailure(request_id=request_id)
                    chunks.append(chunk)
                return request_id, b"".join(chunks)
        except urllib.error.HTTPError as error:
            raise UpstreamFailure(error.code, error.headers.get("request-id")) from None
        except (OSError, urllib.error.URLError):
            raise UpstreamFailure() from None

    def count(self, payload, timeout, check):
        safe_fields = {"model", "messages", "system", "tools", "tool_choice", "thinking", "output_config", "cache_control"}
        _, response = self._post("/count_tokens", {k: v for k, v in payload.items() if k in safe_fields},
                                 timeout, check)
        return json.loads(response)["input_tokens"]

    def generate(self, payload, timeout, check):
        request_id, content = self._post("", payload, timeout, check)
        streaming = payload.get("stream") is True
        if not request_id:
            raise UpstreamFailure()
        if streaming:
            return self._stream_reply(request_id, content)
        response = json.loads(content)
        return Reply(request_id, response["model"], Usage.parse(response["usage"]), content)

    @staticmethod
    def _stream_reply(request_id, content):
        usage, model, stopped = {}, None, False
        for line in content.splitlines():
            if not line.startswith(b"data:"):
                continue
            event = json.loads(line[5:])
            match event["type"]:
                case "message_start":
                    model = event["message"]["model"]
                    usage.update(event["message"]["usage"])
                case "message_delta":
                    usage.update(event["usage"])
                case "message_stop":
                    stopped = True
                case "error":
                    raise UpstreamFailure(request_id=request_id)
        if model is None or not stopped:
            raise UpstreamFailure(request_id=request_id)
        return Reply(request_id, model, Usage.parse(usage), content, True)


MESSAGE_BLOCKS = {"text", "tool_result", "tool_use", "thinking", "redacted_thinking"}


def validate_message(payload: dict, model: str):
    if model not in PRICES or payload.get("model") != model or set(payload) - MESSAGE_FIELDS:
        raise PermissionError("Model or upstream field is outside the gateway contract")
    if type(payload.get("max_tokens")) is not int or not 0 < payload["max_tokens"] <= MAX_OUTPUT_TOKENS:
        raise ValueError("Invalid max_tokens")
    if "stream" in payload and type(payload["stream"]) is not bool:
        raise ValueError("Invalid stream mode")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("Messages are required")
    pending = [message["content"] for message in messages]
    while pending:
        content = pending.pop()
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            raise ValueError("Invalid message content")
        for block in content:
            if block["type"] not in MESSAGE_BLOCKS:
                raise PermissionError("Remote or unsupported content is disabled")
            if block["type"] == "tool_result" and "content" in block:
                pending.append(block["content"])
    for tool in payload.get("tools", []):
        if tool.get("type", "custom") != "custom" or "input_schema" not in tool:
            raise PermissionError("Only client-side tools are permitted")


def returned_tools(messages):
    """Record tools returned to the model, with no arguments or returned content."""
    pending = {}
    tools = {}
    for message in messages:
        blocks = message["content"]
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if block["type"] == "tool_use":
                pending[block["id"]] = block["name"]
            elif block["type"] == "tool_result" and block["tool_use_id"] in pending:
                tool_id = block["tool_use_id"]
                digest = sha256(json.dumps(tool_id).encode()).hexdigest()
                tools[digest] = {"id_sha256": digest, "name": pending[tool_id], "error": block.get("is_error", False)}
    return list(tools.values())


class Gateway:
    def __init__(self, budget: Budget, upstream, clock):
        self.budget = budget
        self.upstream = upstream
        self.clock = clock

    def request(self, run_id: str, model: str, payload: dict, deadline: float, check, count_only=False,
                *, model_policy=None) -> Reply | int:
        if model_policy is not None:
            payload = model_policy.prepare(payload)
        validate_message(payload | {"max_tokens": payload.get("max_tokens", 1)}, model)
        if not count_only and "max_tokens" not in payload:
            raise ValueError("Missing max_tokens")
        tools = returned_tools(payload["messages"]) if model_policy is not None and not count_only else None
        check()
        product = model_policy.product_id if model_policy is not None else None
        self.budget.preflight(run_id, product_id=product)
        timeout = min(60.0, deadline - self.clock())
        if timeout <= 0:
            raise TimeoutError("Model request deadline expired")
        count = self.upstream.count(payload, timeout, check)
        if type(count) is not int or count < 0:
            raise ValueError("Upstream returned an invalid input count")
        if count_only:
            return count
        check()
        # Token counting is an estimate. Allow headroom, and assume the highest cache-write multiplier.
        inputs = 2 * ((11 * count + 9) // 10 + 32)
        ident = self.budget.reserve(run_id, model, inputs, payload["max_tokens"], product_id=product)
        try:
            reply = self.upstream.generate(payload, timeout, check)
        except Exception as error:
            self.budget.finish(ident, getattr(error, "request_id", None), None, type(error).__name__)
            raise
        if reply.model != model:
            self.budget.finish(ident, reply.request_id, None, "unexpected_model")
            raise UpstreamFailure(request_id=reply.request_id)
        self.budget.finish(ident, reply.request_id, reply.usage, "ok", tool_results=tools, product_id=product)
        check()
        return reply
