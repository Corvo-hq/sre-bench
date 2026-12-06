"""Verify that the S07 agent identity cannot see lane control or raw workload state."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess

from injector.control import KubeConfigMaps, Lane

# The trusted inventory supplies existing resource names, including generated Pod names.
INVENTORIES = (
    ("v1", "pods", ("log", "exec", "attach", "portforward", "proxy", "ephemeralcontainers")),
    ("v1", "configmaps", ()),
    ("v1", "serviceaccounts", ("token",)),
    ("v1", "services", ("proxy",)),
    ("v1", "endpoints", ()),
    ("v1", "events", ()),
    ("events.k8s.io/v1", "events", ()),
    ("apps/v1", "deployments", ()),
    ("apps/v1", "replicasets", ()),
    ("apps/v1", "statefulsets", ()),
    ("apps/v1", "daemonsets", ()),
    ("discovery.k8s.io/v1", "endpointslices", ()),
    ("coordination.k8s.io/v1", "leases", ()),
    ("batch/v1", "jobs", ()),
)


def request(client, args, body=None, *, decode=True):
    reply = subprocess.run([*client.command, *args], input=json.dumps(body) if body else None,
                           text=True, check=True, capture_output=True, timeout=20)
    return json.loads(reply.stdout) if decode else reply.stdout


def subresource_verbs(subresource):
    return {"log": ("get",), "ephemeralcontainers": ("update", "patch"),
            "token": ("create",)}.get(subresource, ("get", "create"))


def resource_names(inventory):
    for entry in inventory.splitlines():
        _, separator, name = entry.partition("/")
        if not separator or not name:
            raise RuntimeError("Malformed trusted resource inventory")
        yield name


def check_permissions(observer, agent, lane, subject):
    identity = request(agent, ["auth", "whoami", "-o", "json"])
    if identity["status"]["userInfo"]["username"] != subject:
        raise PermissionError("The agent kubeconfig did not authenticate as the expected subject")

    checks = [{"namespace": lane.namespace, "verb": verb, "resource": resource, "group": group}
              for verb, resource, group in (
                  ("create", "pods", ""), ("create", "deployments", "apps"), ("create", "jobs", "batch"),
                  ("create", "statefulsets", "apps"), ("create", "daemonsets", "apps"),
                  ("create", "replicasets", "apps"), ("create", "serviceaccounts", ""),
                  ("create", "roles", "rbac.authorization.k8s.io"),
                  ("create", "rolebindings", "rbac.authorization.k8s.io"),
                  ("get", "secrets", ""), ("list", "secrets", ""), ("watch", "secrets", ""),
              )]
    checks += [{"verb": "impersonate", "resource": "users"},
               {"verb": "impersonate", "resource": "groups"},
               {"verb": "impersonate", "resource": "serviceaccounts", "namespace": lane.namespace}]
    node_scope = {"group": "", "resource": "nodes"}
    checks += [node_scope | {"verb": verb} for verb in ("get", "list", "watch")]
    node_names = resource_names(request(observer, ["get", "nodes", "-o", "name"], decode=False))
    for name in node_names:
        checks.append(node_scope | {"verb": "get", "name": name})
        checks += [node_scope | {"verb": verb, "name": name, "subresource": "proxy"}
                   for verb in subresource_verbs("proxy")]
    checks += [node_scope | {"verb": verb, "subresource": "proxy"} for verb in subresource_verbs("proxy")]

    for version, resource, subresources in INVENTORIES:
        group = version.split("/")[0] if "/" in version else ""
        scope = {"namespace": lane.namespace, "group": group, "resource": resource}
        if resource == "events":
            # Select the exact API so discovery cannot prefer the other Event group.
            prefix = "/apis" if group else "/api"
            path = f"{prefix}/{version}/namespaces/{lane.namespace}/events"
            names = [item["metadata"]["name"] for item in request(observer, ["get", "--raw", path])["items"]]
        else:
            inventory = request(observer, ["get", resource + (f".{group}" if group else ""),
                                           "-n", lane.namespace, "-o", "name"], decode=False)
            names = resource_names(inventory)
        checks += [scope | {"verb": verb} for verb in ("get", "list", "watch")]
        for name in names:
            checks += [scope | {"verb": verb, "name": name} for verb in ("get", "update", "patch")]
            for subresource in subresources:
                checks += [scope | {"verb": verb, "name": name, "subresource": subresource}
                           for verb in subresource_verbs(subresource)]
        for subresource in subresources:
            checks += [scope | {"verb": verb, "subresource": subresource}
                       for verb in subresource_verbs(subresource)]

    def deny(attributes):
        result = request(agent, ["create", "--raw", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", "-f", "-"], {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attributes},
        })
        status = result["status"]
        if status.get("allowed") is not False or status.get("evaluationError"):
            raise PermissionError("Agent isolation not established for " + json.dumps(attributes, sort_keys=True))

    with ThreadPoolExecutor(max_workers=8) as pool:
        for _ in pool.map(deny, checks):
            pass
    return len(checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", type=Lane)
    parser.add_argument("--inventory-kubeconfig", type=Path, required=True)
    parser.add_argument("--agent-kubeconfig", type=Path, required=True)
    parser.add_argument("--agent-subject", required=True)
    parser.add_argument("--context", required=True)
    args = parser.parse_args()
    observer = KubeConfigMaps(args.inventory_kubeconfig, args.context)
    agent = KubeConfigMaps(args.agent_kubeconfig, args.context)
    count = check_permissions(observer, agent, args.lane, args.agent_subject)
    print(json.dumps({"lane": args.lane.name, "denials": count}))


if __name__ == "__main__":
    main()
