"""Serve filtered workload status and cgroup counters for authenticated K656 lanes."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import ssl
import sys
import time
import urllib.request

ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
CLUSTER_TLS = ssl.create_default_context(cafile=str(ACCOUNT / "ca.crt"))
API = "https://kubernetes.default.svc"
AUDIENCE = "sre-bench-observer"
COUNTER = "container_cpu_cfs_throttled_periods_total"
WORKLOADS = frozenset({
    "frontend-proxy", "checkout", "product-catalog", "shipping", "quote", "payment",
    "payment-mock", "accounting", "astronomy-db", "kafka", "valkey-cart",
})
TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
LANES = {f"sre-bench-lane-0{index}" for index in (1, 2)}
POD_LABEL = re.compile(r'(?:^|,)pod="(product-catalog-[a-z0-9-]+)"(?:,|$)')
LABEL = re.compile(r'(?:^|,)(namespace|container)="([a-z0-9-]+)"')


def request(url, body=None):
    method = "POST" if body is not None else "GET"
    headers = {"Authorization": "Bearer " + (ACCOUNT / "token").read_text().strip(),
               "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, context=CLUSTER_TLS, timeout=5) as response:
        return response.read(16_000_000)


def caller(header):
    scheme, _, token = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
        return None
    body = json.dumps({
        "apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview",
        "spec": {"token": token, "audiences": [AUDIENCE]},
    }).encode()
    status = json.loads(request(f"{API}/apis/authentication.k8s.io/v1/tokenreviews", body))["status"]
    if not status.get("authenticated") or AUDIENCE not in status.get("audiences", []):
        return None
    identity = status.get("user", {}).get("username", "").split(":")
    if (len(identity) == 4 and identity[:2] == ["system", "serviceaccount"]
            and identity[2] in LANES and identity[3] in (AUDIENCE, "sre-bench-lifecycle")):
        return identity[2], identity[3]
    return None


def node_counters(ip, namespace):
    metrics = request(f"https://{ip}:10250/metrics/cadvisor").decode()
    rows = {}
    for line in metrics.splitlines():
        if not line.startswith(COUNTER + "{"):
            continue
        labels, _, sample = line[len(COUNTER) + 1:].partition("} ")
        dimensions = dict(LABEL.findall(labels))
        pod = POD_LABEL.search(labels)
        if dimensions == {"namespace": namespace, "container": "product-catalog"} and pod:
            samples = sample.split()
            rows[pod.group(1)] = {"value": float(samples[0]),
                                  "time_ms": int(samples[1]) if len(samples) > 1 else time.time_ns() // 1_000_000}
    return rows


def counters(namespace):
    data = json.loads(request(f"{API}/api/v1/nodes?labelSelector=sre-bench%3Dtrue%2Csre-bench-card%3Dk656"))
    ips = [address["address"] for node in data["items"] if node["metadata"]["name"].startswith("gke-sre-bench-k656-")
           for address in node["status"]["addresses"] if address["type"] == "InternalIP"]
    if not ips:
        raise RuntimeError("No K656 nodes")
    output = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for values in pool.map(lambda ip: node_counters(ip, namespace), ips):
            output.update(values)
    return {"namespace": namespace, "metric": COUNTER, "series": [
        {"pod": pod, **data} for pod, data in sorted(output.items())
    ]}


def workload_status(namespace, name):
    url = f"{API}/apis/apps/v1/namespaces/{namespace}/deployments/{name}"
    deployment = json.loads(request(url))
    metadata, spec, status = (deployment[k] for k in ("metadata", "spec", "status"))
    containers = spec["template"]["spec"]["containers"]
    return {
        "metadata": {"name": name, "namespace": namespace, "generation": metadata["generation"]},
        "spec": {
            "replicas": spec["replicas"],
            "template": {"spec": {"containers": [
                {"name": container["name"], "image": container["image"]} for container in containers
            ]}},
        },
        "status": {field: status.get(field, 0)
                   for field in ("observedGeneration", "readyReplicas", "updatedReplicas")},
    }


class Observer(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        try:
            self.request.do_handshake()
        except OSError:
            self.close_connection = True
            raise ConnectionError("Incomplete TLS handshake") from None
        super().setup()

    def log_message(self, *_):
        pass

    def respond(self, status, data):
        body = json.dumps(data, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/readyz":
            self.respond(200, {"ready": True})
            return
        cpu = self.path == "/v1/catalog-cpu"
        prefix = "/v1/workloads/"
        workload = self.path.removeprefix(prefix)
        if not cpu and (not self.path.startswith(prefix) or workload not in WORKLOADS):
            self.respond(404, {"error": "Unknown endpoint"})
            return
        try:
            identity = caller(self.headers.get("Authorization"))
            account = AUDIENCE if cpu else "sre-bench-lifecycle"
            if identity is None or identity[1] != account:
                self.respond(403, {"error": "Matching lane identity required"})
                return
            namespace = identity[0]
            data = counters(namespace) if cpu else workload_status(namespace, workload)
        except (OSError, RuntimeError, ValueError, KeyError):
            self.respond(503, {"error": "K656 metrics or identity service unavailable"})
            return
        self.respond(200, data)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, address):
        # Readiness probes and clients can leave before completing TLS.
        if not isinstance(sys.exception(), OSError):
            super().handle_error(request, address)


def main():
    http = Server(("0.0.0.0", 8443), Observer)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    http.socket = tls.wrap_socket(http.socket, server_side=True, do_handshake_on_connect=False)
    http.serve_forever()


if __name__ == "__main__":
    main()
