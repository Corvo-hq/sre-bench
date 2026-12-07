"""Exercise parity verification with its own synthetic trace and the pinned Collector."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import verify_observability as verification
from observability import COLLECTOR, otlp_configuration
from render import ROOT
from telemetry_redaction import scrub


TRACE_ID = "2" * 32
STAMP = 1_800_000_000_000_000_000
DIAGNOSTIC = "product-catalog timeout customer_name=Fixture Person; passwd synthetic value; HTTP 504"
REDACTED = "product-catalog timeout [redacted field]; [redacted field]; HTTP 504"


class ParityTests(unittest.TestCase):
    def test_signoz_looks_up_span_by_trace_name_and_lane(self):
        with patch.object(verification, "clickhouse", return_value="") as clickhouse:
            verification.signoz("lane-01", "lane-02", "synthetic-probe", TRACE_ID, STAMP)

        trace_queries = [query for (query,), _ in clickhouse.call_args_list
                         if "FROM signoz_traces.distributed_signoz_index_v3" in query]
        self.assertEqual(len(trace_queries), 2)
        for lane, query in zip(("lane-01", "lane-02"), trace_queries, strict=True):
            self.assertIn(f"trace_id = '{TRACE_ID}'", query)
            self.assertIn(f"resources_string['srebench.lane'] = '{lane}'", query)
            self.assertIn("AND name = 'baseline.parity'", query)
            self.assertNotIn("probe_id", query)

    def test_masks_unquoted_values_and_whitespace_separated_credentials(self):
        self.assertEqual(scrub(DIAGNOSTIC), REDACTED)
        self.assertEqual(scrub("timeout customer_name=Fixture Person"), "timeout [redacted field]")
        self.assertEqual(scrub("passwd synthetic\nproduct-catalog timeout"),
                         "[redacted field]\nproduct-catalog timeout")
        self.assertEqual(scrub('password="synthetic two words" HTTP 504'), "[redacted field] HTTP 504")
        for key in ("PASSWORD", "passwd", "secret", "token"):
            with self.subTest(key=key):
                self.assertEqual(scrub(f"timeout {key} synthetic value"), "timeout [redacted field]")

    @unittest.skipUnless(os.environ.get("SRE_BENCH_TEST_COLLECTOR") == "1", "Pinned Collector smoke is opt-in")
    def test_actual_parity_span_survives_collector_rules(self):
        with patch.object(verification, "in_cluster", return_value={}) as send:
            verification.emit("lane-01", "synthetic-probe", TRACE_ID, STAMP)
        probe = send.call_args.args[-1]
        span = probe["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        span["status"]["message"] = DIAGNOSTIC

        # Keep the deployment's trace processors and substitute offline file input and output.
        config = otlp_configuration("lane-01")
        trace_pipeline = config["service"]["pipelines"]["traces"]
        trace_pipeline.update(receivers=["otlpjsonfile"], exporters=["file"])
        config["service"]["pipelines"] = {"traces": trace_pipeline}
        config["receivers"] = {"otlpjsonfile": {"include": ["/data/probe.jsonl"], "start_at": "beginning"}}
        config["exporters"] = {"file": {"path": "/data/output.jsonl", "flush_interval": "100ms"}}
        config["service"]["telemetry"] = {"logs": {"level": "warn"}}
        image = json.loads((ROOT / "images.json").read_text())[COLLECTOR]
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "probe.jsonl").write_text(json.dumps(probe) + "\n")
            (path / "collector.yaml").write_text(yaml.safe_dump(config))
            container = subprocess.check_output([
                "docker", "run", "--detach", "--rm", "--pull", "never", "--network", "none",
                "--user", f"{os.getuid()}:{os.getgid()}", "--volume", f"{path}:/data",
                image, "--config=/data/collector.yaml",
            ], text=True, timeout=30).strip()
            try:
                output = path / "output.jsonl"
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    line, separator, _ = (output.read_text() if output.exists() else "").partition("\n")
                    if separator:
                        [batch] = json.loads(line)["resourceSpans"]
                        break
                    time.sleep(0.1)
                else:
                    logs = subprocess.run(["docker", "logs", container], capture_output=True,
                                          text=True, timeout=10)
                    self.fail(f"Collector did not export the synthetic trace\n{logs.stderr}")
            finally:
                subprocess.run(["docker", "stop", "--time", "1", container], capture_output=True, timeout=10)

        resource = {attr["key"]: attr["value"]["stringValue"] for attr in batch["resource"]["attributes"]}
        [span] = batch["scopeSpans"][0]["spans"]
        self.assertEqual((span["traceId"], span["name"], resource["srebench.lane"]),
                         (TRACE_ID, "baseline.parity", "lane-01"))
        self.assertEqual(span["attributes"], [{"key": "error.type", "value": {"stringValue": "SyntheticParity"}}])
        self.assertEqual(span["status"]["message"], REDACTED)
