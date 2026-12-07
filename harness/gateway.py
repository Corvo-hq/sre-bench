"""Budgeted Anthropic Messages transport with classified, durable receipts."""
from dataclasses import asdict, dataclass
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
CREATE TABLE IF NOT EXISTS budget_alerts (threshold INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS gateway_stop (id INTEGER PRIMARY KEY CHECK(id=1));
"""


class BudgetLimit(RuntimeError):
    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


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
        # Without a breakdown, use the longer TTL for conservative accounting.
        ttl = writes.get("ephemeral_1h_input_tokens", cache_write)
        fields = [value["input_tokens"], value["output_tokens"], cache_write,
                  value.get("cache_read_input_tokens", 0), ttl]
        reasoning = value.get("reasoning_tokens")
        if any(type(field) is not int or field < 0 for field in fields) or not (
            fields[4] <= fields[2]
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
        return math.ceil(
            self.input * (usage.input + usage.cache_read * 0.1 + short_write * 1.25
                          + usage.cache_write_1h * 2)
            + self.output * usage.output
        )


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

    def _check_thresholds(self, db, exposure):
        for threshold in (70, 85, 100):
            if exposure * 100 >= self.cap * threshold:
                inserted = db.execute("INSERT OR IGNORE INTO budget_alerts VALUES(?)", (threshold,))
                if inserted.rowcount:
                    self.journal.record(db, "", "budget_threshold", percent=threshold, exposure=exposure,
                                        cap=self.cap)
        if exposure >= self.cap:
            db.execute("INSERT OR IGNORE INTO gateway_stop VALUES(1)")

    def preflight(self):
        with self.journal.transaction() as db:
            self._check_open(db)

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
        if db.execute("SELECT 1 FROM gateway_stop").fetchone() or self._exposure(db) >= self.cap:
            raise BudgetLimit("Combined pilot budget is exhausted or stopped", reason="gateway_stopped")

    def reserve(self, run_id: str, model: str, inputs: int, outputs: int) -> str:
        ident = uuid4().hex
        worst = PRICES[model].input * inputs + PRICES[model].output * outputs
        with self.journal.transaction() as db:
            self._check_open(db)
            totals = db.execute("""SELECT COALESCE(SUM(COALESCE(input_used,reserved_input)),0),
                                          COALESCE(SUM(COALESCE(output_used,reserved_output)),0)
                                   FROM model_requests WHERE run_id=?""", (run_id,)).fetchone()
            if totals[0] + inputs > self.input_limit or totals[1] + outputs > self.output_limit:
                raise BudgetLimit("Requested generation exceeds remaining per-run tokens", reason="run_token_limit")
            exposure = self._exposure(db) + worst
            if exposure > self.cap:
                raise BudgetLimit("Requested generation exceeds the combined pilot budget", reason="combined_budget")
            db.execute("INSERT INTO model_requests VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",
                       (ident, run_id, model, inputs, outputs, worst))
            self.journal.record(db, run_id, "model_reserved", id=ident, model=model,
                                equivalent_input=inputs, output=outputs, usd_micro=worst)
            # Access already reserved through the cap can finish; subsequent calls stop while it is in flight.
            if exposure < self.cap:
                self._check_thresholds(db, exposure)
        return ident

    def finish(self, ident: str, request_id: str | None, usage: Usage | None, status: str, *, tool_results=None):
        with self.journal.transaction() as db:
            call = db.execute("SELECT * FROM model_requests WHERE id=?", (ident,)).fetchone()
            if not call or call["cost"] is not None:
                raise RuntimeError("No outstanding model reservation")
            model = call["model"]
            if usage is None:
                inputs, outputs, cost = call["reserved_input"], call["reserved_output"], call["reserved_cost"]
                actual_cost = None
                db.execute("INSERT OR IGNORE INTO gateway_stop VALUES(1)")
            else:
                inputs, outputs, cost = usage.equivalent_input, usage.output, PRICES[model].cost(usage)
                actual_cost = cost
                if inputs > call["reserved_input"] or outputs > call["reserved_output"]:
                    db.execute("INSERT OR IGNORE INTO gateway_stop VALUES(1)")
                    status = "reservation_exceeded"
            db.execute("UPDATE model_requests SET input_used=?,output_used=?,cost=? WHERE id=?",
                       (inputs, outputs, cost, ident))
            self.journal.record(db, call["run_id"], "model_receipt", id=ident, upstream_id=request_id, model=model,
                                tokens=asdict(usage) if usage else None, usd_micro=actual_cost,
                                charged_to_guard=cost, status=status,
                                **({"tool_results": tool_results} if tool_results is not None else {}))
            self._check_thresholds(db, self._exposure(db))
        if status == "reservation_exceeded":
            raise BudgetLimit("Provider usage exceeded its reservation; the pilot gateway has stopped",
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
        self.budget.preflight()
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
        inputs = 2 * (math.ceil(count * 1.10) + 32)
        ident = self.budget.reserve(run_id, model, inputs, payload["max_tokens"])
        try:
            reply = self.upstream.generate(payload, timeout, check)
        except Exception as error:
            self.budget.finish(ident, getattr(error, "request_id", None), None, type(error).__name__)
            raise
        if reply.model != model:
            self.budget.finish(ident, reply.request_id, None, "unexpected_model")
            raise UpstreamFailure(request_id=reply.request_id)
        self.budget.finish(ident, reply.request_id, reply.usage, "ok", tool_results=tools)
        check()
        return reply
