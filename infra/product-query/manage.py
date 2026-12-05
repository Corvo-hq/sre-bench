"""Provision and verify the K656 product reader using the operator's kubeconfig."""

import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import select
import ssl
import subprocess
import tempfile
import time

import yaml

from resources import API_SECRET, CA, DB_SECRET, HOST, NAME, NAMESPACE, OBS, documents
from resources import POLICY, TLS_SECRET, config_map, pin_documents
from render import LABELS
from server import READER, SETTINGS, TABLES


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


def create_secret(name, data, kind="Opaque"):
    obj = {
        "apiVersion": "v1", "kind": "Secret", "type": kind,
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": LABELS},
        "data": {key: base64.b64encode(value).decode() for key, value in data.items()},
    }
    kube("create", "-f", "-", payload=json.dumps(obj).encode(), sensitive=True)
    return obj


def secret_bytes(secret, key):
    return base64.b64decode(secret["data"][key], validate=True)


def tls_secret():
    existing = get("secret", TLS_SECRET, NAMESPACE, sensitive=True)
    if existing:
        return existing
    with tempfile.TemporaryDirectory(prefix="k656-product-tls-") as directory:
        cert, key = (Path(directory) / name for name in ("cert", "key"))
        command(["openssl", "req", "-new", "-x509", "-newkey", "ec",
                 "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc", "-days", "90",
                 "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST},DNS:localhost",
                 "-addext", "keyUsage=critical,digitalSignature",
                 "-addext", "extendedKeyUsage=serverAuth", "-out", str(cert), "-keyout", str(key)],
                sensitive=True)
        return create_secret(TLS_SECRET, {"tls.crt": cert.read_bytes(), "tls.key": key.read_bytes()},
                             "kubernetes.io/tls")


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
    rendered = list(pin_documents(documents()))
    apply(rendered[:1])
    db = get("secret", DB_SECRET, NAMESPACE, sensitive=True)
    api = get("secret", API_SECRET, NAMESPACE, sensitive=True)
    count = clickhouse_admin(f"SELECT count() FROM system.users WHERE name = '{READER}'").strip()
    if count not in (b"0", b"1") or (count == b"1" and db is None):
        raise CheckError("ClickHouse reader already exists without the K656 password Secret")
    if db is None:
        db = create_secret(DB_SECRET, {"password": secrets.token_hex(32).encode()})
    if api is None:
        api = create_secret(API_SECRET, {"api-key": secrets.token_hex(32).encode()})
    cert = secret_bytes(tls_secret(), "tls.crt").decode()
    password = secret_bytes(db, "password")
    if not re.fullmatch(rb"[0-9a-f]{64}", password) or not re.fullmatch(rb"[0-9a-f]{64}", secret_bytes(api, "api-key")):
        raise CheckError("A K656 query credential has the wrong format")

    if count == b"0":
        clickhouse_admin(reader_definition(password), sensitive=True)
    verify_grants(provisioning=True)
    apply([*rendered[1:], config_map(CA, NAMESPACE, {"ca.crt": cert})])
    kube("-n", NAMESPACE, "rollout", "status", f"deployment/{NAME}", "--timeout=75s")
    # Prove this workload can authenticate before reapplying grants to a preexisting account.
    kube("-n", NAMESPACE, "exec", f"deploy/{NAME}", "--", "python", "-B", "-c",
         "import sys; sys.path.insert(0, '/app'); import server; server.clickhouse('SELECT 1')",
         sensitive=True)
    for table in TABLES:
        clickhouse_admin(f"GRANT SELECT ON {table} TO {READER}")
    verify_grants()
    verify()


def verify():
    verify_grants()
    kube("-n", NAMESPACE, "exec", f"deploy/{NAME}", "--", "python", "-B", "-c",
         "import sys; sys.path.insert(0, '/app'); import server; server.verify_database()")
    api = get("secret", API_SECRET, NAMESPACE, sensitive=True)
    if api is None:
        raise CheckError("The product API Secret is missing")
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
    parser.add_argument("action", choices=("install", "verify"))
    args = parser.parse_args()
    try:
        {"install": install, "verify": verify}[args.action]()
    except CheckError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Product reader operation failed ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
