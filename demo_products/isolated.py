"""Launch product runtimes without sharing coordinator files or network access."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
import os
from queue import Empty, Full, Queue
import re
from threading import Event, Thread
import time
from uuid import uuid4
import subprocess

from .process import child
from .versions import verify_identity
from .wire import BODY_LIMIT, HEADERS, PATHS, REPLY_LIMIT, Wire, loopback_port, pack, unpack

ENTRY = ["python3", "-I", "/opt/runner/product-worker.py"]
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
PUBLISHED = re.compile(r"[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+@(sha256:[a-f0-9]{64})")
NAMESPACE = "sre-bench-product-runtimes"
PORTS = {"opensre": {"model"}, "nuphos-claude": {"model"}, "signoz-agent": {"trace"}, "holmesgpt": {"model"}}


def remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError("Product runtime expired")
    return value


class ContainerLauncher:
    def __init__(self, manifest, kubeconfig=None, context=None):
        self.images = manifest
        self.kubernetes = bool(kubeconfig and context)
        if self.kubernetes:
            self.cli = ["kubectl", "--kubeconfig", kubeconfig, "--context", context,
                        "--namespace", NAMESPACE]
        else:
            self.cli = ["docker", "--host", "unix:///var/run/docker.sock"]

    def validate(self, product):
        image = self.images[product]
        pattern = PUBLISHED if self.kubernetes else IMAGE_ID
        if not isinstance(image, str) or not pattern.fullmatch(image):
            raise ValueError("Product images must be pinned to a digest")

    def command(self, name, product, image):
        if self.kubernetes:
            return [*self.cli, "exec", "-i", name, "-c", "product", "--", *ENTRY]
        return [*self.cli, "run", "-i", "--rm", "--name", name, "--pull=never",
                "--network", "none", "--read-only", "--user", "65532:65532",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "80", "--memory", "2g",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,mode=1777", image, *ENTRY]

    def call(self, args, *, payload=None, timeout=25, check=True):
        return subprocess.run([*self.cli, *args], input=payload, text=True, capture_output=True,
                              timeout=timeout, check=check).stdout

    @contextmanager
    def launch(self, product, deadline):
        self.validate(product)
        name = "sre-bench-" + uuid4().hex
        image = self.images[product]
        try:
            if self.kubernetes:
                self.call(["create", "-f", "-"], payload=json.dumps(product_pod(name, product, image)),
                          timeout=min(25, remaining(deadline)))
                self.call(["wait", "--for=condition=Ready", "pod/" + name, "--timeout=65s"],
                          timeout=min(70, remaining(deadline)))
                pod = json.loads(self.call(["get", "pod", name, "-o", "json"],
                                           timeout=min(25, remaining(deadline))))
                actual = pod["status"]["containerStatuses"][0]["imageID"].rsplit("@", 1)[-1]
                if actual != image.rsplit("@", 1)[1]:
                    raise ValueError("Running product image does not match the pinned manifest digest")
            with child(self.command(name, product, image), None, os.environ.copy()) as stream:
                yield stream, image
        finally:
            try:
                if self.kubernetes:
                    self.call(["delete", "pod", name, "--ignore-not-found", "--wait=false"], timeout=10, check=False)
                else:
                    self.call(["rm", "-f", name], timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass


def product_pod(name, product, image):
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": name, "namespace": NAMESPACE,
                         "labels": {"sre-bench": "true", "sre-bench-job": "product", "product": product}},
            "spec": {
                "runtimeClassName": "sre-bench-loopback",
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "restartPolicy": "Never",
                "activeDeadlineSeconds": 240,
                "terminationGracePeriodSeconds": 0,
                "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                                    "fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [{
                    "name": "product", "image": image, "command": ["sleep", "240"],
                    "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]}},
                    "resources": {"requests": {"cpu": "150m", "memory": "256Mi"},
                                  "limits": {"cpu": "1", "memory": "2Gi"}},
                    "volumeMounts": [{"name": "scratch", "mountPath": "/tmp"}],
                }],
                "volumes": [{"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": "128Mi"}}],
            }}


class Session:
    """Expose the two product pipes expected by the CLI and RPC adapters."""

    def __init__(self, source, sink, endpoints, deadline):
        self.wire = Wire(source, sink)
        self.endpoints = {name: loopback_port(url) for name, url in endpoints.items()}
        self.deadline = deadline
        read, write = os.pipe()
        self.product_input = os.fdopen(read, "rb")
        self.stdin = os.fdopen(write, "wb", buffering=0)
        read, write = os.pipe()
        self.stdout = os.fdopen(read, "rb", buffering=0)
        self.product_output = os.fdopen(write, "wb", buffering=0)
        self.handshake = Queue(maxsize=1)
        self.done = Event()
        self.result = 1
        self.send = None
        self.receive = Thread(target=self.read_frames, daemon=True)
        self.receive.start()

    def accept_input(self):
        self.send = Thread(target=self.pump_input, daemon=True)
        self.send.start()

    def pump_input(self):
        with self.product_input:
            try:
                while data := self.product_input.read1(8192):
                    self.wire.send(kind="stdin", body=pack(data))
                self.wire.send(kind="stdin", body="")
            except (OSError, ValueError):
                pass

    def read_frames(self):
        with self.product_output:
            try:
                identity = self.wire.read()
                if identity["kind"] != "identity":
                    raise ValueError("Missing product identity")
                self.handshake.put_nowait(identity["value"])
                while True:
                    frame = self.wire.read()
                    match frame["kind"]:
                        case "stdout":
                            self.product_output.write(unpack(frame["body"], 8192))
                        case "http":
                            self.relay(frame)
                        case "exit":
                            self.result = frame["status"]
                            break
                        case _:
                            raise ValueError("Unknown product transport frame")
            except (EOFError, OSError, ValueError, KeyError):
                if self.handshake.empty() and not self.done.is_set():
                    try:
                        self.handshake.put_nowait(None)
                    except Full:
                        pass
            finally:
                self.done.set()

    def relay(self, request):
        status, headers, body = 502, {}, b""
        route, path = request["endpoint"], request["path"]
        if route in self.endpoints and path in PATHS[route]:
            conn = HTTPConnection("127.0.0.1", self.endpoints[route], timeout=min(65, remaining(self.deadline)))
            try:
                headers = {key: value for key, value in request["headers"].items() if key in HEADERS}
                conn.request("POST", path, unpack(request["body"], BODY_LIMIT), headers)
                response = conn.getresponse()
                body = response.read(REPLY_LIMIT + 1)
                if len(body) > REPLY_LIMIT:
                    raise ValueError("Product endpoint response exceeded its limit")
                status = response.status
                headers = {key: value for key, value in response.getheaders()
                           if key.lower() in {"content-type", "request-id"}}
            except (HTTPException, OSError, ValueError):
                status, headers, body = 502, {}, b""
            finally:
                conn.close()
        self.wire.send(kind="http-result", id=request["id"], status=status, headers=headers, body=pack(body))

    def wait(self, timeout):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("product runtime", timeout)
        return self.result

    def close(self):
        self.stdin.close()
        self.stdout.close()
        if self.send is None:
            self.product_input.close()


class ProductRuntime:
    def __init__(self, launcher, product, record):
        self.launcher = launcher
        self.product = product
        self.record = record

    @contextmanager
    def child(self, arguments, env, deadline, endpoints):
        if endpoints.keys() != PORTS[self.product]:
            raise ValueError("Invalid product network scope")
        with self.launcher.launch(self.product, deadline) as (process, image):
            session = Session(process.stdout, process.stdin, endpoints, deadline)
            try:
                try:
                    identity = session.handshake.get(timeout=min(30, remaining(deadline)))
                except Empty as error:
                    raise TimeoutError("Product identity check timed out") from error
                verify_identity(self.product, identity)
                self.record(identity, image)
                session.wire.send(kind="start", arguments=arguments, env=env, ports=session.endpoints,
                                  seconds=max(1, int(remaining(deadline))))
                session.accept_input()
                yield session
            finally:
                session.close()
