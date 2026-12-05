"""Install and access the lane observer with the infra-provided identities."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from injector.control import KubeConfigMaps, Lane

from .deploy import IMAGE, MANAGER, command, labels, wait_ready

NAME = "sre-bench-harness-observer"
POSTGRES = "docker.io/library/postgres:18.4@sha256:a02db8cac496f15b094798a38254f14d6e00741f709360e5e00bb6668ea31636"
SOURCE = Path(__file__).parent


def install(client, lane):
    selector = {"app": NAME}
    metadata = {"name": NAME, "namespace": lane.namespace, "labels": labels(lane)}
    data = {name: (SOURCE / name).read_text()
            for name in ("observer_probe.py", "gateway_tls.py")}
    security = {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]}}
    resources = {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}}
    volumes = {
        "code": {"configMap": {"name": NAME}},
        "ca": {"configMap": {"name": "sre-bench-gateway-ca"}},
        "db": {"secret": {"secretName": "sre-bench-observer-db"}},
        "cpu-token": {"projected": {"sources": [{"serviceAccountToken": {
            "audience": "sre-bench-observer", "expirationSeconds": 3600, "path": "token",
        }}]}},
    }
    containers = []
    for name, image, mounts in (
        ("probe", IMAGE, ("code", "ca", "cpu-token")),
        ("sql", POSTGRES, ("db",)),
    ):
        containers.append({
            "name": name, "image": image, "command": ["sleep", "infinity"],
            "env": [{"name": "LANE", "value": lane.name}],
            "securityContext": security, "resources": resources,
            "volumeMounts": [{"name": mount, "mountPath": f"/{mount}", "readOnly": True}
                             for mount in mounts],
        })
    items = [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata, "data": data},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": metadata, "spec": {
            "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": selector},
            "template": {
                "metadata": {
                    "labels": labels(lane) | selector | {"sre-bench-observer-client": "true",
                                                         "sre-bench-https-client": "true"},
                    "annotations": {"sre-bench-runtime-sha256": sha256(
                        json.dumps(data, sort_keys=True).encode()).hexdigest()},
                },
                "spec": {
                    "serviceAccountName": "sre-bench-observer", "automountServiceAccountToken": True,
                    "enableServiceLinks": False, "securityContext": {
                        "runAsNonRoot": True, "runAsUser": 65534, "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": containers,
                    "volumes": [{"name": name, **volume} for name, volume in volumes.items()],
                },
            },
        }},
    ]
    lane_owner = ('jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
                  '{.metadata.labels.sre-bench-lane}')
    ownership = lane_owner + r'{"|"}{.metadata.labels.app\.kubernetes\.io/managed-by}'
    namespace = command(client, lane, ["get", "namespace", lane.namespace, "-o", lane_owner])
    if namespace != f"true|k656|{lane.name}":
        raise PermissionError("Unexpected observer namespace")
    for obj in items:
        previous = command(client, lane, ["get", obj["kind"], NAME, "--ignore-not-found", "-o", ownership])
        if previous and previous != f"true|k656|{lane.name}|{MANAGER}":
            raise PermissionError("Unexpected observer ownership")
    command(client, lane, ["apply", "-f", "-"], {"apiVersion": "v1", "kind": "List", "items": items})
    wait_ready(client, lane, NAME)


def query(client, lane, operation, sql=None):
    target = [*client.command, "--namespace", lane.namespace, "exec", "-i", f"deploy/{NAME}"]
    if operation == "sql":
        args = ["-c", "sql", "--", "sh", "-ec",
                'exec psql -XAtq -v ON_ERROR_STOP=1 --dbname="$(cat /db/dsn)"']
    elif operation in {"cpu", "smoke"}:
        args = ["-c", "probe", "--", "python", "-B", "/code/observer_probe.py", operation]
    else:
        raise ValueError("Unknown observer operation")
    result = subprocess.run([*target, *args], text=True, input=sql, capture_output=True, timeout=20)
    if result.returncode:
        raise RuntimeError(f"Lane observer {operation} query failed")
    return json.loads(result.stdout)


def require_pg_hba_ready(client, lane):
    try:
        ready = query(client, lane, "sql", "SELECT to_json(sre_bench_health.pg_hba_ready());")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise RuntimeError("The lane observer could not verify PostgreSQL pg_hba readiness") from error
    if ready is not True:
        raise RuntimeError("PostgreSQL pg_hba rules did not pass the lane readiness check")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("operation", choices=("install", "smoke"))
    args = parser.parse_args()
    client = KubeConfigMaps(args.kubeconfig, args.context, writable=args.operation == "install")
    if args.operation == "install":
        install(client, args.lane)
    else:
        facts = query(client, args.lane, "smoke")
        facts["sql"] = query(client, args.lane, "sql", """SELECT json_build_object(
            'readonly', current_setting('transaction_read_only'),
            'observer', current_user = 'sre_bench_observer',
            'column_access', has_column_privilege('accounting."order"', 'k656_recorded_at', 'SELECT')
        );""")
        print(json.dumps(facts))


if __name__ == "__main__":
    main()
