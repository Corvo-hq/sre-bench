import copy
import importlib.util
import json
from pathlib import Path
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
            "rca": "<script>alert(1)</script>\nPublic RCA.",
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


class PublicFormalResultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "web"
        self.export = Path(self.temp.name) / "approved.json"
        self.catalog = PUBLIC_CASES.read_json(PUBLIC_CASES.SITE / "data" / "mechanisms.json")
        self.pilot = PUBLIC_CASES.read_json(PUBLIC_CASES.SITE / "data" / "pilot.json")

    def build(self, data=None):
        path = None
        if data is not None:
            self.export.write_text(json.dumps(data), encoding="utf-8")
            path = self.export
        PUBLIC_CASES.build(self.output, self.catalog, self.pilot, None, path)
        return (self.output / "formal-results.html").read_text(encoding="utf-8")

    def test_default_build_has_result_route_file_and_no_scores(self):
        page = self.build()
        self.assertIn("正式結果尚未發布", page)
        self.assertNotIn("<article", page)
        for name in ("index.html", "pilot-report.html"):
            self.assertIn('href="/formal-results"', (self.output / name).read_text(encoding="utf-8"))

    def test_approved_results_render_as_text_and_allow_public_pr_links(self):
        page = self.build(APPROVED_EXPORT)
        self.assertIn("OpenSRE", page)
        self.assertIn("HolmesGPT", page)
        self.assertIn("2026/12/07 18:00", page)
        self.assertIn('href="/formal-results/report.css"', page)
        self.assertIn("診斷 正確 · 修復 驗證通過", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;\nPublic RCA.", page)
        self.assertNotIn("<script", page)
        self.assertIn('href="https://github.com/ExampleOrg/example-app/pull/27"', page)
        self.assertNotIn("正式結果尚未發布", page)
        self.assertEqual({file.name for file in self.output.glob("*result*")}, {"formal-results.html"})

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


if __name__ == "__main__":
    unittest.main()
