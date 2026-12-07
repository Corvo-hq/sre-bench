"""Connect each product's native clients to single-run loopback endpoints."""
from contextlib import contextmanager, ExitStack

from .product_container import PORTS, cli_container
from .product_kube import kubernetes_origin
from .product_observation import PrivateOrigins, observation_origin


TELEMETRY = {"opensre": ("grafana",), "holmesgpt": ("prometheus", "loki", "tempo")}


def loopback(name):
    return f"http://127.0.0.1:{PORTS[name][0]}"


def holmes_native_toolsets():
    return {
        "kubernetes/core": {"enabled": True},
        "kubernetes/logs": {"enabled": True},
        "internet": {"enabled": False},
        "connectivity_check": {"enabled": False},
        "bash": {"enabled": False},
        "prometheus/metrics": {"enabled": True, "config": {"prometheus_url": loopback("prometheus")}},
        "grafana/loki": {"enabled": True, "config": {"api_url": loopback("loki")}},
        "grafana/tempo": {"enabled": True, "config": {"api_url": loopback("tempo")}},
    }


@contextmanager
def native_cli(product, image_id, sockets, inputs, environment, *, kubernetes, observer_port,
               on_failure=None, credentials=()):
    """Keep the model and alert origins supplied by the caller in the same private socket directory."""
    if product not in TELEMETRY or kubernetes.namespace != "sre-bench-lane-01":
        raise ValueError("The pinned observer provides native telemetry for lane-01 only")
    kubernetes.active()
    environment = environment | {"KUBECONFIG": "/input/kubeconfig"}
    if product == "opensre":
        environment |= {
            "GRAFANA_INSTANCE_URL": loopback("grafana"),
            # The fixed CLI requires a nonempty registration field. No upstream credential is forwarded.
            "GRAFANA_READ_TOKEN": "srebench-loopback",
            "GRAFANA_MIMIR_DATASOURCE_UID": "prometheus",
            "GRAFANA_LOKI_DATASOURCE_UID": "loki",
            "GRAFANA_TEMPO_DATASOURCE_UID": "tempo",
            "KUBECONFIG_NAMESPACE": kubernetes.namespace,
            "KUBECONFIG_NAMESPACES": kubernetes.namespace,
        }
    origins = PrivateOrigins(sockets)
    with ExitStack() as stack:
        tls = stack.enter_context(kubernetes_origin(origins, kubernetes, inputs))
        for name in TELEMETRY[product]:
            stack.enter_context(observation_origin(origins, name, port=observer_port, check=kubernetes.active))
        yield stack.enter_context(cli_container(image_id, sockets, inputs, environment, kubernetes_tls=tls,
                                                on_failure=on_failure, credentials=(*credentials, kubernetes.token)))
