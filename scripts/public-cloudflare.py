#!/usr/bin/env python3
"""Verify Cloudflare rollout inputs or install the tunnel credential directly into Kubernetes."""
import argparse
import base64
import fnmatch
import json
import os
import re
import socket
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

ACCOUNT_ZONE = "corvoai.io"
NAMESPACE = "sre-bench-public"
CONTEXT = "gke_corvo-qa_asia-east1-b_sre-bench-k656"
TUNNEL_NAME = "sre-bench-k656-public"
PUBLIC_HOSTS = {
    "shop_1": "bench-shop-1.corvoai.io",
    "shop_2": "bench-shop-2.corvoai.io",
    "signoz": "bench-signoz.corvoai.io",
    "prometheus": "bench-prometheus.corvoai.io",
    "cases": "bench-cases.corvoai.io",
}


def cloudflare(path, params=None):
    url = "https://api.cloudflare.com/client/v4/" + path
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]})
    with urlopen(request, timeout=20) as response:
        body = json.load(response)
    if not body.get("success"):
        raise ValueError("Cloudflare rejected the request")
    return body


def list_resources(path, params=None):
    page = 1
    while True:
        response = cloudflare(path, {**(params or {}), "page": page, "per_page": 50})
        rows = response["result"]
        yield from rows
        total_pages = response.get("result_info", {}).get("total_pages")
        last_page = page >= total_pages if total_pages is not None else len(rows) < 50
        if last_page:
            return
        page += 1


def ids(inputs):
    if not all(re.fullmatch(r"[0-9a-f]{32}", inputs[key]) for key in ("account_id", "zone_id")):
        raise ValueError("Account or zone ID is invalid")
    zone = cloudflare(f"zones/{inputs['zone_id']}")["result"]
    if zone["name"] != ACCOUNT_ZONE or zone["account"]["id"] != inputs["account_id"] or zone["status"] != "active":
        raise ValueError("Zone must be the active corvoai.io zone in the configured account")
    return inputs["account_id"], inputs["zone_id"]


def discover():
    zones = list(list_resources("zones", {"name": ACCOUNT_ZONE}))
    if len(zones) != 1:
        raise ValueError("Expected a single corvoai.io zone")
    zone = zones[0]
    account = zone["account"]["id"]
    organization = cloudflare(f"accounts/{account}/access/organizations")["result"]
    team_domain = organization["auth_domain"]
    team = team_domain.removesuffix(".cloudflareaccess.com")
    if team == team_domain:
        raise ValueError("Access organization has an unexpected authentication domain")
    providers = list_resources(f"accounts/{account}/access/identity_providers")
    print(json.dumps({
        "account_id": account, "zone_id": zone["id"], "access_team": team,
        "access_key_ips": sorted({x[4][0] for x in socket.getaddrinfo(team_domain, 443, socket.AF_INET)}),
        "identity_providers": [{k: row[k] for k in ("id", "name", "type")} for row in providers],
    }, indent=2))


def app_domains(app):
    domains = [app.get("domain"), *(app.get("self_hosted_domains") or []),
               *(dest.get("uri") for dest in (app.get("destinations") or []))]
    return {urlsplit(domain if "://" in domain else "//" + domain)
            for domain in filter(None, domains)}


def verify(inputs, operation, owned_apps, observability_only, demo_only=False):
    account, zone = ids(inputs)
    hosts = inputs.get("hostnames", PUBLIC_HOSTS)
    pattern = r"bench-[a-z0-9](?:[a-z0-9-]{0,55}[a-z0-9])?\.corvoai\.io"
    if (hosts.keys() != PUBLIC_HOSTS.keys() or len(set(hosts.values())) != 5
            or any(not re.fullmatch(pattern, host) for host in hosts.values())):
        raise ValueError("Expected five distinct bench-* hostnames directly under corvoai.io")
    if demo_only:
        services = Path(__file__).resolve().parents[1] / "infra/demo/services.json"
        hosts = {key: f"bench-{key}.corvoai.io" for key in ["demo", *json.loads(services.read_text())]}
        overlap = set(hosts.values()) & set(inputs.get("hostnames", PUBLIC_HOSTS).values())
        if overlap:
            raise ValueError("Demo hostnames overlap existing bench routes")
    dns_keys = ("signoz", "prometheus") if observability_only else hosts.keys()
    for key in dns_keys:
        if any(list_resources(f"zones/{zone}/dns_records", {"name.exact": hosts[key]})):
            raise ValueError(f"DNS already has a record at {hosts[key]}")

    active_names = {
        name
        for pack in list_resources(f"zones/{zone}/ssl/certificate_packs")
        if pack["status"] == "active"
        for name in pack["hosts"]
    }
    for host in hosts.values():
        if host not in active_names and f"*.{ACCOUNT_ZONE}" not in active_names:
            raise ValueError(f"No active edge certificate covers {host}")

    mode = inputs.get("access_idp_mode", "google")
    allowed = {"google": "google-apps", "email_pin": "onetimepin"}[mode]
    if mode == "email_pin" and inputs.get("email_pin_approved") is not True:
        raise ValueError("Email PIN requires approval of the company mailbox controls")
    providers = list_resources(f"accounts/{account}/access/identity_providers")
    if not any(row["id"] == inputs["access_idp_id"] and row["type"] == allowed for row in providers):
        raise ValueError("The selected Access identity provider is missing or does not match the selected mode")
    team_domain = cloudflare(f"accounts/{account}/access/organizations")["result"]["auth_domain"]
    if team_domain != f"{inputs['access_team']}.cloudflareaccess.com":
        raise ValueError("The Access team does not match the selected account")
    for app in list_resources(f"accounts/{account}/access/apps"):
        domains = app_domains(app)
        for key, host in hosts.items():
            owned = (
                app.get("id") == owned_apps.get(key)
                and app.get("name") == f"{TUNNEL_NAME} {key}"
                and domains
                and all(domain.netloc.lower() == host and domain.path in ("", "/")
                        and not domain.query and not domain.fragment for domain in domains)
            )
            if not owned and any(fnmatch.fnmatchcase(host, domain.hostname or "") for domain in domains):
                raise ValueError(f"Existing Access application overlaps {host}")
    print("Cloudflare preflight passed" if operation == "preflight" else "Requested publication checks passed")


def install_token(inputs, tunnel_id):
    account, _ = ids(inputs)
    if not re.fullmatch(r"[0-9a-f-]{36}", tunnel_id):
        raise ValueError("Invalid tunnel ID")
    path = f"accounts/{account}/cfd_tunnel/{tunnel_id}"
    tunnel = cloudflare(path)["result"]
    if tunnel["name"] != TUNNEL_NAME or tunnel.get("deleted_at"):
        raise ValueError("Expected an active K656 public tunnel")
    if inputs["kube_context"] != CONTEXT:
        raise ValueError("Expected the dedicated corvo-qa K656 cluster")
    kube = ["kubectl", "--kubeconfig", inputs["kubeconfig"], "--context", CONTEXT]
    output = subprocess.run(
        [*kube, "get", "namespace", NAMESPACE, "-o", "json"],
        check=True, capture_output=True, timeout=30,
    )
    if json.loads(output.stdout)["metadata"]["labels"].get("sre-bench-card") != "k656":
        raise ValueError("Expected the K656 namespace")
    token = cloudflare(f"{path}/token")["result"]
    if not isinstance(token, str) or not token:
        raise ValueError("No tunnel credential was returned")
    secret = {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": "cloudflared-token", "namespace": NAMESPACE,
                     "labels": {"sre-bench": "true", "sre-bench-card": "k656"}},
        "data": {"token": base64.b64encode(token.encode()).decode()},
    }
    result = subprocess.run(
        [*kube, "apply", "--server-side", "--field-manager=k656-public", "-f", "-"],
        input=json.dumps(secret), text=True, capture_output=True, timeout=30,
    )
    if result.returncode:
        raise ValueError("Kubernetes rejected the tunnel Secret apply")
    print("K656 tunnel Secret installed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["discover", "preflight", "check-dns", "install-token"])
    parser.add_argument("--inputs", type=Path, help="Non-secret public Terraform configuration in JSON")
    parser.add_argument("--tunnel-id")
    parser.add_argument("--owned-apps", type=Path, help="JSON from terraform output -json access_app_ids")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--observability-only", action="store_true", help="Recheck only observability DNS names")
    scope.add_argument("--demo-only", action="store_true", help="Check only the new demo DNS names")
    args = parser.parse_args()
    if (args.observability_only or args.demo_only) and args.operation != "check-dns":
        parser.error("DNS scopes require check-dns")
    if not os.environ.get("CLOUDFLARE_API_TOKEN"):
        parser.exit(1, "Set CLOUDFLARE_API_TOKEN from the private token file\n")
    try:
        if args.operation == "discover":
            discover()
        else:
            if args.inputs is None:
                parser.error("--inputs is required")
            inputs = json.loads(args.inputs.read_text())
            if args.operation == "install-token":
                install_token(inputs, args.tunnel_id or "")
            else:
                owned_apps = json.loads(args.owned_apps.read_text()) if args.owned_apps else {}
                verify(inputs, args.operation, owned_apps, args.observability_only, args.demo_only)
    except HTTPError as error:
        parser.exit(1, f"Cloudflare request failed with HTTP {error.code}\n")
    except (subprocess.SubprocessError, OSError, KeyError, json.JSONDecodeError):
        parser.exit(1, "Cloudflare inputs, permissions, connection or Kubernetes context could not be verified\n")
    except ValueError as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
