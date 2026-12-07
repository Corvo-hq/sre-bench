"""Collect the same bounded Catalog CPU counters for Prometheus and SigNoz."""

from render import GKE_POOL_LABEL, LABELS, LANE_POOL

SCRAPER = "sre-bench-catalog-cadvisor"
CPU_METRICS = (
    "container_cpu_usage_seconds_total",
    "container_cpu_cfs_periods_total",
    "container_cpu_cfs_throttled_periods_total",
    "container_cpu_cfs_throttled_seconds_total",
)
SERVICE_ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"


def receiver():
    node_labels = ",".join(f"{key}={value}" for key, value in
                           {**LABELS, GKE_POOL_LABEL: LANE_POOL}.items())
    return {"config": {"scrape_configs": [{
        "job_name": "k656-catalog-cadvisor",
        "scheme": "https",
        "metrics_path": "/metrics/cadvisor",
        "scrape_interval": "15s",
        "scrape_timeout": "5s",
        "honor_timestamps": False,
        "target_limit": 4,
        "sample_limit": 64,
        "label_limit": 10,
        "body_size_limit": "8MB",
        "authorization": {"credentials_file": f"{SERVICE_ACCOUNT}/token"},
        "tls_config": {"ca_file": f"{SERVICE_ACCOUNT}/ca.crt"},
        "kubernetes_sd_configs": [{
            "role": "node", "selectors": [{"role": "node", "label": node_labels}],
        }],
        "relabel_configs": [
            {"action": "keep", "source_labels": ["__meta_kubernetes_node_address_InternalIP"],
             "regex": r"10[.]187[.]0[.][0-9]+"},
            {"source_labels": ["__meta_kubernetes_node_address_InternalIP"],
             "target_label": "__address__", "replacement": "$$1:10250"},
        ],
        "metric_relabel_configs": [
            {"action": "keep", "source_labels": ["__name__", "namespace", "container", "pod", "cpu"],
             "regex": f"({'|'.join(CPU_METRICS)});sre-bench-lane-0[12];product-catalog;product-catalog-.+;(total)?"},
            {"source_labels": ["namespace"], "regex": "sre-bench-(lane-0[12])",
             "target_label": "srebench_lane", "replacement": "$$1"},
            # Keep cgroup id and pod internally so overlapping rollouts remain distinct.
            # The product query layer projects both labels out.
            {"action": "labelkeep", "regex": "__name__|srebench_lane|container|pod|id|instance|job"},
        ],
    }]}}
