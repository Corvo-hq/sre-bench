#!/usr/bin/env python3
"""Initialize or verify the private K656 SigNoz administrator without printing credentials."""
import argparse
import base64
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
import re
import secrets
import select
import subprocess
from urllib.parse import urlencode
from uuid import UUID

CONTEXT = "gke_corvo-qa_asia-east1-b_sre-bench-k656"
NAMESPACE = "sre-bench-observability"
SECRET = "sre-bench-signoz-admin"
LABELS = {"sre-bench": "true", "sre-bench-card": "k656"}
EMAIL = re.compile(r"[a-z0-9][a-z0-9._+\-]*@corvoai\.io")


class CheckError(Exception):
    pass


def kubectl(kube, *args, payload=None):
    result = subprocess.run(
        [*kube, *args], input=payload, capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise CheckError("Kubernetes rejected access to the K656 SigNoz resource")
    return result.stdout


@contextmanager
def local_signoz(kube):
    with subprocess.Popen(
        [*kube, "port-forward", "service/signoz", ":8080", "--address=127.0.0.1",
         "--pod-running-timeout=15s"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    ) as process:
        try:
            if not select.select([process.stdout], [], [], 25)[0]:
                raise CheckError("Timed out opening the private SigNoz port forward")
            match = re.fullmatch(r"Forwarding from 127\.0\.0\.1:([0-9]+) -> [0-9]+\n", process.stdout.readline())
            if not match:
                raise CheckError("Could not open the private SigNoz port forward")
            yield int(match[1])
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def api(port, method, path, payload=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    connection = HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
        response = connection.getresponse()
        if response.status == 204:
            return None
        if response.status != 200:
            raise CheckError(f"SigNoz {method} {path.split('?', 1)[0]} returned HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def admin_credentials(kube, email, setup_complete):
    output = kubectl(kube, "get", "secret", SECRET, "--ignore-not-found", "-o", "json")
    if output:
        secret = json.loads(output)
        if not all(secret["metadata"]["labels"].get(k) == v for k, v in LABELS.items()):
            raise CheckError("SigNoz administrator Secret is not owned by K656")
        user = base64.b64decode(secret["data"]["email"], validate=True).decode()
        password = base64.b64decode(secret["data"]["password"], validate=True).decode()
        if not EMAIL.fullmatch(user) or not password or (email and email != user):
            raise CheckError("The expected administrator does not match the managed Secret")
        return user, password
    if setup_complete or not email:
        raise CheckError("Missing the managed administrator Secret. Ask the SigNoz owner to reconcile access privately.")
    password = secrets.token_urlsafe(36)
    secret = {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": SECRET, "namespace": NAMESPACE, "labels": LABELS},
        "data": {"email": base64.b64encode(email.encode()).decode(),
                 "password": base64.b64encode(password.encode()).decode()},
    }
    # Preserve the bootstrap credential on later retries, including after a
    # registration timeout. Use create to avoid overwriting a concurrent setup.
    kubectl(kube, "create", "-f", "-", payload=json.dumps(secret))
    return email, password


def verify_admin(port, email, password, expected_org):
    query = urlencode({"email": email, "ref": f"http://127.0.0.1:{port}/login"})
    context = api(port, "GET", "/api/v2/sessions/context?" + query)["data"]
    orgs = context["orgs"]
    if not context["exists"] or len(orgs) != 1:
        raise CheckError("Expected exactly one SigNoz organization for the managed administrator")
    org_id = str(UUID(orgs[0]["id"]))
    if expected_org and org_id != expected_org:
        raise CheckError("The live SigNoz organization differs from the planned organization")
    session = api(port, "POST", "/api/v2/sessions/email_password",
                  {"email": email, "password": password, "orgId": org_id})["data"]["accessToken"]
    try:
        admin = api(port, "GET", "/api/v2/users/me", token=session)["data"]
        if admin.get("isRoot") is not True or admin.get("email") != email:
            raise CheckError("The managed account is not the private SigNoz root administrator")
    finally:
        api(port, "DELETE", "/api/v2/sessions", token=session)
    return org_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["bootstrap", "check"])
    parser.add_argument("--email", help="Owner-approved @corvoai.io administrator for bootstrap")
    parser.add_argument("--context", required=True)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--org-id", help="Expected non-secret SigNoz organization UUID")
    args = parser.parse_args()
    if args.context != CONTEXT:
        parser.error("Expected the dedicated K656 GKE context")
    if args.operation == "bootstrap" and (not args.email or not EMAIL.fullmatch(args.email)):
        parser.error("Bootstrap requires the owner-approved @corvoai.io administrator address")

    kube = ["kubectl", "--kubeconfig", args.kubeconfig, "--context", args.context, "-n", NAMESPACE]
    try:
        with local_signoz(kube) as port:
            setup_complete = api(port, "GET", "/api/v1/version").get("setupCompleted")
            if not isinstance(setup_complete, bool):
                raise CheckError("SigNoz did not report its bootstrap status")
            if not setup_complete and args.operation != "bootstrap":
                raise CheckError("Initialize the private SigNoz administrator before enabling observability")
            email, password = admin_credentials(kube, args.email, setup_complete)
            if not setup_complete:
                api(port, "POST", "/api/v1/register", {
                    "name": "SRE Bench administrator", "email": email, "password": password,
                    "orgName": "sre-bench", "orgDisplayName": "SRE Bench",
                })
            if api(port, "GET", "/api/v1/version").get("setupCompleted") is not True:
                raise CheckError("SigNoz has not completed private administrator setup")
            org_id = verify_admin(port, email, password, args.org_id)
    except CheckError as error:
        parser.exit(1, str(error) + "\n")
    except (ValueError, OSError, HTTPException, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "Could not verify the private SigNoz administrator. No credential was displayed.\n")
    print(org_id)


if __name__ == "__main__":
    main()
