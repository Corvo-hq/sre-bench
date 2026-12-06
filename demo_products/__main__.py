"""Local launcher for sealed-demo analysis and console result lookup."""
import argparse
import base64
import json
from pathlib import Path
import subprocess

from .coordinator import analyze, from_journal, records
from .isolated import ContainerLauncher
from .results import PRODUCTS, Results
from .telemetry import Reader


def telemetry_key(args):
    if args.telemetry_key_file:
        return Path(args.telemetry_key_file).read_text().strip()
    if not args.kubeconfig or not args.context:
        raise ValueError("The explicit kubeconfig and context are required")
    response = subprocess.run([
        "kubectl", "--kubeconfig", args.kubeconfig, "--context", args.context,
        "-n", "sre-bench-product-query", "get", "secret", "sre-bench-product-query",
        "-o", "jsonpath={.data.api-key}",
    ], capture_output=True, timeout=15, check=False)
    if response.returncode:
        raise RuntimeError("Named telemetry credential is unavailable")
    return base64.b64decode(response.stdout, validate=True).decode().strip()


def run(args):
    import time
    from harness.gateway import Anthropic, Budget, Gateway
    from harness.runner import KillSwitch
    from harness.storage import Journal

    snapshot = from_journal(args.journal, args.run_id)
    journal = Journal(args.journal)
    budget = Budget(journal)
    kill = KillSwitch(Path(args.kill_switch))
    budget.preflight()
    kill.check()
    private_reader = Reader(args.telemetry_url, args.telemetry_ca, telemetry_key(args))
    gateway = Gateway(budget, Anthropic.from_secret_manager(), time.time)
    manifest = json.loads(Path(args.runtime_manifest).read_text())
    if args.runtime == "kubernetes":
        if not args.kubeconfig or not args.context:
            raise ValueError("Specify the coordinator kubeconfig and context for Kubernetes runtimes")
        launcher = ContainerLauncher(manifest, args.kubeconfig, args.context)
    else:
        launcher = ContainerLauncher(manifest)
    return analyze(args.run_id, snapshot, launcher, private_reader, Results(args.results), gateway, journal,
                   kill, product_ids=args.product or PRODUCTS)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="operation", required=True)
    launch = commands.add_parser("run")
    lookup = commands.add_parser("results")
    for command in (launch, lookup):
        command.add_argument("--run-id", required=True)
        command.add_argument("--results", required=True)
    for option in ("journal", "kill-switch", "runtime-manifest", "telemetry-url", "telemetry-ca"):
        launch.add_argument("--" + option, required=True)
    launch.add_argument("--telemetry-key-file")
    launch.add_argument("--kubeconfig")
    launch.add_argument("--context")
    launch.add_argument("--product", action="append", choices=PRODUCTS)
    launch.add_argument("--runtime", choices=("docker", "kubernetes"), default="docker")
    args = parser.parse_args()
    results = run(args) if args.operation == "run" else records(args.results, args.run_id)
    print(json.dumps(results, ensure_ascii=False))
    if args.operation == "run" and any(
            row["status"] != "completed" for row in results if row["product_id"] in (args.product or PRODUCTS)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
