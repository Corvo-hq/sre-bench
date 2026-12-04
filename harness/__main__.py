"""Privileged local commands for scheduling, ingesting, reviewing, and preflight."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from catalog.loader import load_catalog
from injector.control import CARD_LABEL, CONTROL, KubeConfigMaps, LANE_LABEL, MANAGED_LABEL, OBSERVATIONS, Lane

from .adapters import ADAPTERS
from .grader import export_review
from .lanes import LIFECYCLE_REQUEST, LIFECYCLE_STATUS
from .schedule import runs
from .storage import Journal
from .webhook import ingest


def readiness(client, lanes):
    result = {}
    expected = {CONTROL, OBSERVATIONS, LIFECYCLE_REQUEST, LIFECYCLE_STATUS}
    for lane in lanes:
        try:
            # Fetch names and ownership labels only. ConfigMap data can contain trial inputs.
            command = [*client.command, "--namespace", lane.namespace, "get", "configmaps",
                       "--selector", f"{MANAGED_LABEL}=true,{CARD_LABEL}=k656,{LANE_LABEL}={lane.name}",
                       "-o", 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}']
            observed = subprocess.run(command, capture_output=True, check=True, text=True, timeout=20)
            present = set(observed.stdout.splitlines())
            result[lane.name] = {"missing": sorted(expected - present)}
        except (subprocess.SubprocessError, OSError):
            result[lane.name] = {"error": "Control and observer metadata could not be read"}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate")
    preflight = commands.add_parser("readiness")
    preflight.add_argument("--kubeconfig", required=True, type=Path)
    preflight.add_argument("--context", required=True)
    preflight.add_argument("lanes", nargs="+", type=Lane)
    schedule = commands.add_parser("schedule")
    schedule.add_argument("--seed", required=True, type=int)
    schedule.add_argument("--pilot", action="store_true")
    schedule.add_argument("suite", type=Path)
    schedule.add_argument("lanes", nargs="+", type=Lane)
    alerts = commands.add_parser("ingest-alerts")
    alerts.add_argument("journal", type=Path)
    alerts.add_argument("input", type=Path)
    alerts.add_argument("lanes", nargs="+", type=Lane)
    review = commands.add_parser("export-review")
    review.add_argument("--seed", type=int, required=True)
    review.add_argument("--pilot", action="store_true")
    review.add_argument("input", type=Path)
    review.add_argument("output", type=Path)
    args = parser.parse_args()

    if args.command == "validate":
        catalog = load_catalog()
        print(json.dumps({"mechanisms": len(catalog), "pilot_candidates": sum(row["pilot"] for row in catalog.values()),
                          "adapter_stubs": sorted(ADAPTERS)}))
    elif args.command == "readiness":
        client = KubeConfigMaps(args.kubeconfig, args.context)
        report = readiness(client, args.lanes)
        print(json.dumps(report, indent=2, sort_keys=True))
        return int(any(entry.get("error") or entry["missing"] for entry in report.values()))
    elif args.command == "schedule":
        suite = json.loads(args.suite.read_bytes())
        split = "pilot" if args.pilot else "formal"
        for case_id, track, product, repeat, lane in runs(
            suite[split] + suite[f"{split}_healthy"], args.lanes, args.seed, args.pilot
        ):
            print(json.dumps({"case_id": case_id, "track": track, "product": product, "repeat": repeat,
                              "lane": lane.name}))
    elif args.command == "ingest-alerts":
        journal = Journal(args.journal)
        count = 0
        with args.input.open(encoding="utf-8") as source:
            for raw in source:
                if len(raw) > 1_000_000:
                    raise ValueError("Alert envelope exceeds its size limit")
                if raw.strip():
                    count += len(ingest(journal, json.loads(raw), set(args.lanes)))
        print(json.dumps({"accepted": count}))
    elif args.command == "export-review":
        rows = json.loads(args.input.read_bytes())
        descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            count = export_review(rows, output, 80 if args.pilot else 431, args.seed)
        print(json.dumps({"sampled": count}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
