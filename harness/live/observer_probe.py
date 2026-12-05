"""Collect lane-scoped evidence inside the observer pod."""
import json
import os
from pathlib import Path
import ssl
import sys
from urllib.request import Request, urlopen

from gateway_tls import verify_gateway

LANE = os.environ.get("LANE")
NAMESPACE = f"sre-bench-{LANE}"
ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
CPU_ENDPOINT = "https://sre-bench-cpu.sre-bench-observability.svc:8443/v1/catalog-cpu"
COUNTER = "container_cpu_cfs_throttled_periods_total"


def get(url, token, ca):
    request = Request(url, headers={"Authorization": "Bearer " + Path(token).read_text().strip()})
    with urlopen(request, context=ssl.create_default_context(cafile=ca), timeout=6) as response:
        return json.load(response)


def cpu():
    payload = get(CPU_ENDPOINT, "/cpu-token/token", "/ca/ca.pem")
    if payload["namespace"] != NAMESPACE or payload["metric"] != COUNTER:
        raise RuntimeError("Observer returned an unexpected namespace or metric")
    return {item["pod"]: (item["time_ms"], item["value"]) for item in payload["series"]}


def smoke():
    verify_gateway(LANE)
    events = get(f"https://kubernetes.default.svc/api/v1/namespaces/{NAMESPACE}/events?limit=1",
                 ACCOUNT / "token", ACCOUNT / "ca.crt")
    if events["kind"] != "EventList":
        raise RuntimeError("Observer failed to access lane events")
    return {"dns_tls": True, "namespace": NAMESPACE, "events": True, "cpu_series": len(cpu())}


if __name__ == "__main__":
    print(json.dumps({"cpu": cpu, "smoke": smoke}[sys.argv[1]]()))
