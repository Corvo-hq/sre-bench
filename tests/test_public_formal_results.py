import copy
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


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


if __name__ == "__main__":
    unittest.main()
