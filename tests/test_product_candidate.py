from dataclasses import replace
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from harness.live.product_candidate import (Candidate, CandidateVerifier, MANIFEST, PendingPatch, REPO,
                                            Traffic, Window, candidate_windows, proposal, retain_pending_patch)
from harness.live.product_launch import UnixHTTP
from harness.live.product_sandbox import ProductSandbox
from harness.product_model_policy import ProductModelPolicy
from harness.service import RunService
from harness.storage import Journal
from injector.catalog_cpu import CatalogCPU, CatalogCPUFault
from injector.control import Lane
from injector.verifier import SLOS

LANE = Lane("lane-02")
BASE, HEAD = "a" * 40, "b" * 40
POLICY = {"peak_min": 400, "lane_max": 600}


def manifest(limit="60m", request="25m", image="catalog"):
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "product-catalog", "namespace": LANE.namespace,
                         "labels": {"sre-bench-card": "k656"}},
            "spec": {"template": {"spec": {"containers": [
                {"name": "product-catalog", "image": image,
                 "resources": {"requests": {"cpu": request}, "limits": {"cpu": limit}}},
            ]}}}}


def candidate(**kwargs):
    record = Candidate(REPO, 17, BASE, HEAD, (MANIFEST,), manifest(), manifest("500m"))
    return replace(record, **kwargs)


class IndependentSamples(unittest.TestCase):
    def test_generation_cfs_and_offered_load_match(self):
        observed = {"lane": LANE.name, "generation": "run", "start": 15, "end": 30,
                    "invariants_ok": True, "measured": sorted(SLOS), "breached": [], "signals": [],
                    "counts": {"checkout": 30, "checkout_offered": 30, "browse_offered": 510,
                               "load_dropped": 0}}
        paired = [{"start": 15, "throttled": 3, "periods": 150}]

        def join(observations):
            return candidate_windows(LANE, "run", observations, paired, slo="checkout",
                                     fault_signals=["catalog.cpu_throttled"])

        self.assertEqual(join([dict(observed, generation="old"), observed]),
                         [Window(15, 540, 30, 3, 150, True, False)])
        self.assertEqual(join([dict(observed, breached=["checkout"])]),
                         [Window(15, 540, 30, 3, 150, False, True)])
        for invalid in ([dict(observed, generation="old")], [observed, observed],
                        [dict(observed, counts={"checkout": 30})],
                        [dict(observed, counts=observed["counts"] | {"load_dropped": 1})]):
            with self.assertRaises(ValueError):
                join(invalid)


class PendingCandidateTests(unittest.TestCase):
    def test_app_pending_diff_is_preserved_privately_with_run_and_base(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            journal = Journal(root / "journal.sqlite")
            diffs = root / "diffs"
            run = "1" * 32
            diff = b"diff --git a/deploy/fixture b/deploy/fixture\n-old\n+new\n"
            draft = PendingPatch(BASE, diff)
            result = retain_pending_patch(journal, diffs, run, draft)
            self.assertEqual(result, {"status": "missing", "url": None, "reason": "PR 待 App"})
            (saved,) = diffs.iterdir()
            self.assertEqual(saved.read_bytes(), diff)
            self.assertEqual(saved.stat().st_mode & 0o077, 0)
            self.assertEqual(retain_pending_patch(journal, diffs, run, draft), result)
            (saved,) = diffs.iterdir()
            event = journal.events(run)[0]
            self.assertEqual(event["kind"], "product_candidate_pending_app")
            self.assertEqual(event["payload"]["base"], BASE)
            self.assertEqual(event["payload"]["artifact"], saved.name)
            with self.assertRaises(ValueError):
                retain_pending_patch(journal, diffs, "../other", draft)

    def test_native_mcp_can_only_read_checkout_and_retain_one_diff(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(checkout), *args], text=True)

            manifest_path = checkout / MANIFEST
            manifest_path.parent.mkdir(parents=True)
            manifest_path.write_text("cpu: 60m\n")
            (checkout / "README").write_text("Example app\n")
            git("init", "--quiet")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "Baseline")
            manifest_path.write_text("cpu: 1500m\n")
            patch = git("diff", "--", MANIFEST)
            (checkout / "README").write_text("Policy changed\n")
            other = git("diff", "--", "README")
            git("restore", "--", MANIFEST, "README")

            journal = Journal(root / "journal.sqlite")
            gateway = SimpleNamespace(budget=SimpleNamespace(preflight=lambda run, *, product_id, stage: None))
            service = RunService(gateway, journal, SimpleNamespace(check=lambda: None), [], "W" * 32)
            run = "2" * 32
            sandbox = ProductSandbox(checkout, journal, root / "pending", run, lambda: None, app_installed=True)
            model = root / "model.sock"
            candidate = root / "candidate.sock"

            def call(path, token, method, **params):
                client = UnixHTTP(str(path), 3)
                try:
                    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                    client.request("POST", "/mcp", json.dumps(body), {"Authorization": f"Bearer {token}"})
                    response = client.getresponse()
                    return response.status, json.load(response)
                finally:
                    client.close()

            with service.listen(model_socket=model, sandbox_socket=candidate):
                inference, proposal_token = service.open_product(
                    run, 123, lambda: None, sandbox=sandbox, model_policy=ProductModelPolicy("P01", set()))
                self.assertEqual(call(model, proposal_token, "tools/list")[0], 403)
                self.assertEqual(call(candidate, inference, "tools/list")[0], 403)
                status, obj = call(candidate, proposal_token, "tools/list")
                self.assertEqual(status, 200)
                self.assertEqual([tool["name"] for tool in obj["result"]["tools"]],
                                 ["list_files", "read_file", "propose_patch"])
                _, obj = call(candidate, proposal_token, "tools/call", name="read_file", arguments={"path": MANIFEST})
                self.assertEqual(json.loads(obj["result"]["content"][0]["text"])["content"], "cpu: 60m\n")
                for name, arguments in (("read_file", {"path": ".git/config"}), ("propose_patch", {"diff": other})):
                    _, obj = call(candidate, proposal_token, "tools/call", name=name, arguments=arguments)
                    self.assertTrue(obj["result"]["isError"])
                _, obj = call(candidate, proposal_token, "tools/call", name="propose_patch", arguments={"diff": patch})
                self.assertEqual(json.loads(obj["result"]["content"][0]["text"])["reason"], "PR 待維運審查")
                self.assertEqual(journal.events(run)[-1]["kind"], "product_candidate_pending_review")
                _, obj = call(candidate, proposal_token, "tools/call", name="propose_patch", arguments={"diff": patch})
                self.assertTrue(obj["result"]["isError"])
                service.close(run)
                self.assertEqual(call(candidate, proposal_token, "tools/list")[0], 403)
            self.assertEqual(git("status", "--porcelain"), "")
            (artifact,) = (root / "pending").iterdir()
            self.assertEqual(artifact.read_text(), patch)


class Catalog:
    dry_run = False

    def __init__(self):
        self.active = CatalogCPU("uid", "1", 1, "25m", "60m", True, 0)
        self.writes = []
        self.fail_write = False

    def read(self, lane):
        assert lane == LANE
        return self.active

    def change(self, lane, active, new):
        assert lane == LANE and active == self.active
        self.writes.append(new)
        self.active = replace(active, revision=str(int(active.revision) + 1), cpu_limit=new)
        if self.fail_write:
            self.fail_write = False
            raise OSError("lost write response")


class CandidateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.journal = Journal(Path(temp.name) / "journal.sqlite")
        self.now = 600
        self.catalog = Catalog()
        self.rollouts = []
        self.phases = []
        self.degrade = None
        self.verifier = CandidateVerifier(self.journal, self.catalog, Traffic(45, 55, 40),
                                          self.rollout, self.observe, self.reconcile, lambda: self.now)
        self.journal.append("run", "catalog_cpu_saved", lane=LANE.name,
                            previous={"uid": "uid", "cpu_limit": "750m"}, target="60m")
        self.verifier.seal_baseline("run", 0, 600,
                                    [Window(n, 50, 47, 1, 100, True, False) for n in range(0, 600, 15)])
        self.journal.append("run", "product_alert_trigger")

    def rollout(self, lane, target, restart, check):
        check()
        self.assertEqual(lane, LANE)
        self.assertEqual(self.catalog.read(lane).cpu_limit, target)
        self.rollouts.append((target, restart))
        return ["60m" if self.degrade == "admission" else target]

    def observe(self, phase, after, seconds, check):
        check()
        self.phases.append(phase)
        self.now += seconds
        is_healthy = phase == "candidate" or self.degrade == phase
        rows = [Window(n, 50, 47, 1 if is_healthy else 16, 100, is_healthy, not is_healthy)
                for n in range(after, self.now, 15)]
        if phase == "candidate" and self.degrade in {"traffic", "missing_denominator", "gap"}:
            if self.degrade == "gap":
                return rows[:-1]
            rows[0] = replace(rows[0], offered=17) if self.degrade == "traffic" else replace(rows[0], periods=0)
        return rows

    def reconcile(self, start, end, check):
        check()
        self.assertEqual(end - start, 300)
        return self.degrade != "orders"

    def verify(self, pr=None):
        return self.verifier.verify("run", LANE, pr or candidate(), BASE, HEAD, lambda: None, **POLICY)

    def test_verified_then_undo_then_injector_restore(self):
        self.assertEqual(self.verify(), "verified")
        self.assertEqual(self.phases, ["no_op", "restart_control", "candidate"])
        self.assertEqual(self.rollouts, [("60m", True), ("500m", False)])
        self.assertEqual(self.catalog.writes, ["500m", "60m"])
        CatalogCPUFault(self.catalog, self.journal).restore(LANE, "run")
        self.assertEqual(self.catalog.writes[-1], "750m")
        with self.assertRaises(RuntimeError):
            self.verify()

    def test_noop_and_disallowed_manifests_do_not_write(self):
        for pr in (candidate(head="c" * 40), candidate(paths=(".github/workflows/foo",)),
                   candidate(head_manifest=manifest("500m", image="another")),
                   candidate(head_manifest=manifest("500m", request="1m")),
                   candidate(head_manifest=manifest("999m"))):
            with self.assertRaises(ValueError):
                proposal(pr, LANE, BASE, HEAD, **POLICY)
        self.assertEqual(self.verify(candidate(head_manifest=manifest(), paths=())), "ineffective")
        self.assertEqual(self.catalog.writes, [])

    def test_healthy_control_produces_no_candidate_write(self):
        self.degrade = "restart_control"
        self.assertEqual(self.verify(), "inconclusive")
        self.assertEqual(self.catalog.writes, [])

    def test_candidate_admission_and_order_failures(self):
        for mode in ("admission", "orders"):
            with self.subTest(mode=mode):
                self.setUp()
                self.degrade = mode
                self.assertEqual(self.verify(), "ineffective")
                self.assertEqual(self.catalog.writes, ["500m", "60m"])

    def test_missing_cfs_denominator_or_load_or_window_never_verifies(self):
        for mode in ("missing_denominator", "traffic", "gap"):
            with self.subTest(mode=mode):
                self.setUp()
                self.degrade = mode
                self.assertEqual(self.verify(), "inconclusive")
                self.assertEqual(self.catalog.writes, ["500m", "60m"])

    def test_ambiguous_write_is_undone(self):
        self.catalog.fail_write = True
        self.assertEqual(self.verify(), "inconclusive")
        self.assertEqual(self.catalog.writes, ["500m", "60m"])

    def test_restarted_coordinator_reverses_pending_write_before_fault(self):
        self.journal.append("run", "candidate_cpu_intent", lane=LANE.name, uid="uid",
                            previous="60m", target="500m", request="25m")
        self.catalog.active = replace(self.catalog.active, cpu_limit="500m")
        driver = CatalogCPUFault(self.catalog, self.journal)
        driver.restore(LANE, "run")
        driver.restore(LANE, "run")
        self.assertEqual(self.catalog.writes, ["60m", "750m"])


class HealthyCatalogCapTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.journal = Journal(Path(temp.name) / "journal.sqlite")
        self.catalog = Catalog()
        self.catalog.active = replace(self.catalog.active, cpu_limit="")
        self.driver = CatalogCPUFault(self.catalog, self.journal)

    def test_healthy_cap_then_fault_then_original_configuration(self):
        self.driver.prepare_healthy(LANE, "run", 500)
        self.driver.confirm_healthy_cap(LANE, "run")
        self.driver.inject(LANE, "run", 60)
        self.driver.restore(LANE, "run")
        self.driver.restore_healthy(LANE, "run")
        self.driver.restore_healthy(LANE, "run")
        self.assertEqual(self.catalog.writes, ["500m", "60m", "500m", ""])
        facts = {event["kind"]: event["payload"] for event in self.journal.events("run")}
        self.assertEqual(facts["catalog_healthy_cpu_confirmed"]["cap"], "500m")
        self.assertIsNone(facts["catalog_healthy_cpu_restored"]["observed"])

    def test_recovery_can_revert_a_cap_applied_before_the_baseline(self):
        self.catalog.active = replace(self.catalog.active, cpu_limit="800m")
        self.catalog.fail_write = True
        with self.assertRaises(OSError):
            self.driver.prepare_healthy(LANE, "run", 500)
        CatalogCPUFault(self.catalog, self.journal).restore_healthy(LANE, "run")
        self.assertEqual(self.catalog.writes, ["500m", "800m"])

    def test_external_cap_change_blocks_injection_and_cleanup(self):
        self.driver.prepare_healthy(LANE, "run", 500)
        self.catalog.active = replace(self.catalog.active, cpu_limit="650m")
        with self.assertRaises(RuntimeError):
            self.driver.inject(LANE, "run", 60)
        with self.assertRaises(RuntimeError):
            self.driver.restore_healthy(LANE, "run")
        self.assertEqual(self.catalog.writes, ["500m"])
        self.assertNotIn("catalog_healthy_cpu_restored", {event["kind"] for event in self.journal.events("run")})
