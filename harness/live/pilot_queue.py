"""Run a predeclared JSON pilot queue through the same entry point as the CLI."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from injector.control import Lane
from .pilot import SUPPORTED, campaign_arg, image_arg


def queue(args):
    slots = json.loads(args.plan.read_text())
    seen = set()
    for row in slots:
        if (set(row) - {"fault", "condition", "intensity", "repeat", "campaign", "images",
                         "catalog_cpu_observer", "step_traffic"}
                or row["fault"] not in SUPPORTED or type(row["repeat"]) is not int
                or row["repeat"] not in (1, 2, 3)):
            raise ValueError("Invalid pilot queue slot")
        campaign = campaign_arg(row["campaign"]) if "campaign" in row else None
        slot = row["fault"], campaign, row["repeat"]
        if slot in seen:
            raise ValueError("Duplicate pilot queue slot")
        seen.add(slot)
        for value in row.get("images", []):
            image_arg(value)

    for row in slots:
        argv = [sys.executable, "-m", "harness.live.pilot", "--kubeconfig", str(args.kubeconfig),
                "--context", args.context, "--lease-uid", args.lease_uid, str(args.journal), args.lane.name,
                row["fault"], row["condition"], str(row["intensity"]), "--repeat", str(row["repeat"]), "--observer"]
        if "campaign" in row:
            argv.extend(("--campaign", row["campaign"]))
        for value in row.get("images", []):
            argv.extend(("--image", value))
        for field in ("catalog_cpu_observer", "step_traffic"):
            if row.get(field):
                argv.append("--" + field.replace("_", "-"))
        code = subprocess.run(argv, check=False).returncode
        if code:
            return code
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--lease-uid", required=True)
    parser.add_argument("journal", type=Path)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("plan", type=Path)
    raise SystemExit(queue(parser.parse_args()))


if __name__ == "__main__":
    main()
