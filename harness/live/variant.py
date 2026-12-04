"""Prepare reproducible upstream source variants for K656 Cloud Build."""
import argparse
import json
from pathlib import Path
import subprocess

UPSTREAM = "dedc0178918e260823323b8d95005a8cb924b007"
ROOT = Path(__file__).with_name("variants")
REPOSITORY = "asia-east1-docker.pkg.dev/corvo-qa/sre-bench-k656"
VARIANTS = {"checkout": "checkout-deadline", "shipping": "shipping-quote-retry"}


def prepare(source, destination, workload):
    destination.mkdir(parents=True, exist_ok=False)
    paths = [f"src/{workload}"]
    if workload == "shipping":
        paths.append("pb")
    git = ["git", "-C", str(source)]
    archive = subprocess.run([*git, "archive", "--format=tar", UPSTREAM, *paths],
                             check=True, capture_output=True).stdout
    subprocess.run(["tar", "-xf", "-", "-C", str(destination)], input=archive, check=True)
    patch = ROOT / f"{VARIANTS[workload]}.patch"
    subprocess.run(["git", "apply", "--unidiff-zero", str(patch)], cwd=destination, check=True)
    config = {
        "steps": [{"name": "gcr.io/cloud-builders/docker", "args": ["build", "-f",
                   f"src/{workload}/Dockerfile", "-t", "$_IMAGE", "."]}],
        "images": ["$_IMAGE"],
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
