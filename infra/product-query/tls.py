"""Issue and renew the reader's server certificates under its private CA."""

import base64
import ipaddress
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
from urllib.request import Request, urlopen

RENEW_BEFORE = 30 * 86400
VERIFY_MINIMUM = 14 * 86400
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def openssl(*args, payload=None, check=True):
    return subprocess.run(["openssl", *args], input=payload, capture_output=True,
                          check=check, timeout=20)


def create_ca():
    with tempfile.TemporaryDirectory(prefix="reader-ca-") as directory:
        cert, key = (Path(directory) / name for name in ("ca.crt", "ca.key"))
        openssl("req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-noenc", "-days", "1095", "-subj", "/CN=K656 Product Telemetry CA",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-out", cert, "-keyout", key)
        return cert.read_bytes(), key.read_bytes()


def issue(ca_cert, ca_key, host, *, days=90):
    if not valid_for(ca_cert, days * 86400):
        raise RuntimeError("Reader CA expires before the requested leaf duration")
    with tempfile.TemporaryDirectory(prefix="reader-leaf-") as directory:
        ca, ca_private, cert, key, csr, extensions = (
            Path(directory) / name for name in ("ca", "ca.key", "leaf", "leaf.key", "csr", "ext")
        )
        ca.write_bytes(ca_cert)
        ca_private.write_bytes(ca_key)
        extensions.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{host},DNS:localhost\n"
        )
        openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-noenc", "-subj", f"/CN={host}", "-out", csr, "-keyout", key)
        openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_private,
                "-days", str(days), "-extfile", extensions, "-out", cert)
        return {"tls.crt": cert.read_bytes(), "tls.key": key.read_bytes()}


def valid_for(cert, seconds):
    return openssl("x509", "-checkend", str(seconds), "-noout", payload=cert, check=False).returncode == 0


def signed_by(cert, ca_cert):
    with tempfile.TemporaryDirectory(prefix="reader-trust-") as directory:
        ca = Path(directory) / "ca.crt"
        ca.write_bytes(ca_cert)
        return openssl("verify", "-CAfile", ca, payload=cert, check=False).returncode == 0


def rotate():
    namespace = SERVICE_ACCOUNT.joinpath("namespace").read_text().strip()
    host = ipaddress.ip_address(os.environ["KUBERNETES_SERVICE_HOST"])
    authority = f"[{host}]" if host.version == 6 else str(host)
    url = (f"https://{authority}:{os.environ['KUBERNETES_SERVICE_PORT_HTTPS']}"
           f"/api/v1/namespaces/{namespace}/secrets/{os.environ['READER_TLS_SECRET']}")
    context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    headers = {"Authorization": "Bearer " + (SERVICE_ACCOUNT / "token").read_text().strip()}
    with urlopen(Request(url, headers=headers), timeout=8, context=context) as response:
        current = json.load(response)
    crt = base64.b64decode(current["data"]["tls.crt"], validate=True)
    ca = Path("/run/issuer/ca.crt").read_bytes()
    if signed_by(crt, ca) and valid_for(crt, RENEW_BEFORE):
        print("Reader TLS certificate has at least 30 days remaining")
        return
    leaf = issue(ca, Path("/run/issuer/ca.key").read_bytes(), os.environ["READER_HOST"])
    patch = {
        "metadata": {"resourceVersion": current["metadata"]["resourceVersion"]},
        "data": {name: base64.b64encode(value).decode() for name, value in leaf.items()},
    }
    headers["Content-Type"] = "application/merge-patch+json"
    request = Request(url, data=json.dumps(patch).encode(), method="PATCH", headers=headers)
    with urlopen(request, timeout=8, context=context):
        print("Reader TLS certificate renewed")


if __name__ == "__main__":
    try:
        rotate()
    except Exception as exc:
        raise SystemExit(f"Reader TLS renewal failed ({type(exc).__name__})") from None
