"""Check review-related access with real lane service accounts and ephemeral pods."""

import json
import uuid

from baseline import kube
from render import GKE_POOL_LABEL, LABELS, LANE_POOL, LANES, OBS, ROOT, place_on_observability_pool

IMAGES = json.loads((ROOT / "images.json").read_text())
API_PROBE = r"""
import json, os, ssl
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

namespace = os.environ["NAMESPACE"]
account = os.environ["ACCOUNT"]
other = "sre-bench-lane-02" if namespace.endswith("01") else "sre-bench-lane-01"
kube_identity = Path("/var/run/secrets/kubernetes.io/serviceaccount")
kube_tls = ssl.create_default_context(cafile=str(kube_identity / "ca.crt"))
broker_tls = ssl.create_default_context(cafile="/ca/ca.pem")

def get(base, path, token, tls, expected):
    request = Request(base + path, headers={"Authorization": "Bearer " + token.read_text().strip()})
    try:
        with urlopen(request, context=tls, timeout=8) as response:
            assert response.status == expected, (path, response.status, expected)
            return json.load(response)
    except HTTPError as error:
        assert error.code == expected, (path, error.code, expected)

prefix = f"/api/v1/namespaces/{namespace}"
apps = f"/apis/apps/v1/namespaces/{namespace}"
checks = {
    f"{prefix}/secrets/sre-bench-lane-db": 403,
    f"{prefix}/secrets": 403,
    f"{prefix}/pods": 403,
    f"{prefix}/pods/{os.environ['DB_POD']}": 403,
    f"{apps}/deployments": 403,
    f"{apps}/deployments/astronomy-db": 403,
    f"{apps}/deployments/accounting": 403,
    f"{apps}/deployments/product-catalog": 403,
    f"/api/v1/namespaces/{other}/events": 403,
}
if account == "sre-bench-observer":
    checks[f"{prefix}/events"] = 200
for path, expected in checks.items():
    get("https://kubernetes.default.svc", path, kube_identity / "token", kube_tls, expected)

broker = "https://sre-bench-cpu.sre-bench-observability.svc:8443"
path = "/v1/workloads/accounting"
token = Path("/identity/token")
if account == "sre-bench-lifecycle":
    status = get(broker, path, token, broker_tls, 200)
    assert status["metadata"]["namespace"] == namespace
    assert set(status["metadata"]) == {"name", "namespace", "generation"}
    assert set(status["spec"]) == {"replicas", "template"}
    assert all(set(container) == {"name", "image"}
               for container in status["spec"]["template"]["spec"]["containers"])
    assert set(status["status"]) == {"observedGeneration", "updatedReplicas", "readyReplicas"}
    get(broker, "/v1/catalog-cpu", token, broker_tls, 403)
else:
    get(broker, path, token, broker_tls, 403)
    status = get(broker, "/v1/catalog-cpu", token, broker_tls, 200)
    assert status["namespace"] == namespace
print(account, "credential access denied; lane-scoped API verified")
"""
SQL_PROBE = r"""
set -eu
dsn=$(cat /db/dsn)
credentials=${dsn#postgresql://}
export PGPASSWORD=${credentials#*:}
PGPASSWORD=${PGPASSWORD%%@*}
export PGUSER=sre_bench_observer PGHOST=astronomy-db PGDATABASE=astronomy_db PGCONNECT_TIMEOUT=5
[ "$(psql -XAtq -v ON_ERROR_STOP=1 -c 'SELECT sre_bench_health.pg_hba_ready()')" = t ] || {
    printf 'Unexpected K656 pg_hba rules.\n' >&2
    exit 1
}
psql -Xq -v ON_ERROR_STOP=1 -c 'SELECT order_id, k656_recorded_at FROM accounting."order" LIMIT 1' >/dev/null
psql -Xq -v ON_ERROR_STOP=1 -c 'SELECT count(*) FROM accounting.shipping WHERE order_id IS NULL' >/dev/null
psql -Xq -v ON_ERROR_STOP=1 <<'SQL' >/dev/null
SET default_transaction_read_only=off;
DO $probe$
BEGIN
    BEGIN
        PERFORM rolpassword FROM pg_authid LIMIT 1;
        RAISE EXCEPTION 'Observer unexpectedly can read role credentials';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    BEGIN
        UPDATE accounting."order" SET order_id=order_id WHERE false;
        RAISE EXCEPTION 'Observer unexpectedly has write privileges';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
END
$probe$;
SQL
if rejection=$(LC_ALL=C PGSSLMODE=disable PGUSER=postgres psql -Xq -c 'SELECT 1' 2>&1); then
    printf 'Unexpected successful remote PostgreSQL administrator login.\n' >&2
    exit 1
fi
if ! printf '%s\n' "$rejection" | grep -Fq 'pg_hba.conf rejects connection'; then
    printf 'Remote PostgreSQL administrator login did not fail at the pg_hba rule.\n' >&2
    exit 1
fi
printf 'Observer SQL read allowed; writes denied and pg_hba rejected remote PostgreSQL administrator login.\n'
"""
COLLECTOR_PROBE = r"""
import os, socket

own, other = os.environ["LANE"], os.environ["OTHER"]
obs = "sre-bench-observability"
for name, port, allowed in [
    (f"otel-fanout-{own}.{obs}", 4317, True),
    (f"otel-fanout-{other}.{obs}", 4317, False),
    (f"prometheus.{obs}", 9090, False),
    (f"loki.{obs}", 3100, False),
    ("astronomy-db", 5432, False),
]:
    socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
    try:
        with socket.create_connection((name, port), timeout=2):
            connected = True
    except OSError:
        connected = False
    assert connected == allowed, (name, port, connected)
print("Collector reaches its central OTLP receiver only; backend queries and DB denied.")
"""
BACKEND_EGRESS_PROBE = r"""
import socket

with socket.create_connection(("prometheus", 9090), timeout=4):
    pass
for address in [("kubernetes.default.svc", 443), ("1.1.1.1", 443)]:
    try:
        with socket.create_connection(address, timeout=3):
            raise AssertionError(f"Unapproved backend egress to {address}")
    except OSError:
        pass
print("Observability backend can reach cluster DNS and Prometheus; direct API and internet egress denied.")
"""


def probe(namespace, name, labels, image, command, volumes=(), mounts=(), account=None, env=None):
    name = f"k656-review-{name}-{uuid.uuid4().hex[:8]}"
    container = {"name": "probe", "image": IMAGES[image], "command": command, "volumeMounts": mounts,
                 "env": [{"name": k, "value": v} for k, v in (env or {}).items()]}
    spec = {"restartPolicy": "Never", "activeDeadlineSeconds": 90,
            "automountServiceAccountToken": account is not None, "containers": [container], "volumes": volumes}
    if namespace == OBS:
        place_on_observability_pool(spec)
    else:
        spec["nodeSelector"] = {GKE_POOL_LABEL: LANE_POOL}
    if account:
        spec["serviceAccountName"] = account
    kube("create", "-f", "-", input_text=json.dumps({
        "apiVersion": "v1", "kind": "Pod", "metadata": {
            "name": name, "namespace": namespace, "labels": LABELS | labels,
        }, "spec": spec,
    }))
    try:
        print(kube("-n", namespace, "logs", "-f", name, "--pod-running-timeout=90s").strip(), flush=True)
        kube("-n", namespace, "wait", f"pod/{name}", "--for=jsonpath={.status.phase}=Succeeded", "--timeout=10s")
    finally:
        kube("-n", namespace, "delete", f"pod/{name}", "--ignore-not-found", "--wait=false")


def main():
    probe(OBS, "backend-egress", {}, "python:3.13.9-alpine", ["python", "-c", BACKEND_EGRESS_PROBE])
    ca = {"name": "ca", "configMap": {"name": "sre-bench-gateway-ca"}}
    identity = {"name": "identity", "projected": {"sources": [
        {"serviceAccountToken": {"audience": "sre-bench-observer", "expirationSeconds": 3600, "path": "token"}},
    ]}}
    db = {"name": "db", "secret": {"secretName": "sre-bench-observer-db"}}
    for lane, other in (LANES, LANES[::-1]):
        ns = f"sre-bench-{lane}"
        print(ns, flush=True)
        db_pod = kube("-n", ns, "get", "pods", "-l", "app.kubernetes.io/component=astronomy-db",
                      "-o", "jsonpath={.items[0].metadata.name}").strip()
        if not db_pod:
            raise RuntimeError(f"{ns}: no astronomy-db Pod to verify")
        for account, labels in (
            ("sre-bench-observer", {"sre-bench-observer-client": "true"}),
            ("sre-bench-lifecycle", {"app": "sre-bench-lifecycle"}),
        ):
            probe(ns, account, labels, "python:3.13.9-alpine", ["python", "-c", API_PROBE],
                  [ca, identity], [{"name": volume, "mountPath": f"/{volume}", "readOnly": True}
                                   for volume in ("ca", "identity")],
                  account=account, env={"NAMESPACE": ns, "ACCOUNT": account, "DB_POD": db_pod})
        probe(ns, "sql", {"sre-bench-observer-client": "true"}, "postgres:18.4", ["bash", "-c", SQL_PROBE],
              [db], [{"name": "db", "mountPath": "/db", "readOnly": True}])
        probe(ns, "collector", {"sre-bench-app": "otel-collector", "sre-bench-collector-role": "probe"},
              "python:3.13.9-alpine", ["python", "-c", COLLECTOR_PROBE], env={"LANE": lane, "OTHER": other})


if __name__ == "__main__":
    main()
