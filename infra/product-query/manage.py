"""Provision and verify the K656 product reader using the operator's kubeconfig."""

import argparse
import base64
from contextlib import closing
import hashlib
import http.client
from ipaddress import ip_network
import json
import os
from pathlib import Path
import re
import secrets
import select
import ssl
import subprocess
import time

import yaml

from resources import (API_SECRET, CA, CA_SECRET, DB_SECRET, HOST, NAME, NAMESPACE, OBS,
                       RUNNER_NAMESPACE, TLS_SECRET, config_map, documents, namespaces, pin_documents)
from render import LABELS
from server import READER, SETTINGS, TABLES
from tls import VERIFY_MINIMUM, create_ca, issue, signed_by


class CheckError(RuntimeError):
    pass


def command(argv, payload=None, *, sensitive=False):
    result = subprocess.run(argv, input=payload, capture_output=True, check=False, timeout=90)
    if result.returncode:
        if sensitive:
            raise CheckError("A credential or access provisioning command failed")
        raise CheckError(result.stderr.decode(errors="replace").strip() or "A provisioning command failed")
    return result.stdout


def kube(*args, payload=None, sensitive=False):
    return command(["kubectl", "--context", os.environ["SRE_BENCH_CONTEXT"], *args],
                   payload, sensitive=sensitive)


def get(kind, name, namespace=None, *, sensitive=False):
    scope = ("-n", namespace) if namespace else ()
    raw = kube(*scope, "get", kind, name, "--ignore-not-found", "-o", "json", sensitive=sensitive)
    if not raw:
        return None
    obj = json.loads(raw)
    if any(obj["metadata"].get("labels", {}).get(key) != value for key, value in LABELS.items()):
        raise CheckError(f"K656 ownership check failed for {kind}/{name}")
    return obj


def write_secret(name, data, *, namespace=NAMESPACE, kind="Opaque", previous=None):
    obj = {
        "apiVersion": "v1", "kind": "Secret", "type": kind,
        "metadata": {"name": name, "namespace": namespace, "labels": LABELS},
        "data": {key: base64.b64encode(value).decode() for key, value in data.items()},
    }
    if previous:
        obj["metadata"]["resourceVersion"] = previous["metadata"]["resourceVersion"]
    action = "replace" if previous else "create"
    return json.loads(kube(action, "-f", "-", "-o", "json", payload=json.dumps(obj).encode(), sensitive=True))


def secret_bytes(secret, key):
    return base64.b64decode(secret["data"][key], validate=True)


def issuer():
    ca = get("secret", CA_SECRET, NAMESPACE, sensitive=True)
    if not ca:
        cert, key = create_ca()
        ca = write_secret(CA_SECRET, {"ca.crt": cert, "ca.key": key})
    return ca


def publish_trust(bundle):
    apply([config_map(CA, namespace, {"ca.crt": bundle.decode("ascii")})
           for namespace in (NAMESPACE, RUNNER_NAMESPACE)])


def prepare_tls():
    apply(namespaces())
    ca = secret_bytes(issuer(), "ca.crt")
    leaf = get("secret", TLS_SECRET, NAMESPACE, sensitive=True)
    if leaf and not signed_by(secret_bytes(leaf, "tls.crt"), ca):
        current_trust = get("configmap", CA, NAMESPACE)
        existing = (current_trust["data"]["ca.crt"].encode("ascii") if current_trust
                    else secret_bytes(leaf, "tls.crt"))
        ca = existing if ca in existing else existing + ca
    publish_trust(ca)
    print("Reader trust is staged in both namespaces")


def api_endpoints():
    service = json.loads(kube("-n", "default", "get", "service", "kubernetes", "-o", "json"))["spec"]
    slices = json.loads(kube("-n", "default", "get", "endpointslices",
                             "-l", "kubernetes.io/service-name=kubernetes", "-o", "json"))["items"]
    endpoints = {(str(ip_network(ip)), port["port"]) for ip in service["clusterIPs"]
                 for port in service["ports"] if port["name"] == "https"}
    endpoints.update((str(ip_network(ip)), port["port"]) for item in slices for ep in item["endpoints"]
                     for ip in ep["addresses"] for port in item["ports"] if port.get("port"))
    if not endpoints:
        raise CheckError("Could not find the Kubernetes HTTPS API endpoints for TLS renewal")
    return sorted(endpoints)


def clickhouse_admin(sql, *, sensitive=False):
    data = kube("-n", OBS, "get", "pods", "-l", "clickhouse.altinity.com/chi=signoz-clickhouse",
                "--field-selector=status.phase=Running", "-o", "json")
    pods = json.loads(data)["items"]
    if len(pods) != 1:
        raise CheckError("Expected one running K656 ClickHouse pod")
    return kube("-n", OBS, "exec", "-i", pods[0]["metadata"]["name"], "-c", "clickhouse", "--",
                "clickhouse-client", "--host", "127.0.0.1", "--multiquery",
                payload=sql.encode(), sensitive=sensitive)


def apply(resources):
    resources = tuple(resources)
    for item in resources:
        metadata = item["metadata"]
        get(item["kind"], metadata["name"], metadata.get("namespace"))
    kube("apply", "--server-side", "--field-manager=k656-product-query", "-f", "-",
         payload=yaml.safe_dump_all(resources, sort_keys=False).encode())


def reader_definition(password):
    digest = hashlib.sha256(password).hexdigest()
    settings = ", ".join(f"{name} = {value}" for name, value in SETTINGS.items())
    return f"""
        CREATE USER {READER} IDENTIFIED WITH sha256_hash BY '{digest}'
        SETTINGS {settings}
    """


def verify_grants(*, provisioning=False):
    actual = clickhouse_admin(f"""
        SELECT database, table, access_type, grant_option, is_partial_revoke
        FROM system.grants WHERE user_name = '{READER}'
        ORDER BY database, table FORMAT TSV;
        SELECT count() FROM system.role_grants WHERE user_name = '{READER}' FORMAT TSV;
    """).decode().splitlines()
    tables = ["\t".join((*table.split("."), "SELECT", "0", "0")) for table in sorted(TABLES)]
    expected = [*tables, "0"]
    if provisioning and actual[-1:] == ["0"] and set(actual[:-1]) <= set(tables):
        return
    if actual != expected:
        raise CheckError("ClickHouse reader grants differ from the four telemetry-table SELECTs")


def install():
    endpoints = api_endpoints()
    apply(namespaces())
    leaf = get("secret", TLS_SECRET, NAMESPACE, sensitive=True)
    ca = issuer()
    cert = secret_bytes(ca, "ca.crt")
    legacy_leaf = leaf and not signed_by(secret_bytes(leaf, "tls.crt"), cert)
    if legacy_leaf:
        trust = get("configmap", CA, NAMESPACE)
        if not trust or cert.decode("ascii") not in trust["data"]["ca.crt"]:
            raise CheckError("Run prepare-tls and refresh runner trust before upgrading the existing TLS leaf")
    else:
        publish_trust(cert)
    if not leaf or legacy_leaf:
        keys = issue(cert, secret_bytes(ca, "ca.key"), HOST)
        write_secret(TLS_SECRET, keys, kind="kubernetes.io/tls", previous=leaf)

    db = get("secret", DB_SECRET, NAMESPACE, sensitive=True)
    api = get("secret", API_SECRET, NAMESPACE, sensitive=True)
    count = clickhouse_admin(f"SELECT count() FROM system.users WHERE name = '{READER}'").strip()
    if count not in (b"0", b"1") or (count == b"1" and db is None):
        raise CheckError("ClickHouse reader already exists without the K656 password Secret")
    if db is None:
        db = write_secret(DB_SECRET, {"password": secrets.token_hex(32).encode()})
    if api is None:
        api = write_secret(API_SECRET, {"api-key": secrets.token_hex(32).encode()})
    password = secret_bytes(db, "password")
    api_key = secret_bytes(api, "api-key")
    if not re.fullmatch(rb"[0-9a-f]{64}", password) or not re.fullmatch(rb"[0-9a-f]{64}", api_key):
        raise CheckError("A K656 query credential has the wrong format")
    mirror = get("secret", API_SECRET, RUNNER_NAMESPACE, sensitive=True)
    if not mirror or secret_bytes(mirror, "api-key") != api_key:
        write_secret(API_SECRET, {"api-key": api_key}, namespace=RUNNER_NAMESPACE, previous=mirror)

    if count == b"0":
        clickhouse_admin(reader_definition(password), sensitive=True)
    verify_grants(provisioning=True)
    apply(pin_documents(documents(endpoints)))
    kube("-n", NAMESPACE, "rollout", "status", f"deployment/{NAME}", "--timeout=75s")
    # Prove this workload can authenticate before reapplying grants to a preexisting account.
    kube("-n", NAMESPACE, "exec", f"deploy/{NAME}", "--", "python", "-B", "-c",
         "import sys; sys.path.insert(0, '/app'); import server; server.clickhouse('SELECT 1')",
         sensitive=True)
    for table in TABLES:
        clickhouse_admin(f"GRANT SELECT ON {table} TO {READER}")
    if get("networkpolicy", "product-runner", NAMESPACE):
        kube("-n", NAMESPACE, "delete", "networkpolicy", "product-runner")
    publish_trust(cert)
    verify()


def verify():
    verify_grants()
    denials = kube("-n", NAMESPACE, "exec", f"deploy/{NAME}", "--", "python", "-B", "-c",
                   "import sys; sys.path.insert(0, '/app'); import server; "
                   "server.verify_database(); server.verify_denials()")
    print(denials.decode().strip())
    api = get("secret", API_SECRET, NAMESPACE, sensitive=True)
    mirror = get("secret", API_SECRET, RUNNER_NAMESPACE, sensitive=True)
    if not api or not mirror or secret_bytes(api, "api-key") != secret_bytes(mirror, "api-key"):
        raise CheckError("The two product API Secret references must hold the same key")
    if get("secret", DB_SECRET, RUNNER_NAMESPACE, sensitive=True):
        raise CheckError("The ClickHouse password must be kept out of the runner namespace")
    key = secret_bytes(api, "api-key").decode("ascii")
    cert = get("configmap", CA, NAMESPACE)
    tls = ssl.create_default_context(cadata=cert["data"]["ca.crt"])
    argv = ["kubectl", "--context", os.environ["SRE_BENCH_CONTEXT"], "-n", NAMESPACE,
            "port-forward", f"service/{NAME}", "--address=127.0.0.1", ":443"]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as forward:
        try:
            available, _, _ = select.select([forward.stdout], [], [], 12)
            match = re.search(rb"127\.0\.0\.1:(\d+)", forward.stdout.readline()) if available else None
            if not match:
                raise CheckError("Could not forward the private query service")
            port = int(match[1])

            def request(method, path, expected, credential=None, fields=None):
                conn = http.client.HTTPSConnection("localhost", port, timeout=12, context=tls)
                headers = {"Content-Type": "application/json"}
                if credential:
                    headers["Authorization"] = "Bearer " + credential
                try:
                    conn.request(method, path, json.dumps(fields), headers)
                    response = conn.getresponse()
                    response_data = json.loads(response.read())
                    if response.status != expected:
                        raise CheckError(f"{method} {path} returned HTTP {response.status}; expected {expected}")
                    return response_data
                finally:
                    conn.close()

            with closing(http.client.HTTPSConnection("localhost", port, timeout=12, context=tls)) as peer:
                peer.connect()
                expiry = ssl.cert_time_to_seconds(peer.sock.getpeercert()["notAfter"])
                if expiry - time.time() < VERIFY_MINIMUM:
                    raise CheckError("Reader TLS certificate expires in less than 14 days")

            now = int(time.time() * 1000)
            scope = {"lane": "lane-01", "start_ms": now - 900_000, "end_ms": now, "limit": 3}
            request("GET", "/healthz", 200)
            request("POST", "/v1/logs", 401, fields=scope)
            request("POST", "/v1/logs", 401, credential="invalid", fields=scope)
            request("POST", "/v1/logs", 400, key, {**scope, "sql": "SELECT 1"})
            request("POST", "/api/v5/query_range", 404, key, scope)
            request("POST", "/api/v2/dashboards", 404, key, {})
            for lane in ("lane-01", "lane-02"):
                scoped = {**scope, "lane": lane}
                logs = request("POST", "/v1/logs", 200, key, scoped)
                traces = request("POST", "/v1/traces", 200, key, scoped)
                names = request("POST", "/v1/metric-names", 200, key, scoped)["rows"]
                for metric in [row["metric"] for row in names] or ["srebench.parity.count"]:
                    samples = request("POST", "/v1/metrics", 200, key, {**scoped, "metric": metric})["rows"]
                    if samples:
                        break
                print(f"{lane}: log rows={len(logs['rows'])}, trace rows={len(traces['rows'])}, "
                      f"metric names={len(names)}, metric samples={len(samples)}")
        finally:
            forward.terminate()
            try:
                forward.wait(timeout=5)
            except subprocess.TimeoutExpired:
                forward.kill()
    print("TLS, bearer checks, route limits, and ClickHouse SELECT-only grants verified")


def main():
    parser = argparse.ArgumentParser()
    actions = {"prepare-tls": prepare_tls, "install": install, "verify": verify}
    parser.add_argument("action", choices=actions)
    args = parser.parse_args()
    try:
        actions[args.action]()
    except CheckError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Product reader operation failed ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
