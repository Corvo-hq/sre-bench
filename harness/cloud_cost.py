"""Feed the combined pilot guard from dedicated GCP resource inventory."""
import argparse
from datetime import datetime
from decimal import Decimal, ROUND_CEILING
import json
from pathlib import Path
import subprocess
import sys
import time

from .gateway import Budget
from .storage import Journal

PROJECT = "corvo-qa"
CLUSTER = "sre-bench-k656"
ZONE = "asia-east1-b"
REGION = "asia-east1"
BUILD_ACCOUNT = f"projects/{PROJECT}/serviceAccounts/{CLUSTER}-build@{PROJECT}.iam.gserviceaccount.com"
REGISTRY = f"{REGION}-docker.pkg.dev/{PROJECT}/{CLUSTER}"
MICROS = Decimal(1_000_000)
# Round public on-demand rates up. Unknown resource types require a price review.
NODE_HOUR = {"n2-standard-4": Decimal("0.32"), "e2-standard-8": Decimal("0.40")}
DISK_MONTH = {"pd-standard": Decimal("0.07"), "pd-balanced": Decimal("0.15"),
              "pd-ssd": Decimal("0.25")}
CONTROL_HOUR = Decimal("0.10")
GATEWAY_HOUR = Decimal("0.12")
USAGE_BUFFER_HOUR = Decimal("0.20")
BUILD_MINUTE = Decimal("0.045")
BUILD_ALLOWANCE_MINUTES = 120
IMAGE_INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}


def google(group, args):
    command = ["gcloud", "--quiet", "--project", PROJECT, *group, *args, "--format=json"]
    result = subprocess.run(command, capture_output=True, check=True, text=True, timeout=40)
    return json.loads(result.stdout)


def build_minutes(sampled):
    builds = google(["builds"], ["list", "--region", REGION, "--filter", "tags:k656"])
    total = 0
    for build in builds:
        if build.get("serviceAccount") != BUILD_ACCOUNT or not build.get("startTime"):
            continue
        start = datetime.fromisoformat(build["startTime"]).timestamp()
        finish = datetime.fromisoformat(build["finishTime"]).timestamp() if build.get("finishTime") else sampled
        total += int((Decimal(str(max(0, finish - start))) / 60).to_integral_value(rounding=ROUND_CEILING))
    return total


def registry_size_bytes(images):
    total = 0
    for image in images:
        metadata = image["metadata"]
        size = metadata.get("imageSizeBytes")
        if size in (None, "", "None") and metadata.get("mediaType") in IMAGE_INDEX_TYPES:
            # Artifact Registry lists child manifests separately with their own sizes.
            continue
        if type(size) not in (int, str) or (isinstance(size, str) and not size.isdecimal()):
            raise ValueError("Artifact Registry returned an invalid Docker image size")
        size_bytes = int(size)
        if size_bytes < 0:
            raise ValueError("Artifact Registry returned a negative Docker image size")
        total += size_bytes
    return total


def inventory(sampled):
    place = ["--zone", ZONE]
    cluster = google(["container", "clusters"], ["describe", CLUSTER, *place])
    if cluster["name"] != CLUSTER or cluster.get("resourceLabels", {}).get("sre-bench") != "true":
        raise RuntimeError("The cluster is outside the K656 inventory")
    pools = google(["container", "node-pools"], ["list", "--cluster", CLUSTER, *place])
    if not pools:
        raise RuntimeError("No K656 node pools were returned")
    instances = google(["compute", "instances"], [
        "list", "--filter", f"name~'^gke-{CLUSTER}-' AND zone:({ZONE})",
    ])
    disks = google(["compute", "disks"], [
        "list", "--filter", f"zone:({ZONE}) AND (name~'^gke-{CLUSTER}-' OR labels.goog-k8s-cluster-name={CLUSTER})",
    ])
    registry = google(["artifacts", "repositories"], ["describe", CLUSTER, "--location", REGION])
    if registry.get("labels", {}).get("sre-bench") != "true":
        raise RuntimeError("The registry is outside the K656 inventory")
    images = google(["artifacts", "docker", "images"], ["list", REGISTRY])

    node_rates = [NODE_HOUR[pool["config"]["machineType"]] for pool in pools]
    current = len(instances)
    maximum = max(current, sum(
        pool.get("autoscaling", {}).get("maxNodeCount", pool.get("initialNodeCount", current))
        for pool in pools
    ))
    if not current or not maximum:
        raise RuntimeError("K656 node inventory is empty")
    disk_rate = sum(Decimal(disk["sizeGb"]) * DISK_MONTH[disk["type"].rsplit("/", 1)[-1]]
                    for disk in disks)
    # Include a disk per possible node and a separate discovered disk term.
    node_disk = max(Decimal(p["config"]["diskSizeGb"]) * DISK_MONTH[p["config"]["diskType"]]
                    for p in pools)
    # Summing image sizes may count layers shared by multiple digests more than once.
    registry_gib = Decimal(registry_size_bytes(images)) / (1024 ** 3)
    hourly = CONTROL_HOUR + GATEWAY_HOUR + USAGE_BUFFER_HOUR + maximum * max(node_rates)
    hourly += (disk_rate + maximum * node_disk + registry_gib * Decimal("0.15")) / 730
    return {
        "first_created": datetime.fromisoformat(cluster["createTime"]).timestamp(),
        "node_count": current, "node_ceiling": maximum, "visible_disks": len(disks),
        "registry_gib": float(registry_gib), "hourly_usd": str(hourly),
        "build_minutes": build_minutes(sampled), "build_allowance_minutes": BUILD_ALLOWANCE_MINUTES,
    }


def usd_micro(amount):
    return int((amount * MICROS).to_integral_value(rounding=ROUND_CEILING))


def publish(budget, reserve_hours):
    sampled = budget.journal.clock()
    items = inventory(sampled)
    hourly = Decimal(items["hourly_usd"])
    elapsed = Decimal(str(max(0, sampled - items["first_created"]))) / 3600
    accrued = usd_micro(elapsed * hourly + BUILD_MINUTE * items["build_minutes"])
    previous = next((event["payload"] for event in reversed(budget.journal.events(""))
                     if event["kind"] == "cloud_budget"), None)
    if previous:
        elapsed_since_sample = Decimal(str(max(0, sampled - previous["sampled_at"]))) / 3600
        previous_rate = (previous.get("inventory") or {}).get("hourly_usd", str(hourly))
        accrued = max(accrued, previous["accrued"] + usd_micro(
            elapsed_since_sample * max(hourly, Decimal(previous_rate))))
    reserved = usd_micro(hourly * reserve_hours + BUILD_MINUTE * BUILD_ALLOWANCE_MINUTES)
    source = "gcp_resource_inventory_estimate"
    budget.update_cloud(accrued, reserved, source=source, inventory=items, sampled_at=sampled)
    return {"source": source, "accrued_usd_micro": accrued,
            "reserved_usd_micro": reserved, "inventory": items}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--reserve-hours", type=int, default=24, choices=range(1, 73), metavar="1–72")
    parser.add_argument("--interval", type=int, default=0, help="Refresh every 0 (once) or 60–600 seconds")
    args = parser.parse_args()
    if args.interval and not 60 <= args.interval <= 600:
        parser.error("Interval must be 0 or between 60 and 600")
    budget = Budget(Journal(args.journal))
    while True:
        try:
            estimate = publish(budget, args.reserve_hours)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            if not args.interval:
                raise
            print(f"GCP inventory refresh failed: {type(error).__name__}", file=sys.stderr, flush=True)
        else:
            print(json.dumps(estimate), flush=True)
        if not args.interval:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
