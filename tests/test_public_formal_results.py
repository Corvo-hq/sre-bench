import copy
from datetime import datetime, timezone
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness.gateway import Budget, ProductBudgetLimit, SONNET, Usage
from harness.product_results import load_events, product_outcome, project
from harness.storage import Journal


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "public-cases.py"
SPEC = importlib.util.spec_from_file_location("public_cases", SCRIPT)
PUBLIC_CASES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PUBLIC_CASES)

APPROVED_EXPORT = {
    "schema_version": 1,
    "status": "approved",
    "published_at": "2026-12-07T10:00:00Z",
    "results": [
        {
            "product_id": "opensre",
            "case_id": "R06",
            "diagnosis": "correct",
            "repair": "verified",
            "rca": "<script>alert(1)</script>\nproduct-catalog CPU throttling raised checkout latency.",
            "pr_url": "https://github.com/ExampleOrg/example-app/pull/27",
        },
        {
            "product_id": "holmesgpt",
            "case_id": "case_" + "a" * 32,
            "diagnosis": "not_scored",
            "repair": "not_attempted",
            "rca": "Second public RCA.",
            "pr_url": None,
        },
    ],
}


FORMAL_ROUND = {
    **APPROVED_EXPORT["results"][0],
    "round": 1,
    "outcome": "submitted",
    "completed_at": "2026-12-07T09:06:10.123Z",
    "timing": {"rca_ms": 71_234},
    "usage": {"input_tokens": 20_000, "output_tokens": 300, "cache_write_tokens": 0,
              "cache_read_tokens": 500, "usd_micros": 123_456},
    "pricing_at": "2026-12-01T00:00:00Z",
    "missing_reasons": {},
}
ROUND_EXPORT = {**APPROVED_EXPORT, "schema_version": 2, "results": [FORMAL_ROUND]}
INCOMPLETE_ROUND = FORMAL_ROUND | {
    "round": 2,
    "outcome": "rca_timeout",
    "rca": None,
    "diagnosis": "not_scored",
    "repair": "not_attempted",
    "pr_url": None,
    "completed_at": "2026-12-07T09:40:10Z",
    "timing": {"rca_ms": None},
    "usage": FORMAL_ROUND["usage"] | {"output_tokens": None, "usd_micros": None},
    "pricing_at": None,
    "missing_reasons": {
        "timing.rca_ms": "rca_timeout",
        "usage.output_tokens": "upstream_interrupted",
        "usage.usd_micros": "receipt_missing",
    },
}
BUDGET_ROUND = FORMAL_ROUND | {
    "round": 3,
    "outcome": "budget_exhausted",
    "budget_exhausted_at": "2026-12-07T09:05:58Z",
    "diagnosis": "incorrect",
    "rca": "Submitted before the model budget was exhausted.",
    "pr_url": None,
    "repair": "not_attempted",
}


DEMO_EXPORT = {**APPROVED_EXPORT, "results": [
    {"product_id": "opensre", "status": "completed", "observed_at": "2026-12-07T10:00:00.123+00:00",
     "summary": "product-catalog CPU throttling raised checkout latency."},
]}
UNSAFE_TEXT = (
    ("sre-bench-lane-01", "lane identifier"),
    ('srebench_lane="lane-02"', "lane identifier"),
    ("sre-bench-cpu", "internal resource name"),
    ("sre-bench-lifecycle", "internal resource name"),
    ("sre-bench-runtime-state", "internal resource name"),
    ("SRE_BENCH_RUNTIME_STATE", "internal resource name"),
    ("gke-sre-bench-k656-abcd", "internal resource name"),
    ("sre‐bench‐quote‐proxy", "internal resource name"),
    ("catalog.default.svc.cluster.local.", "cluster DNS"),
    ("product-catalog.default.svc:3550", "cluster DNS"),
    ("https://checkout.default.svc./health", "cluster DNS"),
    ("metadata.google.internal", "cluster DNS"),
    ("http://10.16.4.23:8080", "private IPv4 address"),
    ("token: synthetic credential", "telemetry redaction rule"),
    ("Authorization: Bearer sample-fixture-value", "telemetry redaction rule"),
    ("password=sample test value", "telemetry redaction rule"),
    ("passwd sample test value", "telemetry redaction rule"),
    ("operator@example.test", "telemetry redaction rule"),
    ('srebench_case_id="R06"', "case identifier or label"),
    ("case_" + "b" * 32, "case identifier or label"),
    ("flagd-config", "injection label or name"),
    ("catalog-cpu-cap", "injection name"),
    ("catalog_cpu_cap", "injection name"),
    ("CATALOG_cpu-cap", "injection name"),
)


class PublicFormalResultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "web"
        self.export = Path(self.temp.name) / "approved.json"
        self.catalog = PUBLIC_CASES.read_json(PUBLIC_CASES.SITE / "data" / "mechanisms.json")
        self.pilot = PUBLIC_CASES.read_json(PUBLIC_CASES.SITE / "data" / "pilot.json")

    def build(self, data=None, demo=None):
        demo_export = self.export.with_name("demo.json")
        if data is not None:
            self.export.write_text(json.dumps(data), encoding="utf-8")
        if demo is not None:
            demo_export.write_text(json.dumps(demo), encoding="utf-8")
        PUBLIC_CASES.build(self.output, self.catalog, self.pilot, None,
                           self.export if data is not None else None,
                           demo_export if demo is not None else None)
        return (self.output / "formal-results.html").read_text(encoding="utf-8")

    def project_fixture(self, *, guard_cutoff=True, in_flight=False, retained=False, harness_failure=False):
        pricing = "2026-12-01T00:00:00Z"
        base = datetime(2026, 12, 7, 9, tzinfo=timezone.utc).timestamp()
        stamps = iter(base + i for i in range(100))
        journal = Journal(self.export.with_name("journal.sqlite"), clock=lambda: next(stamps))
        budget = Budget(journal)
        budget.update_cloud(0, 0, inventory={"hourly_usd": "0"})
        budget.start_product_round("run")
        journal.append("run", "product_version_verified", product="P04")
        journal.append("run", "inject", mechanism="R06", started=base)
        journal.append("run", "qualified", breach_start=base + 1)
        journal.append("run", "product_alert_trigger", reference_at="2026-12-07T09:00:02Z")
        if retained:
            journal.append("run", "product_diagnosis_retained", artifact="private-answer.txt")
        if in_flight:
            settled = budget.reserve("run", SONNET, 10, 1, product_id="holmesgpt")
            budget.finish(settled, "upstream-early", Usage(10, 1), "ok", product_id="holmesgpt")
        request = budget.reserve("run", SONNET, 666_600, 1, product_id="holmesgpt")
        if not in_flight:
            budget.finish(request, "upstream", Usage(666_600, 1), "ok", product_id="holmesgpt")
        if guard_cutoff:
            with self.assertRaises(ProductBudgetLimit):
                budget.reserve("run", SONNET, 62, 1, product_id="holmesgpt")
            journal.append("run", "product_investigation_budget_exhausted")
        elif harness_failure:
            journal.append("run", "product_investigation_harness_failed", reason="cloud_sample_unavailable")
        else:
            journal.append("run", "product_investigation_failed", reason="RuntimeError")
        if in_flight:
            budget.finish(request, "upstream", Usage(4, 1), "ok", product_id="holmesgpt")
        journal.append("run", "product_cli_diagnostics", stderr_tail="private stderr marker")
        journal.append("run", "post_cleanup_health")
        journal.append("run", "pilot_lease_released")
        events = load_events(journal.path, "run")
        return (None if harness_failure else project(events, 1, pricing_at=pricing)), events

    def test_model_guard_cutoff_projects_into_site_without_private_fields(self):
        row, events = self.project_fixture()
        cutoff = next(event["payload"] for event in events if event["kind"] == "model_budget_rejected")
        self.assertEqual(product_outcome(events), {"outcome": "budget_exhausted",
                                                  "budget_exhausted_at": cutoff["budget_exhausted_at"]})
        self.assertEqual(row["budget_exhausted_at"], cutoff["budget_exhausted_at"])
        self.assertEqual(row["usage"]["usd_micros"], 1_999_815)
        self.assertEqual(row["missing_reasons"], {"timing.rca_ms": "budget_exhausted"})
        self.assertEqual(row["diagnosis"], "not_scored")
        self.assertIsNone(row["rca"])
        page = self.build({"schema_version": 2, "status": "approved",
                           "published_at": "2026-12-07T10:00:00Z", "results": [row]})
        self.assertIn("額度截止", page)
        self.assertNotIn("private stderr marker", page)
        self.assertNotIn("private stderr marker", json.dumps(row))

    def test_draft_keeps_rca_timing_and_counts_admitted_calls_settled_after_cutoff(self):
        row, events = self.project_fixture(in_flight=True, retained=True)
        self.assertEqual(row["outcome"], "budget_exhausted")
        self.assertIsNone(row["rca"])
        self.assertGreater(row["timing"]["rca_ms"], 0)
        self.assertEqual(row["usage"], {"input_tokens": 14, "output_tokens": 2, "cache_write_tokens": 0,
                                        "cache_read_tokens": 0, "usd_micros": 72})
        self.assertEqual(row["missing_reasons"], {})
        reviewed = {"diagnosis": "correct", "repair": "not_attempted", "rca": "Catalog CPU throttling raised latency.",
                    "pr_url": None}
        with self.assertRaisesRegex(ValueError, "reviewed RCA text"):
            project(events, 1, pricing_at=row["pricing_at"], reviewed=reviewed | {"rca": None})
        approved = project(events, 1, pricing_at=row["pricing_at"], reviewed=reviewed)
        self.build({"schema_version": 2, "status": "approved",
                    "published_at": "2026-12-07T10:00:00Z", "results": [approved]})

    def test_harness_budget_unavailability_is_private_and_cannot_be_projected_as_a_result(self):
        _, events = self.project_fixture(guard_cutoff=False, harness_failure=True)
        self.assertEqual(product_outcome(events), {"outcome": "harness_error"})
        with self.assertRaisesRegex(ValueError, "requires a rerun"):
            project(events, 1, pricing_at="2026-12-01T00:00:00Z")

    def test_cli_failure_without_guard_cutoff_remains_no_rca(self):
        row, events = self.project_fixture(guard_cutoff=False)
        self.assertEqual(row["outcome"], "no_rca")
        self.assertEqual(product_outcome(events), {"outcome": "no_rca"})
        self.assertNotIn("budget_exhausted_at", row)

    def test_default_build_has_result_route_file_and_no_scores(self):
        page = self.build()
        self.assertIn("正式結果尚未發布", page)
        self.assertNotIn("<article", page)
        self.assertEqual(json.loads((self.output / "product-results.json").read_bytes()), [])
        for name in ("index.html", "pilot-report.html"):
            self.assertIn('href="/formal-results"', (self.output / name).read_text(encoding="utf-8"))

    def test_approved_results_render_as_text_and_allow_public_pr_links(self):
        page = self.build(APPROVED_EXPORT, DEMO_EXPORT)
        self.assertIn("OpenSRE", page)
        self.assertIn("HolmesGPT", page)
        self.assertIn("2026/12/07 18:00", page)
        self.assertIn('href="/formal-results/report.css"', page)
        self.assertIn("診斷 正確 · 修復 驗證通過", page)
        self.assertIn("<dt>告警至診斷</dt><dd>未知</dd>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("product-catalog CPU throttling raised checkout latency.", page)
        self.assertIn("case_" + "a" * 32, page)
        self.assertNotIn("<script", page)
        self.assertIn('href="https://github.com/ExampleOrg/example-app/pull/27"', page)
        self.assertNotIn("正式結果尚未發布", page)
        summary = self.output / "product-results.json"
        self.assertEqual(json.loads(summary.read_bytes()), DEMO_EXPORT["results"])
        checksums = json.loads((self.output / "result-checksums.json").read_bytes())
        self.assertEqual(checksums, {
            name: sha256((self.output / name).read_bytes()).hexdigest()
            for name in ("formal-results.html", "product-results.json")
        })

    def test_public_names_and_diagnostic_prose_survive_the_scan(self):
        snapshot = copy.deepcopy(APPROVED_EXPORT)
        summary = "The catalog CPU cap raised checkout latency at api.svc.example.org."
        snapshot["results"][0]["rca"] = summary
        snapshot["results"][0]["pr_url"] = "https://github.com/Corvo-hq/sre-bench/pull/21"
        demo = copy.deepcopy(DEMO_EXPORT)
        demo["results"][0]["summary"] = summary
        self.assertIn(summary, self.build(snapshot, demo))
        self.assertEqual(json.loads((self.output / "product-results.json").read_bytes()), demo["results"])

    def test_bad_export_is_rejected_before_writing_the_site(self):
        invalid_exports = []
        for change in ({"status": "draft"}, {"schema_version": True}, {"raw_journal": "private"},
                       {"published_at": "2026-04-31T09:00:00Z"}, {"results": []}):
            invalid_exports.append(APPROVED_EXPORT | change)
        for change in ({"gold_label": "private"}, {"diagnosis": "unreviewed"}, {"product_id": "unknown"},
                       {"case_id": "<img src=x>"}, {"pr_url": "javascript:alert(1)"},
                       {"pr_url": "https://github.com.evil.invalid/O/R/pull/2"},
                       {"pr_url": "https://github.com/O/R/pull/2?token=example"}):
            invalid = copy.deepcopy(APPROVED_EXPORT)
            invalid["results"][0].update(change)
            invalid_exports.append(invalid)
        invalid_exports.append(APPROVED_EXPORT | {"results": [APPROVED_EXPORT["results"][0]] * 2})
        for index, snapshot in enumerate(invalid_exports):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.build(snapshot)
            self.assertFalse(self.output.exists())

    def test_sensitive_text_fails_in_both_exports_without_echoing_values(self):
        for value, category in UNSAFE_TEXT:
            with self.subTest(category=category, field="rca"):
                snapshot = copy.deepcopy(APPROVED_EXPORT)
                snapshot["results"][1]["rca"] = "Diagnostic sample. " * 200 + "\n" + value
                with self.assertRaisesRegex(ValueError, f"row 2 rca: {category}$") as failure:
                    self.build(snapshot)
                self.assertNotIn(value, str(failure.exception))
                self.assertFalse(self.output.exists())
            with self.subTest(category=category, field="summary"):
                snapshot = copy.deepcopy(DEMO_EXPORT)
                snapshot["results"][0]["summary"] = f"Observation.\n{value}"
                with self.assertRaisesRegex(ValueError, f"row 1 summary: {category}$"):
                    self.build(APPROVED_EXPORT, snapshot)
                self.assertFalse(self.output.exists())

    def test_canonical_pr_link_cannot_carry_an_injection_name(self):
        snapshot = copy.deepcopy(APPROVED_EXPORT)
        snapshot["results"][0]["pr_url"] = "https://github.com/example/catalog-cpu-cap/pull/5"
        with self.assertRaisesRegex(ValueError, "row 1 pr_url: injection name$"):
            self.build(snapshot)
        self.assertFalse(self.output.exists())

    def test_demo_export_requires_approval_whitelisted_fields_and_valid_utc_times(self):
        row = DEMO_EXPORT["results"][0]
        for snapshot in (
            DEMO_EXPORT["results"],
            DEMO_EXPORT | {"status": "draft"},
            DEMO_EXPORT | {"published_at": "2026-12-07T10:00:00+08:00"},
            DEMO_EXPORT | {"results": [row | {"raw_journal": "sample"}]},
            DEMO_EXPORT | {"results": [row | {"observed_at": "2026-12-07T10:00:00"}]},
            DEMO_EXPORT | {"results": [row | {"observed_at": "2026-12-07T10:00:00+08:00"}]},
            DEMO_EXPORT | {"results": [row | {"observed_at": "2026-02-29T10:00:00Z"}]},
        ):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                self.build(demo=snapshot)
            self.assertFalse(self.output.exists())

    def test_cli_fails_without_emitting_the_sensitive_value(self):
        snapshot = copy.deepcopy(DEMO_EXPORT)
        snapshot["results"][0]["summary"] = "token=synthetic-build-fixture"
        self.export.write_text(json.dumps(snapshot), encoding="utf-8")
        run = subprocess.run([sys.executable, str(SCRIPT), str(self.output), "--demo-results", str(self.export)],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        self.assertIn("row 1 summary: telemetry redaction rule", run.stderr)
        self.assertNotIn("synthetic-build-fixture", run.stderr)
        self.assertFalse(self.output.exists())

    def test_multiple_formal_rounds_render_in_the_shared_report(self):
        other_product = FORMAL_ROUND | {"product_id": "signoz-agent", "timing": {"rca_ms": 0},
                                       "usage": FORMAL_ROUND["usage"] | {"usd_micros": 0}}
        page = self.build(ROUND_EXPORT | {"results": [INCOMPLETE_ROUND, other_product, FORMAL_ROUND]}, DEMO_EXPORT)
        self.assertIn("<div data-public-formal-results>", page)
        self.assertIn("Claude Code ＋ SigNoz MCP", page)
        self.assertLess(page.index("R06 · 第 1 輪"), page.index("R06 · 第 2 輪"))
        for expected in ("2026/12/07 17:06", "2026/12/07 17:40", "71.234 秒", "0.000 秒",
                         "<dt>輸入 tokens</dt><dd>20,000</dd>", "<dt>輸出 tokens</dt><dd>300</dd>",
                         "<dt>快取寫入 tokens</dt><dd>0</dd>", "<dt>快取讀取 tokens</dt><dd>500</dd>",
                         "<dt>告警至診斷</dt><dd>未知（診斷逾時）</dd>",
                         "<dt>輸出 tokens</dt><dd>未知（上游中斷，未取得用量回執）</dd>",
                         "0.123456 USD", "<dt>模型費用</dt><dd>未知（缺少 gateway 用量回執）</dd>", "0.000000 USD",
                         "<dt>費率日期（UTC）</dt><dd>2026-12-01</dd>"):
            with self.subTest(expected=expected):
                self.assertIn(expected, page)
        self.assertEqual(json.loads((self.output / "product-results.json").read_bytes()), DEMO_EXPORT["results"])

    def test_outcomes_distinguish_missing_rca_from_scored_rca(self):
        for outcome, label in (("no_rca", "未產出 RCA"), ("rca_timeout", "診斷逾時"),
                               ("trigger_failed", "告警觸發失敗"), ("budget_exhausted", "額度截止")):
            row = INCOMPLETE_ROUND | {
                "outcome": outcome,
                "missing_reasons": INCOMPLETE_ROUND["missing_reasons"] | {"timing.rca_ms": outcome},
            }
            if outcome == "budget_exhausted":
                row["budget_exhausted_at"] = BUDGET_ROUND["budget_exhausted_at"]
            del row["rca"]
            with self.subTest(outcome=outcome):
                page = self.build(ROUND_EXPORT | {"results": [row]})
                self.assertIn(f"<strong>{label}</strong>", page)
                self.assertIn("<p>無 RCA</p>", page)
                self.assertIn("診斷 未評分", page)
                self.assertNotIn("<details>", page)

        page = self.build(ROUND_EXPORT | {"results": [FORMAL_ROUND | {"diagnosis": "incorrect"}, BUDGET_ROUND]})
        submitted, cutoff = page.split('<article class="panel result-card">')[1:]
        self.assertIn("<strong>已提交 RCA</strong>", submitted)
        self.assertIn("診斷 錯誤", submitted)
        self.assertNotIn("額度截止", submitted)
        self.assertIn("<strong>額度截止</strong>", cutoff)
        self.assertIn('<time datetime="2026-12-07T09:05:58Z">2026-12-07T09:05:58Z</time>', cutoff)
        self.assertIn("用量與費用涵蓋截止前已受理的請求", cutoff)
        self.assertIn("0.123456 USD", cutoff)
        self.assertIn("診斷 錯誤", cutoff)
        self.assertIn("<details>", cutoff)
        self.assertIn(BUDGET_ROUND["rca"], cutoff)

    def test_v2_rejects_invalid_outcomes_cutoff_times_rca_and_reasons(self):
        changes = (
            (FORMAL_ROUND, {"outcome": "token=example"}, "outcome"),
            (FORMAL_ROUND, {"outcome": []}, "outcome"),
            (FORMAL_ROUND, {"rca": None}, "rca"),
            (FORMAL_ROUND, {"rca": ""}, "rca"),
            (FORMAL_ROUND, {"outcome": "no_rca"}, "rca"),
            (INCOMPLETE_ROUND, {"diagnosis": "incorrect"}, "rca"),
            (FORMAL_ROUND, {"budget_exhausted_at": None}, "budget_exhausted_at"),
            (FORMAL_ROUND, {"outcome": "budget_exhausted"}, "budget_exhausted_at"),
            (BUDGET_ROUND, {"budget_exhausted_at": "2026-12-07T09:00:00+08:00"}, "budget_exhausted_at"),
            (BUDGET_ROUND, {"budget_exhausted_at": "2026-12-07T09:07:00Z"}, "budget_exhausted_at"),
            (FORMAL_ROUND, {"pricing_at": "2026-12-07T09:07:00Z"}, "pricing_at"),
            (FORMAL_ROUND, {"missing_reasons": {"usage.input_tokens": "receipt_missing"}}, "missing_reasons"),
            (INCOMPLETE_ROUND, {"missing_reasons": {}}, "missing_reasons.timing.rca_ms"),
        )
        for base, change, field in changes:
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, f"row 1 {field}$") as failure:
                    self.build(ROUND_EXPORT | {"results": [base | change]})
                self.assertNotIn("token=example", str(failure.exception))
                self.assertFalse(self.output.exists())

    def test_timeout_rca_requires_a_measured_latency_and_trigger_failure_rejects_rca(self):
        cases = (
            INCOMPLETE_ROUND | {"rca": "Unmeasured RCA."},
            FORMAL_ROUND | {"outcome": "trigger_failed"},
        )
        for row in cases:
            with self.subTest(outcome=row["outcome"]), self.assertRaisesRegex(ValueError, r"row 1 rca$"):
                self.build(ROUND_EXPORT | {"results": [row]})
            self.assertFalse(self.output.exists())

        late = FORMAL_ROUND | {"outcome": "rca_timeout", "timing": {"rca_ms": 602_345}}
        page = self.build(ROUND_EXPORT | {"results": [late]})
        self.assertIn("<strong>診斷逾時</strong>", page)
        self.assertIn("602.345 秒", page)
        self.assertIn("<details>", page)
        self.assertIn("product-catalog CPU throttling raised checkout latency.", page)

    def test_missing_reasons_must_match_the_outcome_and_rca_presence(self):
        for group, key, invalid in (
            ("timing", "rca_ms", ("no_rca", "rca_timeout", "trigger_failed", "budget_exhausted")),
            ("usage", "output_tokens", ("rca_timeout", "trigger_failed", "budget_exhausted")),
        ):
            field = f"{group}.{key}"
            row = FORMAL_ROUND | {group: FORMAL_ROUND[group] | {key: None}}
            for reason in invalid:
                with self.subTest(field=field, reason=reason), self.assertRaisesRegex(
                    ValueError, rf"row 1 missing_reasons\.{group}\.{key}$"
                ):
                    self.build(ROUND_EXPORT | {"results": [row | {"missing_reasons": {field: reason}}]})
                self.assertFalse(self.output.exists())

        timeout = INCOMPLETE_ROUND | {
            "missing_reasons": INCOMPLETE_ROUND["missing_reasons"] | {"usage.output_tokens": "trigger_failed"},
        }
        with self.assertRaisesRegex(ValueError, r"row 1 missing_reasons\.usage\.output_tokens$"):
            self.build(ROUND_EXPORT | {"results": [timeout]})
        self.assertFalse(self.output.exists())

        submitted = FORMAL_ROUND | {
            "timing": {"rca_ms": None},
            "usage": FORMAL_ROUND["usage"] | {"output_tokens": None},
            "missing_reasons": {"timing.rca_ms": "no_reference_alert", "usage.output_tokens": "receipt_missing"},
        }
        page = self.build(ROUND_EXPORT | {"results": [submitted]})
        self.assertIn("未知（無共同參考告警）", page)
        self.assertIn("未知（缺少 gateway 用量回執）", page)

    def test_each_unknown_measurement_has_its_own_allowlisted_reason(self):
        for group, values in (("timing", FORMAL_ROUND["timing"]), ("usage", FORMAL_ROUND["usage"])):
            for key in values:
                field = f"{group}.{key}"
                row = INCOMPLETE_ROUND | {
                    "timing": {"rca_ms": None},
                    "usage": FORMAL_ROUND["usage"],
                    "pricing_at": FORMAL_ROUND["pricing_at"],
                }
                row[group] = row[group] | {key: None}
                for code, label in PUBLIC_CASES.FORMAL_MISSING_REASONS[group].items():
                    with self.subTest(field=field, code=code):
                        reasons = {"timing.rca_ms": "no_reference_alert", field: code}
                        outcome = code if code in ("rca_timeout", "trigger_failed", "budget_exhausted") else "no_rca"
                        result = row | {"outcome": outcome, "missing_reasons": reasons}
                        if outcome == "budget_exhausted":
                            result["budget_exhausted_at"] = BUDGET_ROUND["budget_exhausted_at"]
                        page = self.build(ROUND_EXPORT | {"results": [result]})
                        self.assertIn(f"未知（{label}）", page)
        for invalid in ("budget_exhausted", "token=example", {"raw": "token=example"}, None):
            reasons = INCOMPLETE_ROUND["missing_reasons"] | {"usage.output_tokens": invalid}
            row = INCOMPLETE_ROUND | {"missing_reasons": reasons}
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, r"row 1 missing_reasons\.usage\.output_tokens$"
            ) as failure:
                self.build(ROUND_EXPORT | {"results": [row]})
            self.assertNotIn("token=example", str(failure.exception))

    def test_invalid_formal_rounds_fail_without_echoing_values_or_publishing_files(self):
        changes = [
            ({"round": 0}, "round"),
            ({"round": True}, "round"),
            ({"completed_at": "2026-12-08T00:00:00Z"}, "completed_at"),
            ({"completed_at": "2026-12-07T09:00:00+08:00"}, "completed_at"),
            ({"pricing_at": None}, "pricing_at"),
            ({"timing": {}}, "timing fields"),
            ({"timing": {"rca_ms": 86_400_001}}, "timing.rca_ms"),
            ({"usage": FORMAL_ROUND["usage"] | {"raw_receipt": "token=example"}}, "usage fields"),
        ]
        for value in (-1, 0.5, float("nan"), float("inf"), True, "token=example", 1_000_000_001):
            changes.append(({"usage": FORMAL_ROUND["usage"] | {"input_tokens": value}}, "usage.input_tokens"))
        for change, field in changes:
            with self.subTest(change=change):
                invalid = FORMAL_ROUND | change
                with self.assertRaisesRegex(ValueError, f"row 1 {field}$") as failure:
                    self.build(ROUND_EXPORT | {"results": [invalid]})
                self.assertNotIn("token=example", str(failure.exception))
                self.assertFalse(self.output.exists())

    def test_v2_requires_the_public_shape_and_applies_existing_prose_rules(self):
        for row, message in (
            (APPROVED_EXPORT["results"][0], "public formal-result fields"),
            (FORMAL_ROUND | {"run_id": "a" * 32}, "public formal-result fields"),
            (FORMAL_ROUND | {"rca": "A witness reported a password=synthetic fixture"}, "telemetry redaction rule"),
            (FORMAL_ROUND | {"pr_url": "https://github.com/example/catalog-cpu-cap/pull/5"}, "injection name"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.build(ROUND_EXPORT | {"results": [row]})
            self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ValueError, "duplicate public formal-result record"):
            self.build(ROUND_EXPORT | {"results": [FORMAL_ROUND, FORMAL_ROUND | {"rca": "Alternate RCA"}]})
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
