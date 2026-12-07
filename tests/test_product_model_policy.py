from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from harness.gateway import (Anthropic, Budget, Gateway, HAIKU, PILOT_USD_MICRO, PRICES, ProductBudgetLimit,
                             ProductBudgetUnavailable, SONNET, Usage)
from harness.live import product_run
from harness.product_model_policy import ProductModelPolicy
from harness.product_results import unresolved_budget_failure
from harness.runner import KillSwitch
from harness.service import RunService
from harness.storage import Journal


CAPTURED_REQUESTS = json.loads((Path(__file__).parent / "fixtures/product-model-requests.json").read_text())
CAPTURED_GRANTS = {
    "opensre": {"update_plan", "get_sre_guidance"},
    "nuphos-claude": {"Bash", "Skill", "mcp__kube__kube_get"},
    "signoz-agent": {"mcp__signoz__signoz_query_metrics"},
    "holmesgpt": {"TodoWrite", "fetch_pod_logs", "fetch_skill", "get_prometheus_target", "kubernetes_count",
                  "kubernetes_jq_query", "kubernetes_tabular_query"},
}
TOOL = {"name": "query_metrics", "input_schema": {"type": "object",
                                                 "properties": {"service": {"type": "string"}}}}
PAYLOAD = {"model": SONNET, "max_tokens": 256, "tools": [TOOL],
           "messages": [{"role": "user", "content": "What changed at checkout?"}]}
TOOL_ID = "toolu_local"
ANSWER = "Checkout latency increased in the sample."


def messages(role, block):
    return [{"role": role, "content": [block]}]


class FakeAnthropic:
    """Synthetic Anthropic transport. Tests still exercise actual serialization and receipts."""

    def __init__(self):
        self.calls = []

    def open(self, request, timeout):
        payload = json.loads(request.data)
        self.calls.append((request.full_url, request.headers, payload))
        if request.full_url.endswith("/count_tokens"):
            body = json.dumps({"input_tokens": 42}).encode()
        else:
            body = self.message(payload)
        response = BytesIO(body)
        response.headers = Message()
        response.headers["request-id"] = f"request-{len(self.calls)}"
        return response

    @staticmethod
    def message(payload):
        content = payload["messages"][-1]["content"]
        after_tool = isinstance(content, list) and any(block["type"] == "tool_result" for block in content)
        if payload.get("tools") and not after_tool:
            block = {"type": "tool_use", "id": TOOL_ID, "name": payload["tools"][0]["name"],
                     "input": {"service": "checkout"}}
            stop_reason = "tool_use"
        else:
            block = {"type": "text", "text": ANSWER}
            stop_reason = "end_turn"
        response = {"id": "msg_local", "type": "message", "role": "assistant", "model": SONNET,
                    "content": [block], "stop_reason": stop_reason, "stop_sequence": None,
                    "usage": {"input_tokens": 42, "output_tokens": 10}}
        if not payload.get("stream"):
            return json.dumps(response).encode()
        if block["type"] == "tool_use":
            start = block | {"input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start = block | {"text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        events = [
            {"type": "message_start", "message": response | {"content": [], "stop_reason": None}},
            {"type": "content_block_start", "index": 0, "content_block": start},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
             "usage": {"output_tokens": 10}},
            {"type": "message_stop"},
        ]
        return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


class ProductModelPolicyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.budget_time = time.time()
        self.journal = Journal(root / "journal.sqlite", clock=lambda: self.budget_time)
        budget = Budget(self.journal)
        budget.update_cloud(33_470_000, 39_340_000, inventory={"hourly_usd": "1.40"})
        self.round_balance = budget.start_product_round("run")
        upstream = Anthropic("synthetic-key")
        self.fake = FakeAnthropic()
        upstream._http = self.fake
        gateway = Gateway(budget, upstream, time.time)
        self.service = RunService(gateway, self.journal, KillSwitch(root / "kill"), {}, "a" * 32)
        self.url = self.enterContext(self.service.listen())
        self.client = build_opener(ProxyHandler({}))
        self.grant = self.open_grant("run", "product-a", {TOOL["name"]}, already_reserved=True)

    def open_grant(self, run_id, product, names, *, already_reserved=False):
        if not already_reserved:
            self.service.gateway.budget.start_product_round(run_id)
        run = SimpleNamespace(id=run_id, case=SimpleNamespace(id="fixture"), track="native")
        return self.service.open(run, None, None, time.time() + 60, lambda: None,
                                 model_policy=ProductModelPolicy(product, frozenset(names)))

    def post(self, payload=PAYLOAD, path="/v1/messages", headers=None, grant=None, *, api_key=False):
        grant = grant or self.grant
        auth = ({"X-Api-Key": grant.gateway_token} if api_key else
                {"Authorization": f"Bearer {grant.gateway_token}"})
        request = Request(self.url + path, json.dumps(payload).encode(),
                          auth | {"Content-Type": "application/json"} | (headers or {}))
        try:
            response = self.client.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            content = response.read()
            if response.headers.get_content_type() == "text/event-stream":
                return response.status, [json.loads(line[6:]) for line in content.splitlines()
                                         if line.startswith(b"data: ")]
            return response.status, json.loads(content)

    def test_product_budget_rejection_is_terminal_and_records_first_cutoff(self):
        budget = self.service.gateway.budget
        ident = budget.reserve("run", SONNET, 666_600, 1, product_id="product-a")
        tools = [{"id_sha256": "tool-a", "error": False}, {"id_sha256": "tool-b", "error": True}]
        budget.finish(ident, "settled", Usage(666_600, 1), "ok", product_id="product-a", tool_results=tools)
        expected = (400, {"type": "error", "error": {
            "type": "budget_exhausted", "message": "Benchmark model budget exhausted"}})
        self.assertEqual(self.post(), expected)
        self.assertEqual(self.post(), expected)
        self.assertEqual(self.post(path="/v1/messages/count_tokens"), expected)
        self.assertEqual([call[0].rsplit("/", 1)[-1] for call in self.fake.calls], ["count_tokens"])
        events = self.journal.events("run")
        self.assertEqual([event["kind"] for event in events],
                         ["model_reserved", "model_receipt", "model_budget_rejected"])
        cutoff = events[-1]["payload"]
        self.assertTrue(cutoff["budget_exhausted_at"].endswith("Z"))
        self.assertAlmostEqual(datetime.fromisoformat(cutoff["budget_exhausted_at"]).timestamp(),
                               events[-1]["stamp"], delta=0.000_001)
        self.assertEqual((cutoff["product_id"], cutoff["stage"], cutoff["reason"]),
                         ("product-a", "product_investigation", "product_run_limit"))
        self.assertEqual(cutoff["charged"], {"input_tokens": 666_600, "output_tokens": 1,
                                            "cache_read_tokens": 0, "cache_write_tokens": 0,
                                            "unknown_receipts": 0, "usd_micros": 1_999_815})
        self.assertEqual(cutoff["remaining_usd_micros"], 185)
        self.assertEqual(cutoff["reserved_usd_micros"], 0)
        self.assertEqual(cutoff["completed_tool_steps"], 1)

    def test_concurrent_reservations_cannot_exceed_product_usd_limit(self):
        budget = self.service.gateway.budget

        def reserve(_):
            try:
                return budget.reserve("run", SONNET, 250_000, 1, product_id="product-a")
            except ProductBudgetLimit:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(ident is not None for ident in pool.map(reserve, range(6))), 2)
        events = self.journal.events("run")
        self.assertEqual([row["kind"] for row in events],
                         ["model_reserved", "model_reserved", "model_budget_rejected"])
        self.assertEqual(events[-1]["payload"]["reserved_usd_micros"], 1_500_030)
        self.assertEqual(events[-1]["payload"]["remaining_usd_micros"], 499_970)

    def test_first_native_request_is_admitted_after_eight_hours_of_shared_cloud_cost(self):
        budget = self.service.gateway.budget
        self.assertEqual(self.round_balance, {"model_usd_micros": 0, "round_held_usd_micros": 0,
                                             "smoke_usd_micros": 0, "ux_usd_micros": 0,
                                             "signoz_capacity_usd_micros": 0})
        budget.release_product_round("run")
        self.budget_time += 8 * 3600
        # An existing cluster spends USD 1.40/hr, including while no product is running.
        budget.update_cloud(33_470_000 + 8 * 1_400_000, 24 * 1_400_000, inventory={"hourly_usd": "1.40"})
        self.assertEqual(budget.start_product_round("formal"), self.round_balance)
        decision = self.journal.events("")[-1]["payload"]
        self.assertEqual(decision["pilot_remaining_usd_micros"], PILOT_USD_MICRO - 44_670_000 - 33_600_000)
        policy = ProductModelPolicy("P01", {TOOL["name"]})
        token, _ = self.service.open_product("formal", time.time() + 60, lambda: None,
                                             sandbox=object(), model_policy=policy)
        self.assertEqual(self.post(grant=SimpleNamespace(gateway_token=token))[0], 200)

    def test_opening_requires_full_round_and_reservations_protect_it(self):
        budget = self.service.gateway.budget
        budget.release_product_round("run")
        for idx in range(3):
            run = f"previous-{idx}"
            budget.start_product_round(run)
            ident = budget.reserve(run, HAIKU, 2_000_000, 0, product_id="P01")
            budget.finish(ident, "upstream", Usage(2_000_000, 0), "ok", product_id="P01")
            budget.release_product_round(run)
        budget.start_product_round("existing")
        with self.assertRaises(ProductBudgetLimit) as caught:
            budget.start_product_round("blocked-by-hold")
        self.assertEqual(caught.exception.reason, "product_campaign_limit")
        existing = budget.reserve("existing", HAIKU, 10_000, 0, product_id="P01")
        budget.finish(existing, "upstream", Usage(10_000, 0), "ok", product_id="P01")
        budget.release_product_round("existing")
        with self.assertRaisesRegex(ProductBudgetLimit, "full product round"):
            budget.start_product_round("new")
        decision = self.journal.events("")[-1]["payload"]
        self.assertEqual((decision["admitted"], decision["reason"]), (False, "product_campaign_limit"))
        self.assertEqual(decision["round_run_id"], "new")
        self.assertEqual(decision["required_usd_micros"], 2_000_000)
        self.assertEqual(decision["campaign_remaining_usd_micros"], 1_990_000)
        self.assertEqual(self.journal.events("new"), [])

    def test_full_round_required_by_shared_guard_before_lease(self):
        budget = self.service.gateway.budget
        budget.release_product_round("run")
        budget.update_cloud(33_470_000, PILOT_USD_MICRO - 33_470_000 - 1_990_000)
        args = SimpleNamespace(journal=self.journal.path, campaign_start=None)
        with patch.object(product_run, "Journal", return_value=self.journal), patch.object(
            product_run, "_execute_reserved"
        ) as execute_reserved, self.assertRaises(ProductBudgetLimit) as caught:
            product_run.execute(args, "holmesgpt")
        execute_reserved.assert_not_called()
        self.assertEqual(caught.exception.reason, "combined_budget")
        decision = self.journal.events("")[-1]["payload"]
        self.assertFalse(decision["admitted"])
        self.assertEqual(decision["pilot_remaining_usd_micros"], 1_990_000)
        self.assertEqual(decision["campaign_remaining_usd_micros"], 8_000_000)
        budget.update_cloud(33_470_000, PILOT_USD_MICRO - 33_470_000 - 2_000_000)
        budget.start_product_round("exactly-two")
        self.assertTrue(self.journal.events("")[-1]["payload"]["admitted"])

    def test_runner_releases_unused_budget_when_startup_fails(self):
        args = SimpleNamespace(journal=self.journal.path, campaign_start=None)
        with patch.object(product_run, "Journal", return_value=self.journal), patch.object(
            product_run, "_execute_reserved", side_effect=RuntimeError("local startup failed")
        ) as execute_reserved, self.assertRaisesRegex(RuntimeError, "local startup failed"):
            product_run.execute(args, "holmesgpt")
        run_id = execute_reserved.call_args.args[-1]
        budget = self.service.gateway.budget
        self.assertEqual(budget.start_product_round("after-failure")["round_held_usd_micros"], 2_000_000)
        self.assertIn(run_id, [row["payload"]["round_run_id"] for row in self.journal.events("")
                               if row["kind"] == "product_round_budget_released"])

    def test_incremental_expenses_are_reserved_once_and_settled_against_their_categories(self):
        budget = self.service.gateway.budget
        budget.reserve_product_expense("signoz-node", "signoz_capacity", 2_000_000)
        budget.reserve_product_expense("signoz-node", "signoz_capacity", 2_000_000)
        with self.assertRaises(ProductBudgetLimit):
            budget.reserve_product_expense("second-node", "signoz_capacity", 1)
        budget.reserve_product_expense("ux-first", "ux", 500_000)
        budget.settle_product_expense("signoz-node", 1_360_000)
        budget.settle_product_expense("signoz-node", 1_360_000)
        budget.reserve_product_expense("remainder", "signoz_capacity", 640_000)
        budget.settle_product_expense("remainder", 0)
        # An outstanding model receipt counts its full reserve alongside the added resources.
        budget.reserve("run", SONNET, 1_500, 10, product_id="P01")
        balance = Budget(self.journal).start_product_round("new")
        self.assertEqual(balance, {"model_usd_micros": 4_650, "round_held_usd_micros": 1_995_350,
                                   "smoke_usd_micros": 0, "ux_usd_micros": 500_000,
                                   "signoz_capacity_usd_micros": 1_360_000})
        kinds = [row["kind"] for row in self.journal.events("")]
        self.assertEqual(kinds.count("product_campaign_expense_reserved"), 3)
        self.assertEqual(kinds.count("product_campaign_expense_settled"), 2)

    def test_stale_samples_are_retryable_harness_failures_without_a_cutoff(self):
        budget = self.service.gateway.budget
        self.budget_time += 901
        status, result = self.post()
        self.assertEqual((status, result["error"]["type"]), (503, "api_error"))
        events = self.journal.events("run")
        self.assertEqual([row["kind"] for row in events], ["model_budget_unavailable"])
        self.assertEqual(unresolved_budget_failure(events), "cloud_sample_unavailable")
        self.assertEqual(self.fake.calls, [])
        budget.update_cloud(33_845_417, 39_340_000, inventory={"hourly_usd": "1.50"})
        self.assertEqual(self.post()[0], 200)
        self.assertIsNone(unresolved_budget_failure(self.journal.events("run")))

    def test_late_receipt_for_an_earlier_request_does_not_clear_budget_unavailability(self):
        budget = self.service.gateway.budget
        ident = budget.reserve("run", SONNET, 100, 10, product_id="P01")
        self.budget_time += 901
        self.assertEqual(self.post()[0], 503)
        budget.finish(ident, "upstream", Usage(100, 1), "ok", product_id="P01")
        self.assertEqual(unresolved_budget_failure(self.journal.events("run")), "cloud_sample_unavailable")

    def test_shared_hard_cap_cutoff_records_product_preflight_stage(self):
        budget = self.service.gateway.budget
        budget.update_cloud(33_470_000, PILOT_USD_MICRO - 33_470_000, inventory={"hourly_usd": "1.50"})
        budget.update_cloud(33_470_000, 39_340_000, inventory={"hourly_usd": "1.40"})
        with self.assertRaises(ProductBudgetLimit):
            self.service.open_product("run", time.time() + 60, lambda: None, sandbox=object(),
                                      model_policy=ProductModelPolicy("P01", {TOOL["name"]}))
        cutoff, = self.journal.events("run")
        self.assertEqual(cutoff["kind"], "model_budget_rejected")
        self.assertEqual((cutoff["payload"]["stage"], cutoff["payload"]["reason"]),
                         ("product_preflight", "combined_budget"))

    def test_unreconciled_receipt_does_not_label_another_product_budget_exhausted(self):
        budget = self.service.gateway.budget
        budget.start_product_round("earlier")
        ident = budget.reserve("earlier", SONNET, 1_000, 100, product_id="P01")
        budget.finish(ident, None, None, "UpstreamFailure")
        with self.assertRaises(ProductBudgetUnavailable):
            budget.preflight("run", product_id="P04")
        unavailable, = self.journal.events("run")
        self.assertEqual(unavailable["kind"], "model_budget_unavailable")
        self.assertEqual(unavailable["payload"]["reason"], "gateway_stopped")

    def test_campaign_restart_keeps_historical_native_model_scope(self):
        journal = Journal(self.journal.path.with_name("historical.sqlite"), clock=lambda: self.budget_time)
        budget = Budget(journal)
        self.budget_time += 60
        journal.append("earlier-native-round", "pilot_lease_acquired")
        first_start = self.budget_time
        self.budget_time += 3600  # No cloud sample was retained from the historical start.
        budget.update_cloud(33_520_000, 39_340_000)
        journal.append("earlier-native-round", "product_version_verified")
        ident = budget.reserve("earlier-native-round", SONNET, 1_000, 100)
        budget.finish(ident, None, Usage(100, 1), "ok")
        budget.reserve("unrelated-demo", SONNET, 1_000, 100)
        restarted = Budget(journal)
        with self.assertRaisesRegex(ValueError, "cannot follow an existing native round"):
            restarted.start_product_round("too-late", campaign_start=self.budget_time)
        self.assertNotIn("product_campaign_started", [row["kind"] for row in journal.events("")])
        self.assertEqual(restarted.start_product_round("new")["model_usd_micros"], 315)
        self.budget_time += 300
        budget.update_cloud(33_645_000, 39_340_000)
        self.assertEqual(Budget(journal).start_product_round("another")["model_usd_micros"], 315)
        campaign, = [row["payload"] for row in journal.events("") if row["kind"] == "product_campaign_started"]
        self.assertEqual(campaign, {"campaign": "H322", "started_at": first_start})
        with self.assertRaisesRegex(ValueError, "cannot change"):
            restarted.start_product_round("changed", campaign_start=self.budget_time)

    def test_four_product_requests_use_cache_prices_instead_of_aggregate_token_limits(self):
        budget = self.service.gateway.budget
        budget.release_product_round("run")
        for product, tools in CAPTURED_GRANTS.items():
            with self.subTest(product=product):
                grant = self.open_grant(product, product, tools)
                for step in range(4):
                    ident = budget.reserve(product, SONNET, 280_000, 4_000, product_id=product)
                    usage = Usage.parse({"input_tokens": 100, "output_tokens": 3_500,
                                         "cache_creation_input_tokens": 1_000, "cache_read_input_tokens": 140_000,
                                         "cache_creation": {"ephemeral_5m_input_tokens": 500,
                                                            "ephemeral_1h_input_tokens": 500}})
                    budget.finish(ident, f"settled-{step}", usage, "ok", product_id=product)
                fixture = CAPTURED_REQUESTS[product]
                status, _ = self.post(fixture["body"], fixture["path"], fixture["headers"], grant,
                                      api_key="x-api-key" in fixture["header_names"])
                self.assertEqual(status, 200)
                receipts = [row["payload"] for row in self.journal.events(product) if row["kind"] == "model_receipt"]
                self.assertEqual([row["usd_micro"] for row in receipts[:4]], [99_675] * 4)
                budget.release_product_round(product)

    def test_cache_write_without_ttl_uses_conservative_price(self):
        tokens = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 100}
        for breakdown, cost in (({}, 600), ({"ephemeral_5m_input_tokens": 100}, 375)):
            with self.subTest(breakdown=breakdown):
                self.assertEqual(PRICES[SONNET].cost(Usage.parse(tokens | {"cache_creation": breakdown})), cost)

    def test_client_tool_round_trip_keeps_tools_and_receipts(self):
        payload = deepcopy(PAYLOAD)
        payload["system"] = [{"type": "text", "text": "Diagnose using observed data.",
                              "cache_control": {"type": "ephemeral"}}]
        payload["tool_choice"] = {"type": "tool", "name": TOOL["name"]}
        status, count = self.post(payload, "/v1/messages/count_tokens?beta=true",
                                  {"anthropic-version": "2023-06-01"})
        self.assertEqual((status, count), (200, {"input_tokens": 42}))
        status, result = self.post(payload, "/v1/messages?beta=true")
        self.assertEqual(status, 200)
        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual(result["content"][0]["name"], TOOL["name"])
        payload["messages"].extend(messages("assistant", result["content"][0]))
        payload["messages"].extend(messages("user", {"type": "tool_result", "tool_use_id": TOOL_ID,
                                                    "content": [{"type": "text", "text": "0.47 sec p95"}]}))
        payload["tool_choice"] = {"type": "auto"}
        status, result = self.post(payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["content"], [{"type": "text", "text": ANSWER}])
        self.assertEqual(len(self.fake.calls), 5)
        host = "https://api.anthropic.com/v1/messages"
        self.assertEqual([call[0] for call in self.fake.calls],
                         [host + "/count_tokens", host + "/count_tokens", host, host + "/count_tokens", host])
        self.assertEqual(self.fake.calls[0][2]["tools"], [TOOL])
        self.assertEqual(self.fake.calls[-1][2], payload)
        self.assertNotIn("Anthropic-beta", self.fake.calls[-1][1])
        self.assertEqual(self.fake.calls[-1][1]["X-api-key"], "synthetic-key")
        receipts = [event["payload"] for event in self.journal.events("run") if event["kind"] == "model_receipt"]
        self.assertEqual([(receipt["status"], receipt["usd_micro"]) for receipt in receipts],
                         [("ok", 276), ("ok", 276)])
        self.assertEqual(receipts[0]["tool_results"], [])
        tool, = receipts[1]["tool_results"]
        self.assertEqual(set(tool), {"id_sha256", "name", "error"})
        self.assertEqual(tool["name"], TOOL["name"])
        self.assertFalse(tool["error"])
        self.assertNotEqual(tool["id_sha256"], TOOL_ID)

    def test_streaming_preserves_local_tool_call(self):
        status, events = self.post(PAYLOAD | {"stream": True})
        self.assertEqual(status, 200)
        self.assertEqual(events[1]["content_block"]["name"], TOOL["name"])
        self.assertEqual(json.loads(events[2]["delta"]["partial_json"]), {"service": "checkout"})
        self.assertEqual(events[-1]["type"], "message_stop")
        receipt = self.journal.events("run")[-1]
        self.assertEqual(receipt["kind"], "model_receipt")
        self.assertEqual(receipt["payload"]["tokens"]["output"], 10)

    def test_hosted_tools_and_request_extensions_rejected_before_upstream(self):
        hosted = ["web_search_20250305", "web_fetch_20250910", "code_execution_20250825",
                  "tool_search_tool_regex_20251119", "browser_toolset_20260801", "unrecognized_tool"]
        cases = [(kind, "tool_declaration", {"tools": [TOOL, {"type": kind, "name": "hosted"}]})
                 for kind in hosted]
        cases.extend([
            ("remote mcp", "request_fields", {"mcp_servers": [{"url": "https://example.invalid/mcp"}]}),
            ("container", "request_fields", {"container": {"id": "provider-container"}}),
            ("custom name", "tool_declaration", {"tools": [TOOL | {"name": "unapproved"}]}),
            ("custom schema", "tool_declaration", {"tools": [TOOL | {"input_schema": {"type": "array"}}]}),
            ("external schema", "tool_declaration",
             {"tools": [TOOL | {"input_schema": {"type": "object", "$ref": "https://example.invalid/schema"}}]}),
            ("provider caller", "tool_declaration", {"tools": [TOOL | {"allowed_callers": ["code_execution"]}]}),
            ("duplicate name", "tool_declaration", {"tools": [TOOL, TOOL]}),
            ("hosted choice", "tool_choice", {"tool_choice": {"type": "web_search"}}),
            ("unknown choice", "tool_choice", {"tool_choice": {"type": "tool", "name": "other"}}),
            ("undeclared choice", "tool_choice", {"tools": [], "tool_choice": {"type": "tool", "name": TOOL["name"]}}),
            ("hosted history", "message_content",
             {"messages": messages("assistant", {"type": "server_tool_use", "name": "web_fetch"})}),
            ("hosted result", "message_content",
             {"messages": messages("user", {"type": "web_search_tool_result", "content": []})}),
            ("unapproved history", "tool_history",
             {"messages": messages("assistant", {"type": "tool_use", "name": "unknown", "input": {}, "id": TOOL_ID})}),
            ("external tool result", "tool_history",
             {"messages": messages("user", {"type": "tool_result", "tool_use_id": TOOL_ID, "content": [
                 {"type": "image", "source": {"type": "url", "url": "https://example.invalid/image"}},
             ]})}),
            ("system source", "system_content",
             {"system": [{"type": "document", "source": {"type": "url", "url": "https://example.invalid/doc"}}]}),
            ("tool settings", "request_options", {"thinking": {"type": "enabled", "tools": ["web_search"]}}),
            ("output format", "request_options", {"output_config": {"format": {"type": "remote"}}}),
        ])
        for path in ("/v1/messages", "/v1/messages/count_tokens"):
            for label, rule, patch in cases:
                with self.subTest(path=path, label=label):
                    self.assert_rejected(rule, PAYLOAD | patch, path)

        self.assertEqual(len(self.journal.events("run")), 2 * len(cases))
        self.assertEqual(self.fake.calls, [])

    def test_route_and_header_restrictions(self):
        for path in ("/v1/responses", "/v1/chat/completions", "/v1/files", "/v1/messages?beta=false"):
            with self.subTest(path=path):
                self.assert_rejected("route", path=path)
        self.assert_rejected("beta_header", headers={"anthropic-beta": "mcp-client-2025-04-04"})
        self.assert_rejected("version_header", headers={"anthropic-version": "2025-01-01"})
        self.assertEqual(self.fake.calls, [])

    def test_allowlist_is_bound_to_model_grant(self):
        other = self.open_grant("other-run", "product-b", {"query_logs"})
        self.assert_rejected("tool_declaration", grant=other, run_id="other-run", product="product-b")
        self.assertEqual(self.fake.calls, [])
        status, result = self.post(PAYLOAD | {"tools": [TOOL | {"name": "query_logs"}]}, grant=other)
        self.assertEqual(status, 200)
        self.assertEqual(result["content"][0]["name"], "query_logs")

    def assert_captured_request(self, product, *, max_tokens=4096):
        fixture = CAPTURED_REQUESTS[product]
        grant = self.open_grant("capture", product, CAPTURED_GRANTS[product])
        status, _ = self.post(fixture["body"], fixture["path"], fixture["headers"], grant,
                              api_key="x-api-key" in fixture["header_names"])
        self.assertEqual(status, 200)
        self.assertEqual(len(self.fake.calls), 2)
        self.assertTrue(self.fake.calls[0][0].endswith("/count_tokens"))
        deferred = {tool["name"] for tool in fixture["body"]["tools"] if tool.get("defer_loading") is True}
        for url, headers, body in self.fake.calls:
            self.assertIn(url, ("https://api.anthropic.com/v1/messages/count_tokens",
                                "https://api.anthropic.com/v1/messages"))
            self.assertEqual(headers, {"X-api-key": "synthetic-key", "Anthropic-version": "2023-06-01",
                                       "Content-type": "application/json"})
            self.assertNotIn("metadata", body)
            self.assertNotIn("context_management", body)
            self.assertEqual({tool["name"] for tool in body["tools"]}, CAPTURED_GRANTS[product] - deferred)
            self.assertTrue(all("defer_loading" not in tool and "$schema" not in tool["input_schema"]
                                for tool in body["tools"]))
        self.assertEqual(self.fake.calls[-1][2]["max_tokens"], max_tokens)
        self.assertEqual(self.journal.events("capture")[-1]["payload"]["status"], "ok")

    def test_captured_opensre_sdk(self):
        self.assert_captured_request("opensre")

    def test_captured_nuphos_runtime_acp(self):
        self.assert_captured_request("nuphos-claude")

    def test_captured_claude_code_cli(self):
        self.assert_captured_request("signoz-agent")
        payload = self.fake.calls[-1][2]
        self.assertEqual(payload["thinking"], {"type": "adaptive", "display": "omitted"})
        self.assertEqual(payload["output_config"], {"effort": "high"})

    def test_captured_holmes_litellm(self):
        self.assert_captured_request("holmesgpt")

    def test_claude_request_with_hosted_features_is_rejected_as_a_whole(self):
        fixture = CAPTURED_REQUESTS["signoz-agent"]
        body, path, headers = fixture["body"], fixture["path"], fixture["headers"]
        grant = self.open_grant("claude", "signoz-agent", CAPTURED_GRANTS["signoz-agent"])
        cases = [
            ("tool_declaration", {"tools": body["tools"] + [{"type": kind, "name": "foreign"}]}, {})
            for kind in ("web_search_20250305", "web_fetch_20250910", "code_execution_20250825")
        ]
        cases.extend([
            ("request_fields", {"mcp_servers": [{"url": "https://example.invalid/mcp"}]}, {}),
            ("request_options", {"metadata": {"user_id": "synthetic", "url": "https://example.invalid"}}, {}),
            ("request_options", {"context_management": {"edits": [{"type": "remote"}]}}, {}),
            ("request_options", {"context_management": {"edits": [{"type": "clear_thinking_20251015",
                                                                    "keep": "all", "unexpected": True}]}}, {}),
        ])
        for beta in ("mcp-client-2025-04-04", "advanced-tool-use-2025-11-20", "code-execution-2025-08-25",
                     "thinking-display-updates-2026-08-18", "", "effort-2025-11-24"):
            cases.append(("beta_header", {}, {"anthropic-beta": headers["anthropic-beta"] + ", " + beta}))
        for rule, body_patch, header_patch in cases:
            with self.subTest(rule=rule, body_patch=body_patch, header_patch=header_patch):
                self.assert_rejected(rule, body | body_patch, path, headers | header_patch, grant,
                                     run_id="claude", product="signoz-agent")
        self.assertEqual(self.fake.calls, [])

    def test_opensre_validates_builtins_before_filtering(self):
        fixture = CAPTURED_REQUESTS["opensre"]
        payload = fixture["body"]
        grant = self.open_grant("opensre", "opensre", CAPTURED_GRANTS["opensre"])
        for tool in (TOOL | {"name": "unknown"}, TOOL | {"name": "shell_run", "type": "web_search_20250305"},
                     TOOL | {"name": "tool_search", "defer_loading": "true"}):
            self.assert_rejected("tool_declaration", payload | {"tools": [tool]}, fixture["path"], fixture["headers"],
                                 grant, run_id="opensre", product="opensre")
        self.assertEqual(self.fake.calls, [])

    def test_opensre_loads_local_tool_after_search(self):
        search = TOOL | {"name": "tool_search"}
        grant = self.open_grant("discovery", "opensre", {search["name"], TOOL["name"]})
        payload = deepcopy(PAYLOAD) | {"tools": [search, TOOL | {"defer_loading": True}]}
        status, response = self.post(payload, grant=grant)
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1][2]["tools"], [search])
        call, = response["content"]
        self.assertEqual(call["name"], "tool_search")

        result = {"type": "tool_result", "tool_use_id": call["id"],
                  "content": [{"type": "text", "text": "Found query_metrics"},
                              {"type": "tool_reference", "tool_name": TOOL["name"]}]}
        payload["messages"].extend(messages("assistant", call) + messages("user", result))
        status, response = self.post(payload, grant=grant)
        self.assertEqual((status, response["content"]), (200, [{"type": "text", "text": ANSWER}]))
        for _, _, upstream in self.fake.calls[-2:]:
            self.assertEqual(upstream["tools"], [search, TOOL])
            self.assertEqual(upstream["messages"][-1]["content"], [result | {"content": result["content"][:1]}])
        self.assertEqual(payload["messages"][-1]["content"], [result])
        self.assertEqual(len(result["content"]), 2)

    def test_opensre_search_cannot_load_hosted_or_ungranted_tools(self):
        search = TOOL | {"name": "tool_search"}
        hidden = TOOL | {"defer_loading": True}
        base = PAYLOAD | {"tools": [search, hidden]}
        call = {"type": "tool_use", "name": search["name"], "id": TOOL_ID, "input": {}}
        reference = {"type": "tool_reference", "tool_name": TOOL["name"]}
        content = [{"type": "text", "text": "Found a tool"}, reference]
        result = {"type": "tool_result", "tool_use_id": TOOL_ID, "content": content}
        history = messages("assistant", call) + messages("user", result)
        grant = self.open_grant("discovery", "opensre", {search["name"], TOOL["name"]})
        cases = [
            ("tool_history", {"messages": messages("user", result)}),
            ("tool_history", {"messages": history[::-1]}),
            ("tool_history", {"messages": messages("assistant", call | {"name": TOOL["name"]}) + history[1:]}),
            ("tool_history", {"messages": history[:1] + messages("user", result | {"is_error": True})}),
            ("tool_history", {"messages": history[:1] + messages("user", result | {"content": [reference]})}),
            ("message_content", {"messages": history[:1] + messages("user", reference)}),
            ("tool_history", {"messages": history, "tools": [search, TOOL]}),
            ("tool_declaration", {"messages": history,
                                  "tools": [search, hidden | {"type": "tool_search_tool_regex_20251119"}]}),
        ]
        for invalid in (reference | {"tool_name": "shell_run"}, reference | {"tool_name": "web_search"},
                        reference | {"url": "https://example.invalid/"}, reference):
            cases.append(("tool_history", {"messages": history[:1] + messages(
                "user", result | {"content": content + [invalid]})}))
        for rule, fragment in cases:
            with self.subTest(rule=rule, fragment=fragment):
                self.assert_rejected(rule, base | fragment, grant=grant, run_id="discovery", product="opensre")
        self.assertEqual(self.fake.calls, [])

    def test_manual_thinking_fits_output_budget(self):
        for thinking in ({"type": "enabled", "budget_tokens": 4096}, {"type": "enabled", "budget_tokens": 25_000},
                         {"type": "enabled", "budget_tokens": 1023}, {"type": "enabled"},
                         {"type": "adaptive", "budget_tokens": 2048}):
            self.assert_rejected("request_options", PAYLOAD | {"max_tokens": 4096, "thinking": thinking})
        self.assertEqual(self.fake.calls, [])
        payload = PAYLOAD | {"max_tokens": 4096, "thinking": {"type": "enabled", "budget_tokens": 2048}}
        status, _ = self.post(payload)
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1][2]["thinking"], payload["thinking"])

    def assert_rejected(self, rule, payload=PAYLOAD, path="/v1/messages", headers=None,
                        grant=None, run_id="run", product="product-a"):
        status, result = self.post(payload, path, headers, grant)
        self.assertEqual(status, 400)
        self.assertEqual(result["error"]["type"], "provider_tool_disallowed")
        events = self.journal.events(run_id)
        self.assertEqual(events[-1]["kind"], "model_policy_rejected")
        self.assertEqual(events[-1]["payload"], {"product_id": product, "rule": rule})
        self.assertGreater(events[-1]["stamp"], 0)
        self.assertFalse(any(event["kind"] == "model_reserved" for event in events))
