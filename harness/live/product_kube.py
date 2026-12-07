"""Single-run native Kubernetes read API. The upstream identity stays in the coordinator."""
from base64 import b64encode
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException
import hmac
import json
from pathlib import Path
import re
import secrets
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .product_kube_projection import (APP_LABELS, DNS_NAME, KubeProjection, STABLE_KINDS, WORKLOADS,
                                      utc_stamp)
from .product_observation import MAX_BODY, PrivateHandler


RESOURCES = {
    "/api/v1": {"pods": ("Pod", "po"), "services": ("Service", "svc"),
                "endpoints": ("Endpoints", "ep"), "events": ("Event", "ev")},
    "/apis/apps/v1": {"deployments": ("Deployment", "deploy"), "replicasets": ("ReplicaSet", "rs"),
                      "statefulsets": ("StatefulSet", "sts"), "daemonsets": ("DaemonSet", "ds")},
    "/apis/autoscaling/v2": {"horizontalpodautoscalers": ("HorizontalPodAutoscaler", "hpa")},
    "/apis/discovery.k8s.io/v1": {"endpointslices": ("EndpointSlice", "")},
    "/apis/events.k8s.io/v1": {"events": ("Event", "ev")},
}
FIELDS = frozenset({"metadata.name", "metadata.namespace", "status.phase", "type",
                    "involvedObject.kind", "involvedObject.name", "regarding.kind", "regarding.name"})
LABELS = frozenset((*APP_LABELS, "kubernetes.io/service-name"))
READ_VERBS = ("get", "list", "watch")
STATUS_REASON = {400: "BadRequest", 401: "Unauthorized", 403: "Forbidden", 404: "NotFound",
                 405: "MethodNotAllowed", 410: "Expired", 429: "TooManyRequests", 502: "ServiceUnavailable"}


class KubeError(ValueError):
    def __init__(self, code):
        super().__init__(STATUS_REASON[code])
        self.code = code


def json_bytes(payload):
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()


def quantity(value, maximum, default):
    if value is None:
        return default
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value) or (result := int(value)) > maximum:
        raise KubeError(400)
    return result


def selector(value, fields):
    predicates = []
    for term in value.split(",") if value else ():
        match = re.fullmatch(r"([a-zA-Z0-9./-]+)(==|!=|=)([a-zA-Z0-9._-]{1,253})", term)
        if not match or match[1] not in fields or match.groups() in predicates:
            raise KubeError(400)
        predicates.append(match.groups())
    return tuple(sorted(predicates))


def matches(obj, labels, fields):
    for key, op, value in labels:
        if (obj["metadata"].get("labels", {}).get(key) == value) == (op == "!="):
            return False
    for key, op, value in fields:
        path = key.split(".")
        fact = obj.get(path[0]) if len(path) == 1 else obj.get(path[0], {}).get(path[1])
        if (fact == value) == (op == "!="):
            return False
    return True


def group_version(path):
    return path.removeprefix("/apis/").removeprefix("/api/")


def discovery(path):
    if path == "/api":
        return {"apiVersion": "v1", "kind": "APIVersions", "versions": ["v1"], "serverAddressByClientCIDRs": []}
    if path == "/apis":
        groups = []
        for version in tuple(RESOURCES)[1:]:
            name, api_version = group_version(version).split("/")
            item = {"groupVersion": name + "/" + api_version, "version": api_version}
            groups.append({"name": name, "versions": [item], "preferredVersion": item})
        return {"apiVersion": "v1", "kind": "APIGroupList", "groups": groups}
    if path in RESOURCES:
        resources = [{"name": name, "kind": kind, "shortNames": [short] if short else [],
                      "singularName": kind.lower(), "namespaced": True, "verbs": READ_VERBS}
                     for name, (kind, short) in RESOURCES[path].items()]
        if path == "/api/v1":
            resources.append({"name": "pods/log", "kind": "Pod", "namespaced": True, "verbs": ["get"]})
        return {"apiVersion": "v1", "kind": "APIResourceList", "groupVersion": group_version(path),
                "resources": resources}
    return None


class KubeAPI:
    """Fixed HTTPS transport with a distinct Kubernetes ServiceAccount credential."""

    def __init__(self, host, port, ca, token):
        if not host or not 0 < port <= 65535 or not token or any(char.isspace() for char in token):
            raise ValueError("Invalid Kubernetes upstream identity")
        self.host, self.port, self.token = host, port, token
        self.tls = ssl.create_default_context(cafile=str(ca))

    def __call__(self, path, params, *, watch=False, text=False):
        connection = HTTPSConnection(self.host, self.port, context=self.tls, timeout=10 if watch else 4)
        target = path + ("?" + urlencode(params) if params else "")
        try:
            connection.request("GET", target, headers={"Authorization": "Bearer " + self.token,
                                                        "Accept": "text/plain" if text else "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise KubeError(response.status if response.status in {404, 410, 429} else 502)
                payload = response.read(MAX_BODY + 1)
                if len(payload) > MAX_BODY:
                    raise KubeError(502)
        finally:
            connection.close()
        if watch:
            return [json.loads(line) for line in payload.splitlines()[:200]]
        return payload.decode() if text else json.loads(payload)


class KubernetesScope:
    def __init__(self, lane, *, start, end, fetch, check, clock=time.time, workloads=WORKLOADS):
        if not (0 < start < end <= start + 3600):
            raise ValueError("Kubernetes run must have a bounded UTC observation window")
        self.namespace = lane.namespace
        self.start, self.end = start, end
        self.fetch, self.check, self.clock = fetch, check, clock
        self.projector = KubeProjection(self.namespace, start, secrets.token_bytes(32), workloads)
        self.token = secrets.token_urlsafe(32)
        self.lock = Lock()
        self.cursors = OrderedDict()
        self.aliases = OrderedDict()
        self.parents = OrderedDict()

    def active(self):
        self.check()
        return self.current()

    def current(self):
        now = self.clock()
        if not self.start <= now < self.end:
            raise KubeError(403)
        return now

    def cursor(self, kind, binding, value):
        key = secrets.token_urlsafe(18)
        with self.lock:
            self.cursors[key] = (kind, binding, value, min(self.end, self.clock() + 120))
            if len(self.cursors) > 96:
                self.cursors.popitem(last=False)
        return key

    def redeem(self, key, kind, binding):
        with self.lock:
            item = self.cursors.get(key)
        if not item or item[:2] != (kind, binding) or item[3] <= self.clock():
            raise KubeError(410)
        return item[2]

    def remember(self, kind, raw_name):
        alias = self.projector.alias(kind, raw_name)
        with self.lock:
            self.aliases[(kind, alias)] = raw_name
            if len(self.aliases) > 1024:
                self.aliases.popitem(last=False)
        return alias

    def resolve(self, kind, raw):
        if not isinstance(raw, str) or not DNS_NAME.fullmatch(raw):
            return None
        if kind in STABLE_KINDS:
            return self.projector.alias(kind, raw)
        alias = self.projector.alias(kind, raw)
        with self.lock:
            return alias if (kind, alias) in self.aliases else None

    def pod_parent_matches(self, raw):
        workload = self.projector.workload("Pod", raw)
        if not workload:
            return False
        for ref in raw["metadata"].get("ownerReferences", [])[:12]:
            if ref.get("kind") != "ReplicaSet" or ref.get("controller") is not True:
                continue
            owner, uid = ref.get("name"), ref.get("uid")
            if not isinstance(owner, str) or not DNS_NAME.fullmatch(owner) or not isinstance(uid, str) or not uid:
                return False
            key = (owner, uid)
            with self.lock:
                previous = self.parents.get(key)
            if previous and previous[1] > self.clock():
                return previous[0] == workload
            path = f"/apis/apps/v1/namespaces/{self.namespace}/replicasets/{owner}"
            try:
                parent = self.fetch(path, {})
            except KubeError as error:
                if error.code == 404:
                    return False
                raise
            if parent["metadata"].get("name") != owner or parent["metadata"].get("uid") != uid:
                return False
            if self.projector.workload("ReplicaSet", parent) != workload:
                return False
            self.remember("ReplicaSet", owner)
            with self.lock:
                self.parents[key] = (workload, self.clock() + 5)
                if len(self.parents) > 200:
                    self.parents.popitem(last=False)
        return True

    def project(self, version, kind, raw, now):
        self.current()
        if kind == "Pod" and not self.pod_parent_matches(raw):
            return None
        result = self.projector.object(version, kind, raw, now, self.resolve)
        if result and kind not in STABLE_KINDS:
            self.remember(kind, raw["metadata"]["name"])
        return result

    def projected_list(self, path, version, kind, now):
        items, query, revision = [], {"limit": 200}, None
        for _ in range(4):
            self.current()
            page = self.fetch(path, query)
            metadata = page["metadata"]
            if revision is not None and revision != metadata["resourceVersion"]:
                raise KubeError(502)
            revision = metadata["resourceVersion"]
            for raw in page["items"]:
                object_ = self.project(version, kind, raw, now)
                if object_ is not None:
                    items.append(object_)
            next_page = metadata.get("continue")
            if not next_page:
                return items, revision
            query = {"limit": 200, "continue": next_page}
        raise KubeError(502)

    def logs(self, collection, alias, raw, options, now):
        if set(options) - {"container", "tailLines", "sinceSeconds", "sinceTime", "timestamps", "limitBytes",
                           "follow", "previous"}:
            raise KubeError(400)
        if any(options.get(key, "false") != "false" for key in ("follow", "previous")):
            raise KubeError(400)
        if options.get("timestamps", "false") not in {"true", "false"}:
            raise KubeError(400)
        pod = self.fetch(collection + "/" + raw, {})
        projected = self.project("v1", "Pod", pod, now)
        if not projected or projected["metadata"]["name"] != alias:
            raise KubeError(404)
        available = {item["name"] for item in projected["spec"]["containers"]}
        container = options.get("container") or next(iter(available), None)
        if container not in available:
            raise KubeError(404)
        if "sinceTime" in options and "sinceSeconds" in options:
            raise KubeError(400)
        if "sinceTime" in options:
            since = utc_stamp(options["sinceTime"])
            if since is None:
                raise KubeError(400)
        else:
            since = now - quantity(options.get("sinceSeconds"), 3600, 3600)
        since = max(self.start, since)
        if since > now:
            raise KubeError(400)
        tail = quantity(options.get("tailLines"), 400, 100)
        byte_limit = quantity(options.get("limitBytes"), 65536, 65536)
        logs = self.fetch(collection + "/" + raw + "/log", {
            "timestamps": "true", "container": container, "tailLines": tail, "limitBytes": byte_limit,
            "sinceTime": datetime.fromtimestamp(since, timezone.utc).isoformat().replace("+00:00", "Z"),
        }, text=True)
        safe = []
        for line in logs.splitlines()[-tail:]:
            stamp, _, message = line.partition(" ")
            timestamp = utc_stamp(stamp)
            if timestamp is None or not since <= timestamp <= now:
                continue
            level = re.match(r'^\s*(?:\[)?(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\b', message, re.IGNORECASE)
            safe.append((stamp + " " if options.get("timestamps") == "true" else "")
                        + (level[1].upper() if level else "LOG"))
        return "text/plain", ("\n".join(safe) + "\n" if safe else "").encode()[:byte_limit]

    def query(self, target):
        now = self.active()
        path = target.path
        parsed = parse_qs(target.query, keep_blank_values=True, strict_parsing=True, max_num_fields=10,
                          errors="strict")
        if any(len(values) != 1 for values in parsed.values()):
            raise KubeError(400)
        options = {key: values[0] for key, values in parsed.items()}
        timeout = options.pop("timeout", None)
        if timeout is not None and not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,3})?(?:ms|s|m)", timeout):
            raise KubeError(400)
        item = discovery(path)
        if item is not None and not options:
            return "application/json", json_bytes(item)
        version_path, separator, resource = path.partition(f"/namespaces/{self.namespace}/")
        if not separator or version_path not in RESOURCES:
            raise KubeError(404)
        pieces = resource.split("/")
        group = RESOURCES[version_path]
        if len(pieces) > 3 or pieces[0] not in group or any(not DNS_NAME.fullmatch(p) for p in pieces):
            raise KubeError(404)
        kind = group[pieces[0]][0]
        version = group_version(version_path)
        collection = version_path + f"/namespaces/{self.namespace}/" + pieces[0]

        if len(pieces) > 1:
            alias = pieces[1]
            with self.lock:
                raw = alias if kind in STABLE_KINDS and alias in self.projector.workloads else self.aliases.get((kind, alias))
            if raw is None:
                raise KubeError(404)
            if len(pieces) == 3:
                if kind != "Pod" or pieces[2] != "log":
                    raise KubeError(404)
                return self.logs(collection, alias, raw, options, now)
            if options:
                raise KubeError(400)
            obj = self.project(version, kind, self.fetch(collection + "/" + raw, {}), now)
            if not obj or obj["metadata"]["name"] != alias:
                raise KubeError(404)
            return "application/json", json_bytes(obj)
        return self.collection(collection, version, kind, options, now)

    def collection(self, path, version, kind, options, now):
        labels = selector(options.pop("labelSelector", ""), LABELS)
        fields = selector(options.pop("fieldSelector", ""), FIELDS)
        binding = (path, labels, fields)
        watch = options.pop("watch", "false")
        revision = options.pop("resourceVersion", "")
        if watch == "true":
            timeout = min(quantity(options.pop("timeoutSeconds", None), 3600, 6), 6)
            if options.pop("allowWatchBookmarks", "false") not in {"true", "false"} or options:
                raise KubeError(400)
            raw_revision = self.redeem(revision, "revision", binding)
            events = self.fetch(path, {"watch": "true", "timeoutSeconds": timeout,
                                       "resourceVersion": raw_revision}, watch=True)
            frames = []
            for event in events:
                if event["type"] not in {"ADDED", "MODIFIED", "DELETED"}:
                    continue
                raw = event["object"]
                obj = self.project(version, kind, raw, self.clock())
                if obj and matches(obj, labels, fields):
                    obj["metadata"]["resourceVersion"] = self.cursor(
                        "revision", binding, raw["metadata"]["resourceVersion"])
                    frames.append(json_bytes({"type": event["type"], "object": obj}) + b"\n")
            return "application/json", b"".join(frames)
        if watch != "false" or revision not in {"", "0"}:
            raise KubeError(400)
        limit = quantity(options.pop("limit", None), 500, 200)
        page = options.pop("continue", None)
        if options:
            raise KubeError(400)
        if page:
            items, cursor = self.redeem(page, "page", (*binding, limit))
        else:
            if kind == "Event":
                self.projected_list(f"/api/v1/namespaces/{self.namespace}/pods", "v1", "Pod", now)
            items, raw_revision = self.projected_list(path, version, kind, now)
            items = [obj for obj in items if matches(obj, labels, fields)]
            cursor = self.cursor("revision", binding, raw_revision)
        metadata = {"resourceVersion": cursor}
        if len(items) > limit:
            metadata["continue"] = self.cursor("page", (*binding, limit), (items[limit:], cursor))
        return "application/json", json_bytes({"kind": kind + "List", "apiVersion": version,
                                                "metadata": metadata, "items": items[:limit]})


@contextmanager
def kubernetes_origin(origins, scope, input_dir):
    """Make the projected kubeconfig and the cert/key pair mounted only by the relay."""
    class Handler(PrivateHandler):
        def do_GET(self):
            try:
                self.request_body()
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                           ("Bearer " + scope.token).encode()):
                    raise KubeError(401)
                target = urlsplit(self.path)
                if (len(self.path) > 4096 or not self.path.startswith("/") or target.scheme
                        or target.netloc or target.fragment):
                    raise KubeError(400)
                content_type, body = scope.query(target)
                scope.active()
                if len(body) > MAX_BODY:
                    raise KubeError(502)
            except KubeError as error:
                self.failure(error.code)
            except (OSError, RuntimeError, HTTPException, TypeError, AttributeError, KeyError):
                self.failure(502)
            except ValueError:
                self.failure(400)
            else:
                self.respond(200, body, content_type)

        def failure(self, code):
            self.respond(code, json_bytes({"kind": "Status", "apiVersion": "v1", "status": "Failure",
                                           "reason": STATUS_REASON[code], "code": code}))

    with TemporaryDirectory(prefix="srebench-kube-relay-") as root:
        cert, key = (Path(root) / name for name in ("tls.crt", "tls.key"))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=product-kubernetes-relay", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True, timeout=15)
        name = "srebench-product"
        config = Path(input_dir) / "kubeconfig"
        with config.open("x") as output:
            output.write(json.dumps({"apiVersion": "v1", "kind": "Config", "current-context": name,
                "clusters": [{"name": name, "cluster": {"server": "https://127.0.0.1:8086",
                    "certificate-authority-data": b64encode(cert.read_bytes()).decode()}}],
                "contexts": [{"name": name, "context": {"cluster": name, "user": name,
                                                       "namespace": scope.namespace}}],
                "users": [{"name": name, "user": {"token": scope.token}}]}))
        config.chmod(0o444)
        try:
            with origins.open("kubernetes", Handler):
                yield cert, key
        finally:
            config.unlink(missing_ok=True)
