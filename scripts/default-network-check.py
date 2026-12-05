"""Check Compute's default network and firewall resources against the K656 API activation."""
from datetime import datetime, timedelta
import json
import sys

kind, enabled_at = sys.argv[1:]
start = datetime.fromisoformat(enabled_at)
resources = json.load(sys.stdin)
end = start + timedelta(minutes=10)

if kind == "network":
    network = resources
    sys.exit(not (
        network.get("autoCreateSubnetworks")
        and network.get("description") == "Default network for the project"
        and not network.get("peerings")
        and start <= datetime.fromisoformat(network["creationTimestamp"]) < end
    ))

rules = {
    "default-allow-icmp": (["0.0.0.0/0"], [{"IPProtocol": "icmp"}]),
    "default-allow-internal": (["10.128.0.0/9"], [
        {"IPProtocol": "tcp", "ports": ["0-65535"]},
        {"IPProtocol": "udp", "ports": ["0-65535"]}, {"IPProtocol": "icmp"}]),
    "default-allow-rdp": (["0.0.0.0/0"], [{"IPProtocol": "tcp", "ports": ["3389"]}]),
    "default-allow-ssh": (["0.0.0.0/0"], [{"IPProtocol": "tcp", "ports": ["22"]}]),
}
for rule in resources:
    if not rule["network"].endswith("/networks/default"):
        continue
    if (rules.get(rule["name"]) != (rule.get("sourceRanges"), rule.get("allowed"))
            or rule.get("direction") != "INGRESS"
            or not start <= datetime.fromisoformat(rule["creationTimestamp"]) < end
            or any(rule.get(field) for field in ("targetTags", "sourceTags", "targetServiceAccounts", "sourceServiceAccounts"))):
        sys.exit("Unverified firewall rule on default network")
    print(rule["name"])
