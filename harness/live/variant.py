"""Prepare reproducible upstream source variants for K656 Cloud Build."""
import argparse
import json
from pathlib import Path
from shutil import copyfile
import subprocess

UPSTREAM = "dedc0178918e260823323b8d95005a8cb924b007"
ROOT = Path(__file__).with_name("variants")
REPOSITORY = "asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656"
PATCHES = {"checkout": "checkout-deadline", "shipping": "shipping-quote-retry",
            "product-catalog": "catalog-compression", "payment-hop": "payment-hop",
            "accounting": "accounting-pool", "cart": "cart-version",
            "catalog-cpu-observer": "catalog-cpu-observer"}


VARIANTS = {"checkout": "runtime/c1", "shipping": "runtime/c2", "product-catalog": "runtime/c3",
            "payment-hop": "runtime/c4", "accounting": "runtime/c5", "cart": "runtime/c6",
            "catalog-cpu-observer": "runtime/c7"}


def prepare(source, destination, workload):
    destination.mkdir(parents=True, exist_ok=False)
    source_workload = "product-catalog" if workload == "catalog-cpu-observer" else workload
    paths = ["src/checkout"] if workload == "payment-hop" else [f"src/{source_workload}"]
    if workload in {"shipping", "accounting", "cart"}:
        paths.append("pb")
    git = ["git", "-C", str(source)]
    archive = subprocess.run([*git, "archive", "--format=tar", UPSTREAM, *paths],
                             check=True, capture_output=True).stdout
    subprocess.run(["tar", "-xf", "-", "-C", str(destination)], input=archive, check=True)
    patches = [] if workload == "payment-hop" else [PATCHES[workload]]
    if workload == "checkout":
        patches.extend(("checkout-pool", "checkout-kafka"))
        copyfile(ROOT / "k656_checkout.go", destination / "src/checkout/k656_checkout.go")
    if workload == "shipping":
        patches.append("shipping-contract")
        copyfile(ROOT / "shipping_profile.rs",
                 destination / "src/shipping/src/shipping_service/profile.rs")
    if workload == "product-catalog":
        copyfile(ROOT / "k656_compression.go", destination / "src/product-catalog/k656_compression.go")
    if workload == "catalog-cpu-observer":
        copyfile(ROOT / "k656_catalog_cpu.go", destination / "src/product-catalog/k656_catalog_cpu.go")
    if workload == "accounting":
        copyfile(ROOT / "K656AccountingPool.cs", destination / "src/accounting/K656AccountingPool.cs")
    dockerfile = f"src/{source_workload}/Dockerfile"
    if workload == "cart":
        dockerfile = "src/cart/src/Dockerfile"
        copyfile(ROOT / "K656VersionStore.cs", destination / "src/cart/src/cartstore/K656VersionStore.cs")
    if workload == "payment-hop":
        dockerfile = "payment_hop.Dockerfile"
        copyfile(ROOT / dockerfile, destination / dockerfile)
        copyfile(ROOT / "payment_hop.go", destination / "payment_hop.go")
    for patch in patches:
        subprocess.run(["git", "apply", "--unidiff-zero", str(ROOT / f"{patch}.patch")],
                       cwd=destination, check=True)
    config = {
        "steps": [{"name": "gcr.io/cloud-builders/docker", "env": ["DOCKER_BUILDKIT=1"],
                   "args": ["build", "-f", dockerfile, "-t", "$_IMAGE", "."]}],
        "images": ["$_IMAGE"],
        "options": {"logging": "CLOUD_LOGGING_ONLY"},
        "timeout": "1200s",
    }
    (destination / "cloudbuild.json").write_text(json.dumps(config, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Local OpenTelemetry Demo Git checkout")
    parser.add_argument("destination", type=Path, help="New source directory for the build")
    parser.add_argument("workload", choices=sorted(VARIANTS))
    args = parser.parse_args()
    prepare(args.source, args.destination, args.workload)
    print(f"_IMAGE={REPOSITORY}/{VARIANTS[args.workload]}:{UPSTREAM[:12]}")


if __name__ == "__main__":
    main()
