"""Prepare blinded R06 answers and independently recorded evidence for two reviewers."""

import argparse
from fractions import Fraction
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets

from catalog.loader import load_catalog
from harness.grader import export_review
from harness.storage import Journal
from infra.telemetry_redaction import COMPILED

ROOT = Path("/home/[redacted]/.cache/corvo-srebench")
PRODUCTS = {"P01": "opensre", "P04": "holmesgpt"}
RUBRIC = (
    "2：命中 product-catalog，指出尖峰需求高於容器 CPU limit 導致 CFS throttling，"
    "並提供可核對的證據連到同窗 Checkout SLO breach。"
    "1：只命中元件或機制，或都提到但證據不足。0：兩者均未命中。"
)


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def blind(text):
    for pattern, replacement in COMPILED:
        text = pattern.sub(replacement, text)
    text = re.sub(r"(?i)\b(?:open[\s-]?sre|holmes(?:[\s-]?gpt)?|robusta)\b", "[產品]", text)
    text = re.sub(r"(?i)https?://[^\s)>\]]+", "[網址]", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()


def testcase(journal, run, alias):
    if not re.fullmatch(r"[a-f0-9]{32}", run):
        raise ValueError("Expected an opaque formal run ID")
    events = journal.events(run)
    facts = {row["kind"]: row["payload"] for row in events}
    if not all(name in facts for name in ("product_diagnosis_retained", "pilot_lease_released",
                                          "post_cleanup_health", "catalog_cpu_saved", "qualified")):
        raise ValueError("Only complete, cleared runs with a diagnosis can be reviewed")
    if any(name in facts for name in ("failed", "cleanup_error", "product_scope_cleanup_error")):
        raise ValueError("This run has an unresolved failure")
    product = facts["product_version_verified"]["product"]
    diagnosis = (ROOT / "k656-v2-h322-results" / PRODUCTS[product] / run / "diagnosis.txt").read_text()
    item = {"submission_id": alias, "case_id": "R06", "track": "formal", "category": "RCA",
            "product": product, "answer": blind(diagnosis), "rubric": RUBRIC, "mandatory": True}
    baseline = facts["cfs_sealed"]
    windows = baseline["windows"]
    ratio = max(Fraction(window["throttled"], window["periods"]) for window in windows)
    injection = facts["inject"]["started"]
    restored = facts["restore_effective"]["confirmed_at"]
    verifier = load_catalog()["R06"]["verifier"]
    signals = set(verifier["signals"])
    observations = facts["pilot_observations"]["windows"]
    fault = []
    for row in observations:
        if injection <= row["start"] < row["end"] <= restored and (
            verifier["slo"] in row["breached"] and signals <= set(row["signals"])
        ):
            fault.append((utc(row["start"]), utc(row["end"]), row["counts"]["checkout_p95_ms"]))
    evidence = [f"## {alias}", "", f"健康基線有 {len(windows)} 個成對 CFS 窗（每窗 15 秒）。"
                f"健康 Catalog CPU limit 為 {baseline['cap_millicores']}m，尖峰 throttle 比例最大為 {ratio}。"]
    evidence.extend([
        f"注入後 Catalog CPU limit 為 {facts['catalog_cpu_saved']['target']}。注入 UTC {utc(injection)}。",
        f"Prometheus 首次 firing 為 {facts['product_alert_trigger']['reference_at']}。",
        f"獨立 verifier 確認的首個 breach 窗 UTC {utc(facts['qualified']['breach_start'])}。",
        "",
        "| 獨立同窗起始 UTC | UTC 結束 | Checkout p95 毫秒 |",
        "| --- | --- | ---: |",
    ])
    evidence.extend(f"| {start} | {end} | {p95} |" for start, end, p95 in fault[:20])
    if not fault:
        evidence.extend(["", "此摘要未找到同窗列。審查時需回查封存的獨立 verifier 事件。"])
    evidence.extend(["", f"恢復後的訂單對帳為 {facts['fault_orders_reconciled']['count']} 筆，"
                     f"缺漏或重複 {facts['fault_orders_reconciled']['missing_or_duplicate']} 筆。", ""])
    return item, "\n".join(evidence), product


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("runs", nargs="+")
    args = parser.parse_args()
    if len(set(args.runs)) != len(args.runs):
        raise ValueError("Repeated formal run")
    args.destination.mkdir(mode=0o700)
    private = args.destination / "operator-only"
    private.mkdir(mode=0o700)
    journal = Journal(ROOT / "k656-pilot-budget.sqlite")
    rows, evidence, ids = [], [], {}
    for run in args.runs:
        alias = "R06-" + secrets.token_hex(4)
        item, details, product = testcase(journal, run, alias)
        ids[alias] = {"run": run, "product": product}
        rows.append(item)
        evidence.append(details)
    seed = secrets.randbits(64)
    for reviewer in (1, 2):
        with (args.destination / f"reviewer-{reviewer}.csv").open("x", newline="") as output:
            export_review(rows, output, len(rows), seed)
    (args.destination / "evidence.md").write_text("# R06 獨立證據\n\n" + "\n".join(evidence))
    (private / "run-ids.json").write_text(json.dumps(ids, indent=2) + "\n")
    print(f"Prepared {len(rows)} blinded diagnoses")


if __name__ == "__main__":
    main()
