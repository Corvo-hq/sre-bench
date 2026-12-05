"""Publish the formal scheduler's budget decision for the in-cluster demo."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

from injector.control import KubeConfigMaps
from harness.gateway import Budget
from harness.storage import Journal

NAMESPACE = "sre-bench-public"
NAME = "sre-bench-demo-budget"
SCHEMA = "k656-demo-budget-v1"


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def publish(kubectl, budget):
    command = [*kubectl, "-n", NAMESPACE]
    result = subprocess.run([*command, "get", "configmap", NAME, "-o", "json"],
                            capture_output=True, check=True, timeout=20)
    obj = json.loads(result.stdout)
    meta = obj["metadata"]
    if (meta["namespace"], meta["name"], meta["labels"].get("sre-bench"),
            meta["labels"].get("sre-bench-card")) != (NAMESPACE, NAME, "true", "k656"):
        raise PermissionError("Budget ConfigMap ownership did not match")
    allowed, evaluated, sampled = budget.demo_decision()
    obj["data"] = {
        "schema": SCHEMA, "allowed": str(allowed).lower(),
        "evaluated_at_utc": utc(evaluated),
        "cloud_sampled_at_utc": utc(sampled) if sampled is not None else "",
    }
    subprocess.run([*command, "replace", "-f", "-", "-o", "name"],
                   input=json.dumps(obj), text=True, capture_output=True, check=True, timeout=20)
    return allowed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    budget = Budget(Journal(args.journal.resolve()))
    client = KubeConfigMaps(args.kubeconfig, args.context)
    while True:
        started = time.monotonic()
        try:
            publish(client.command, budget)
        except (OSError, RuntimeError, KeyError, ValueError, subprocess.SubprocessError):
            print("Demo budget publication failed; the previous verdict expires automatically", file=sys.stderr)
            if args.once:
                raise SystemExit(1)
        if args.once:
            return
        time.sleep(max(0, started + 30 - time.monotonic()))


if __name__ == "__main__":
    main()
