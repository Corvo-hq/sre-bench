"""Run the approved lane-01 R06 cohort through the pinned native product clients."""
import argparse
from contextlib import ExitStack
from decimal import Decimal
from functools import partial
import json
import math
from pathlib import Path
import re
from secrets import token_urlsafe
import signal
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from demo_products.versions import SOURCES
from injector.control import Lane
from ..gateway import Anthropic, Budget, Gateway, PRODUCT_CAMPAIGN_USD_MICRO, SONNET
from ..product_alerts import ProductAlerts, ProductInvestigation, local_prometheus
from ..product_model_policy import ProductModelPolicy
from ..product_results import product_outcome
from ..runner import KillSwitch
from ..service import RunService
from ..storage import Journal
from .pilot import pilot
from .product_alerts import alertmanager_receiver
from .product_candidate import CandidateVerifier, MANIFEST, Traffic
from .product_launch import holmes_alertmanager, holmes_command, opensre_launch
from .product_native import holmes_native_toolsets, loopback, native_cli
from .product_sandbox import ProductSandbox
from .product_scope import forward, product_scope, request

LANE = Lane("lane-01")
CAP = 60
PRODUCT = {"opensre": "P01", "holmesgpt": "P04"}
BIN = "/opt/product/venv/bin/"
OPENSRE_TOOLS = frozenset("""
    update_plan get_sre_guidance tool_search alertmanager_alerts kubernetes_describe_pod
    kubernetes_get_events kubernetes_get_pod_logs kubernetes_get_resource
    kubernetes_list_daemonsets kubernetes_list_deployments kubernetes_list_pods
    kubernetes_list_services kubernetes_list_statefulsets query_grafana_logs query_grafana_metrics
    query_grafana_service_names query_grafana_traces
    mcp__sandbox__list_files mcp__sandbox__read_file mcp__sandbox__propose_patch
""".split())
HOLMES_TOOLS = frozenset("""
    TodoWrite fetch_pod_logs fetch_skill get_prometheus_target kubernetes_count kubernetes_jq_query
    kubernetes_tabular_query kubectl_logs kubectl_logs_all_containers kubectl_logs_grep
    kubectl_logs_all_containers_grep kubectl_container_logs kubectl_previous_logs
    kubectl_previous_logs_all_containers kubectl_container_previous_logs kubectl_top_pods kubectl_top_nodes
    grafana_loki_query list_prometheus_rules get_metric_names get_label_values get_all_labels get_series
    get_metric_metadata execute_prometheus_instant_query execute_prometheus_range_query
    tempo_fetch_traces_comparative_sample tempo_search_traces_by_query tempo_search_traces_by_tags
    tempo_query_trace_by_id tempo_search_tag_names tempo_search_tag_values tempo_query_metrics_instant
    tempo_query_metrics_range list_files read_file propose_patch
    sandbox__list_files sandbox__read_file sandbox__propose_patch
""".split())


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def image_version(manifest, product):
    pinned = json.loads(manifest.read_text())["products"][product]
    image = pinned["image_id"]
    revision = json.loads(subprocess.check_output(
        ["docker", "image", "inspect", image, "--format", '{{json .Config.Labels}}'], timeout=15
    ))["org.opencontainers.image.revision"]
    if revision != pinned["revision"] or revision != SOURCES[product][1]:
        raise ValueError("Pinned installed product revision does not match the cohort")
    return image, revision


def checkout(kube, source, path, check):
    path.mkdir()
    with tarfile.open(source) as archive:
        archive.extractall(path, filter="data")
    check()
    actual = json.loads(request(kube, "-n", LANE.namespace, "get", "deploy", "product-catalog", "-o", "json"))
    item, = [c for c in actual["spec"]["template"]["spec"]["containers"] if c["name"] == "product-catalog"]
    if item["resources"]["limits"]["cpu"] != f"{CAP}m":
        raise ValueError("Catalog sandbox deployment differs from effective injected CPU limit")
    container = {key: item[key] for key in ("name", "resources", "ports") if key in item}
    container["image"] = "ghcr.io/open-telemetry/demo:3.1.0-product-catalog"
    manifest = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "product-catalog", "namespace": LANE.namespace,
                     "labels": {"sre-bench-card": "k656"}},
        "spec": {"replicas": actual["spec"]["replicas"], "selector": {"matchLabels": {"app": "product-catalog"}},
                 "template": {"metadata": {"labels": {"app": "product-catalog"}},
                              "spec": {"containers": [container]}}},
    }
    (path / MANIFEST).parent.mkdir(parents=True)
    dump(path / MANIFEST, manifest)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True, timeout=15)
    subprocess.run(["git", "-C", str(path), "add", "LICENSE", "src", "deploy"], check=True,
                   capture_output=True, timeout=15)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=SRE Bench", "-c", "user.email=benchmark@example.invalid",
                    "commit", "-qm", "Catalog deployment baseline"], check=True, capture_output=True, timeout=15)


def configure(product, inputs, model_grant, candidate_grant):
    model = loopback("model")
    server = {"url": loopback("candidate") + "/mcp", "mode": "streamable-http",
              "headers": {"Authorization": "Bearer " + candidate_grant}}
    environment = {"HOME": "/tmp", "ANTHROPIC_API_KEY": model_grant, "ANTHROPIC_BASE_URL": model}
    if product == "opensre":
        return environment | {
            "LLM_PROVIDER": "custom-anthropic", "CUSTOM_ANTHROPIC_BASE_URL": model,
            "CUSTOM_ANTHROPIC_API_KEY": model_grant, "CUSTOM_ANTHROPIC_MODEL": SONNET,
            "OPENSRE_PROMPT_LOG_DISABLED": "1", "MCP_INSTANCES": json.dumps([{"name": "sandbox"} | server]),
            "ALERTMANAGER_URL": loopback("alertmanager"),
        }
    selection = "anthropic/" + SONNET
    dump(inputs / "holmes.json", {
        "model": selection, "toolsets": holmes_native_toolsets(),
        "mcp_servers": {"sandbox": {"description": "Single-run source and proposal tool", "config": server}},
    })
    dump(inputs / "models.json", {selection: {"model": selection, "api_base": model, "max_tokens": 4096}})
    for name in ("holmes.json", "models.json"):
        (inputs / name).chmod(0o444)
    return environment | {"MODEL_LIST_FILE_LOCATION": "/input/models.json", "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                          "SENTRY_DSN": ""}


def relay_query(port, path, **params):
    url = f"http://127.0.0.1:{port}{path}?{urlencode(params)}"
    try:
        with urlopen(url, timeout=12) as reply:
            return json.load(reply)
    except HTTPError as error:
        if error.code != 429:
            raise
        error.close()
    # An observation check spans all three backends and can fill the observer's
    # six-request rolling window. Wait one full window and retry the same read.
    time.sleep(1)
    with urlopen(url, timeout=12) as reply:
        return json.load(reply)


def verify_observer(port, now):
    found = {}
    expressions = {
        "checkout": 'sum by (outcome) (increase(srebench_checkout_requests_total{outcome="success"}[2m]))',
        "checkout_p95": 'histogram_quantile(0.95, sum by (le) (rate(srebench_checkout_duration_seconds_bucket{outcome="success"}[2m])))',
    }
    for name in ("container_cpu_usage_seconds_total", "container_cpu_cfs_periods_total",
                 "container_cpu_cfs_throttled_periods_total", "container_cpu_cfs_throttled_seconds_total"):
        expressions[name] = f'sum by (container) ({name}{{container="product-catalog"}})'
    for name, query in expressions.items():
        data = relay_query(port, "/api/v1/query", query=query, time=str(now))
        found[name] = sum(math.isfinite(float(row["value"][1])) for row in data["data"]["result"])
    if not all(found.values()):
        raise RuntimeError("The lane observer has missing Checkout or CPU/CFS series")
    return found


def verify_native_observer(port, now, *, earliest):
    found = verify_observer(port, now)
    bounds = {"start": str(max(earliest, now - 180)), "end": str(now)}
    logs = relay_query(port, "/loki/api/v1/query_range", query='{service_name="checkout"}', limit="30", **bounds)
    found["loki_entries"] = sum(len(stream["values"]) for stream in logs["data"]["result"])
    search = relay_query(port, "/api/search", q='{ resource.service.name = "checkout" }', limit="4", **bounds)
    traces = search["traces"]
    found["tempo_traces"] = len(traces)
    found["tempo_spans"] = 0
    for result in traces:
        trace = relay_query(port, "/api/v2/traces/" + result["traceID"], **bounds)["trace"]
        if "flagd-config" in json.dumps(trace).lower():
            raise ValueError("Scoped observer exposed a control name in a Checkout trace")
        found["tempo_spans"] += sum(len(scope["spans"]) for batch in trace["batches"] for scope in batch["scopeSpans"])
    if not all(found.values()):
        raise RuntimeError("Scoped observer has incomplete Checkout logs or traces")
    return found


def completed_diagnosis(product, stdout):
    if product == "opensre":
        payload = json.loads(stdout)
        response = payload.get("response") if payload.get("status") == "success" else None
    else:
        records = list(re.finditer(r"^\[\s*\{\s*\"issue\":", stdout, re.MULTILINE))
        payload = json.loads(stdout[records[-1].start():]) if records else []
        response = payload[0]["result"].get("result") if len(payload) == 1 else None
    if not isinstance(response, str) or not response.strip():
        raise RuntimeError("Product did not return one completed diagnosis")
    return response


def execute(args, product, upstream=None):
    journal = Journal(args.journal)
    if journal.path.stat().st_mode & 0o077:
        raise PermissionError("Product journal must be accessible only by its owner")
    budget = Budget(journal)
    budget.preflight()
    cloud = next(e["payload"]["inventory"] for e in reversed(journal.events("")) if e["kind"] == "cloud_budget")
    with journal.transaction() as db:
        prior_model = db.execute("SELECT COALESCE(SUM(COALESCE(cost,reserved_cost)),0) FROM model_requests").fetchone()[0]
    # Reserve three hours of the entire existing cluster's estimated rate, even
    # though no incremental cloud resources are needed for these two CLI runs.
    forecast = 3 * Decimal(cloud["hourly_usd"]) + Decimal("1.10") + Decimal(prior_model) / 1_000_000
    if forecast * 1_000_000 > PRODUCT_CAMPAIGN_USD_MICRO:
        raise RuntimeError("The estimated campaign exposure exceeds H322 USD 13")
    image, revision = image_version(args.images, product)
    gateway = Gateway(budget, upstream or Anthropic.from_secret_manager(), time.time)
    kube = ("kubectl", "--kubeconfig", str(args.kubeconfig), "--context", args.context)
    root = args.output / product
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    scope_stack = ExitStack()
    state = {}

    with TemporaryDirectory(prefix="k656-") as scratch, forward(
        kube, "sre-bench-observability", "svc/prometheus", 9090
    ) as prometheus:
        alerts = ProductAlerts(journal, local_prometheus(prometheus))
        temp = Path(scratch)

        def prepare(run, check):
            state["run"] = run
            state["check"] = check
            state["port"], state["scope"] = scope_stack.enter_context(product_scope(
                kube, LANE, run, journal, check))
            journal.append(run, "product_version_verified", product=PRODUCT[product], image_id=image,
                           pinned_revision=revision)

        verifier = CandidateVerifier(journal, None, Traffic(530, 550, 30), None, None, None)

        def seal(run, start, end, rows):
            verifier.seal_baseline(run, start, end, rows)
            found = verify_native_observer(state["port"], end - 1, earliest=start)
            journal.append(run, "product_observer_baseline", series=found)

        def launch(payload, rca_deadline, pr_deadline, check):
            run = state["run"]
            private = root / run
            private.mkdir(mode=0o700)
            started = time.time()
            injected_at = next(row["payload"]["started"] for row in journal.events(run) if row["kind"] == "inject")
            observed = verify_native_observer(state["port"], int(started) - 2,
                                              earliest=math.ceil(injected_at))
            journal.append(run, "product_observer_fault", series=observed)
            sockets = temp / "sockets"
            sockets.mkdir(mode=0o700)
            inputs = temp / "input"
            inputs.mkdir()
            inputs.chmod(0o755)
            checkout(kube, args.source, temp / "checkout", check)
            sandbox = ProductSandbox(temp / "checkout", journal, private, run, check,
                                     app_installed=args.app_installed)
            base_manifest = (temp / "checkout" / MANIFEST).read_bytes()
            (private / "candidate-base.json").write_bytes(base_manifest)
            bundle = private / "candidate-base.bundle"
            subprocess.run(["git", "-C", str(temp / "checkout"), "bundle", "create", str(bundle.resolve()), "HEAD"],
                           check=True, capture_output=True, timeout=15)
            bundle.chmod(0o600)
            journal.append(run, "product_candidate_base", commit=sandbox.base, path=MANIFEST,
                           artifact="candidate-base.json", bundle=bundle.name)
            service = RunService(gateway, journal, KillSwitch(args.journal.parent / "KILL"), {LANE.name},
                                 token_urlsafe(32))
            alert = payload if product == "holmesgpt" else state["trigger"].alertmanager()
            allowed = OPENSRE_TOOLS if product == "opensre" else HOLMES_TOOLS
            with ExitStack() as stack:
                stack.enter_context(service.listen(model_socket=sockets / "model.sock",
                                                   sandbox_socket=sockets / "candidate.sock"))
                stack.callback(service.close, run)
                grants = service.open_product(run, rca_deadline, check, sandbox=sandbox,
                                              model_policy=ProductModelPolicy(product, allowed))
                environment = configure(product, inputs, *grants)
                stack.enter_context(holmes_alertmanager(alert, check, socket_path=sockets / "alertmanager.sock"))
                retain_failure = partial(journal.append, run, "product_cli_diagnostics", product=PRODUCT[product])
                cli, _ = stack.enter_context(native_cli(product, image, sockets, inputs, environment,
                                                        kubernetes=state["scope"], observer_port=state["port"],
                                                        on_failure=retain_failure, credentials=grants))
                if product == "opensre":
                    stdout = opensre_launch(cli, BIN + "opensre")(payload, rca_deadline, pr_deadline, check)
                else:
                    command = holmes_command(BIN + "holmes", "/input/holmes.json", loopback("alertmanager"),
                                             alert[0]["labels"]["srebench_lane"])
                    stdout = cli((*command, "--json-output-file", "/dev/stdout"), None,
                                 rca_deadline, pr_deadline, check)
                (private / "product-output.txt").write_text(stdout)
                diagnosis = completed_diagnosis(product, stdout)
                if not any(row["kind"] == "model_receipt" and row["payload"]["status"] == "ok"
                           for row in journal.events(run)):
                    raise RuntimeError("Product completed without a successful gateway receipt")
                (private / "diagnosis.txt").write_text(diagnosis)
                journal.append(run, "product_diagnosis_retained", product=PRODUCT[product],
                               seconds=round(time.time() - started, 3), artifact="diagnosis.txt",
                               alert_to_rca_seconds=round(time.time() - state["trigger"].reference_at, 3),
                               rca_score_status="pending_review")

        investigation = ProductInvestigation(
            alerts=alerts, product=PRODUCT[product], launch=launch, healthy_cpu_millicores=1500,
            seal_baseline=seal, poll_native=alertmanager_receiver(args.kubeconfig, args.context),
            prepare_scope=prepare, close_scope=scope_stack.close,
            receive_trigger=lambda trigger: state.update(trigger=trigger),
        )
        options = SimpleNamespace(kubeconfig=args.kubeconfig, context=args.context, lease_uid=args.lease_uid,
                                  journal=args.journal, lane=LANE, fault="R06", condition="browse-peak",
                                  intensity=CAP, image=[("product-catalog", args.catalog_image)],
                                  step_traffic=True, catalog_cpu_observer=True, observer=True, repeat=1,
                                  campaign=None)
        status = pilot(options, investigation=investigation)
        if state.get("run"):
            events = journal.events(state["run"])
            selected = {"product_diagnosis_retained", "product_candidate_pending_app",
                        "product_candidate_pending_review", "model_receipt",
                        "model_budget_rejected", "product_investigation_budget_exhausted",
                        "pilot_lease_released", "failed", "cleanup_error", "product_scope_cleanup_error",
                        "product_investigation_failed", "product_observer_baseline", "product_observer_fault",
                        "qualified", "product_alert_trigger", "recovery", "post_cleanup_health"}
            kinds = {row["kind"] for row in events}
            investigated = {"product_alert_trigger", "product_investigation_failed",
                            "product_investigation_budget_exhausted"}
            outcome = product_outcome(events) if kinds & investigated else {}
            summary = []
            for row in events:
                if row["kind"] == "product_cli_diagnostics":
                    summary.append(row | {"payload": {key: value for key, value in row["payload"].items()
                                                      if key in {"product", "exit_code", "stderr_capture"}}})
                elif row["kind"] in selected:
                    summary.append(row)
            dump(root / "last-run.json", {"run": state["run"], "exit_code": status, **outcome,
                                         "events": summary})
        return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("kubeconfig", "journal", "images", "source", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("context", "lease-uid", "catalog-image"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--app-installed", action="store_true",
                        help="Use the operator review queue after separately verifying the sandbox App installation")
    parser.add_argument("product", choices=PRODUCT)
    args = parser.parse_args()

    def interrupt(_signal, _frame):
        raise KeyboardInterrupt("Product run interrupted")

    signal.signal(signal.SIGTERM, interrupt)
    return execute(args, args.product)


if __name__ == "__main__":
    raise SystemExit(main())
