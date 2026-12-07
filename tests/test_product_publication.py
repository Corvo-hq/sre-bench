import importlib.util
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "public-cases.py"
RULES = ROOT / "infra" / "demo"
UTC = "2026-12-07T01:00:00Z"
DIAGNOSIS = "Catalog CPU limit: <img src=x onerror=alert(1)>"
PR = "https://github.com/Corvo-hq/sre-bench-sandbox/pull/4"


def fixture():
    return {"version": 1, "reviewed_at": UTC, "runs": [{
        "run_id": "a" * 32, "case": "R06", "lane": "lane-02", "product": "P03",
        "completed_at": UTC, "status": "completed", "trigger": "signoz-webhook",
        "diagnosis": DIAGNOSIS, "score": 2, "component": "Catalog", "mechanism": "CPU limit",
        "timing": {"rca_ms": 2000, "pr_ms": 10000, "notification_ms": None,
                   "native_delivery_ms": 410, "startup_ms": 180},
        "usage": {"input_tokens": 1900, "output_tokens": 20, "cache_write_tokens": None,
                  "cache_read_tokens": 0, "first_input_tokens": 1900, "tool_steps": 1, "usd_micros": None},
        "usage_note": "合成用量缺欄位", "pricing_at": None, "limit_reason": None,
        "pr": {"url": PR, "status": "verified", "reason": "獨立量測通過"},
        "notification": {"status": "not_applicable", "channel": None, "text": None, "score": None},
        "versions": {"product": "2.1.337", "model": "test-provider", "signoz_mcp": "pinned", "signoz": "local"},
        "coverage": {"tools": "Metrics", "sources": "SigNoz", "gaps": "合成通知缺項", "fallback": None},
    }]}


class ProductPublicationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "site"
        self.source = self.root / "products.json"

    def build(self, value=None, *, ok=True):
        argv = [sys.executable, str(SCRIPT), str(self.output)]
        if value is not None:
            self.source.write_text(json.dumps(value))
            argv.extend(("--product-results", str(self.source)))
        process = subprocess.run(argv, capture_output=True, text=True)
        if ok:
            self.assertEqual(process.returncode, 0, process.stderr)
        else:
            self.assertEqual(process.returncode, 1, process.stderr)
        return process

    def test_render_default_and_reviewed_failures_with_unknown_usage(self):
        self.build()
        published = self.output / "product-results.json"
        self.assertEqual(json.loads(published.read_text())["runs"], [])
        data = fixture()
        failed = deepcopy(data["runs"][0])
        failed.update(run_id="b" * 32, completed_at="2026-12-07T00:59:00Z", status="rca_timeout",
                      diagnosis=None, score=None, component=None, mechanism=None,
                      limit_reason="已到共同 RCA 截止")
        data["runs"].insert(0, failed)
        self.build(data)
        result = json.loads(published.read_text())["runs"]
        self.assertEqual([row["status"] for row in result], ["completed", "rca_timeout"])
        self.assertEqual(result[0]["diagnosis"], DIAGNOSIS)
        self.assertIsNone(result[0]["usage"]["usd_micros"])
        self.assertNotIn(DIAGNOSIS, (self.output / "index.html").read_text())

    def test_invalid_payload_does_not_replace_published_file(self):
        self.build(fixture())
        published = self.output / "product-results.json"
        original = published.read_bytes()
        for change in ({"pr": {"url": "javascript:alert(1)", "status": "verified", "reason": None}},
                       {"secret": "demo-fixture"}, {"case": "holdout-private"}, {"track": "demo-v1"},
                       {"usage_note": None}, {"diagnosis": "x" * 12_001}):
            with self.subTest(change=tuple(change)):
                data = fixture()
                data["runs"][0].update(change)
                self.build(data, ok=False)
                self.assertEqual(published.read_bytes(), original)

    def listen(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_both_origins_share_reviewed_artifact_and_console_requires_access(self):
        try:
            import jwt
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest("Demo origin JWT dependencies are unavailable")
        self.build(fixture())
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        issuer = "https://example.invalid"
        env = {"DEMO_HOSTS": json.dumps({"demo.test": "demo", "shop.test": "shop_1"}),
               "DEMO_LINKS": "{}", "ACCESS_ISSUER": issuer,
               "ACCESS_AUDIENCES": json.dumps({"demo": "demo-aud", "shop_1": "shop-aud"}),
               "DEMO_PRODUCT_RESULTS_DIR": str(self.output)}
        spec = importlib.util.spec_from_file_location("publication_test_server", RULES / "server.py")
        demo = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, env), patch.object(sys, "path", [str(RULES), *sys.path]):
            spec.loader.exec_module(demo)
        demo.ACCESS_KEYS = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key()))

        def headers(host, aud, email="viewer@corvoai.io"):
            signed = jwt.encode({"aud": aud, "iss": issuer, "email": email,
                                 "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, key,
                                algorithm="RS256", headers={"kid": "fake"})
            return {"Host": host, "Cf-Access-Jwt-Assertion": signed}

        class Cases(SimpleHTTPRequestHandler):
            def __init__(case, *args):
                super().__init__(*args, directory=str(self.output))

            def log_message(self, *_):
                pass

        demo_origin = self.listen(demo.Handler)
        cases_origin = self.listen(Cases)
        with urlopen(cases_origin + "/product-results.json", timeout=3) as report:
            expected = json.load(report)
        valid = headers("demo.test", "demo-aud")
        request = Request(demo_origin + "/api/product-results", headers=valid)
        with urlopen(request, timeout=3) as console:
            self.assertEqual(json.load(console), expected)
        with urlopen(Request(demo_origin + "/product-results.js", headers=valid), timeout=3) as console:
            self.assertEqual(console.read(), (self.output / "product-results.js").read_bytes())
        for params, status in (({"Host": "demo.test"}, 403), (headers("demo.test", "shop-aud"), 403),
                               (headers("demo.test", "demo-aud", "outsider@example.invalid"), 403),
                               (headers("shop.test", "shop-aud"), 404)):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(demo_origin + "/api/product-results", headers=params), timeout=3)
            self.assertEqual(error.exception.code, status)
            error.exception.close()
        (self.output / "product-results.json").unlink()
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 503)
        error.exception.close()

    @unittest.skipUnless(shutil.which("node"), "Node is unavailable")
    def test_shared_renderer_uses_text_and_shows_latest_only_on_console(self):
        data = fixture()
        data["runs"].append({**data["runs"][0], "run_id": "c" * 32, "status": "validation_failed"})
        self.build(data)
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const check = require('node:assert/strict');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const script = fs.readFileSync(process.argv[1], 'utf8');
function element(tag) {
  return {tag, children: [], append(child) { this.children.push(child); },
    replaceChildren() { this.children = []; },
    set innerHTML(value) { throw Error('Unsafe markup sink'); }};
}
async function render(latest) {
  const root = element('div');
  root.dataset = {productResults: '/fake', latest: String(latest)};
  await vm.runInNewContext(script, {
    document: {querySelector: () => root, createElement: element},
    fetch: async () => ({ok: true, json: async () => data}),
  });
  const articles = root.children.filter(child => child.tag === 'article');
  check.equal(articles.length, latest ? 1 : 2);
  const page = JSON.stringify(root);
  check(page.includes('Claude Code ＋ SigNoz MCP'));
  check(page.includes('CPU limit: <img src=x onerror=alert(1)>'));
  check(page.includes('未知'));
  check(page.includes('獨立驗證通過'));
}
(async () => { await render(false); await render(true); })().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
        process = subprocess.run(
            ["node", "-e", script, str(self.output / "product-results.js"), str(self.output / "product-results.json")],
            capture_output=True, text=True,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
