"""Read native Alertmanager deliveries from the existing webhook receiver."""
import json
import subprocess

from injector.control import KubeConfigMaps


def alertmanager_receiver(kubeconfig, context):
    client = KubeConfigMaps(kubeconfig, context)
    command = [*client.command, "--namespace", "sre-bench-observability", "logs",
               "deployment/alert-receiver", "--since=15m", "--tail=500", "--limit-bytes=2097152"]

    def poll(alerts):
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
        return ingest_receiver_log(alerts, result.stdout)

    return poll


def ingest_receiver_log(alerts, output):
    accepted = 0
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            # The log byte limit can leave a partial line at the boundary.
            continue
        if isinstance(entry, dict) and isinstance(entry.get("received_at"), str) and "payload" in entry:
            accepted += alerts.ingest("alertmanager", entry["payload"], received_at=entry["received_at"])
    return accepted
