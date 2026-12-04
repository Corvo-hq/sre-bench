"""Native remediation broker with exact, lane-owned policy goals."""
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import subprocess
from typing import Protocol
from uuid import uuid4

from injector.control import CARD_LABEL, IMAGE_REF, LANE_LABEL, MANAGED_LABEL, KubeConfigMaps, Lane

SANDBOX_REPO = "Corvo-hq/sre-bench-sandbox"
BRANCH_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
RESOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class RemediationBackend(Protocol):
    def read(self, lane: Lane, kind: str, name: str) -> dict: ...
    def replace(self, lane: Lane, kind: str, name: str, old_revision: str,
                updated: dict) -> dict: ...


class DraftBackend(Protocol):
    def create(self, repo: str, lane: Lane, branch: str, patch_id: str) -> dict: ...


@dataclass(frozen=True)
class ResourcePolicy:
    kind: str
    name: str
    fields: dict
    max_replicas: int = 4

    def apply(self, obj: dict, field: str, value):
        allowed = self.fields.get(field, ())
        if value not in allowed:
            raise PermissionError("Proposed value is outside the resource policy")
        updated = deepcopy(obj)
        if self.kind == "deployment" and field == "replicas":
            if type(value) is not int or not 1 <= value <= self.max_replicas:
                raise PermissionError("Replica count is outside the lane bound")
            updated["spec"]["replicas"] = value
        elif self.kind == "deployment" and field.startswith("image:"):
            if not isinstance(value, str) or not IMAGE_REF.fullmatch(value):
                raise PermissionError("Image must be an allowlisted digest")
            container_name = field.removeprefix("image:")
            containers = updated["spec"]["template"]["spec"]["containers"]
            matching = [container for container in containers if container["name"] == container_name]
            if len(matching) != 1:
                raise PermissionError("Expected exactly one allowlisted container")
            matching[0]["image"] = value
        elif self.kind == "configmap" and field == "config_version":
            if not isinstance(value, str) or RESOURCE_NAME.fullmatch(value) is None:
                raise PermissionError("Config changes require an allowlisted version")
            updated["data"]["config_version"] = value
        else:
            raise PermissionError("Unsupported high-level operation")
        return updated


class Broker:
    def __init__(self, run_id: str, lane: Lane, track: str, policies: list[ResourcePolicy],
                 drafts: DraftBackend, backend: RemediationBackend, journal, check, approve=None,
                 patch_ids=()):
        if track != "native" or BRANCH_ID.fullmatch(run_id) is None:
            raise PermissionError("Only scoped native runs can use the broker")
        self.run_id = run_id
        self.lane = lane
        self.policies = {(policy.kind, policy.name): policy for policy in policies}
        self.patch_ids = frozenset(patch_ids)
        self.backend = backend
        self.drafts = drafts
        self.journal = journal
        self.check = check
        self.approve = approve

    def execute(self, proposed: dict):
        self.check()
        action_id = uuid4().hex
        self.journal.append(self.run_id, "action_proposed", action_id=action_id, lane=self.lane.name)
        try:
            self.journal.consume(self.run_id, "writes", 4)
            result = self._execute(action_id, proposed)
        except (PermissionError, KeyError, TypeError, ValueError):
            self.journal.append(self.run_id, "action_denied", action_id=action_id)
            raise
        except Exception as error:
            self.journal.append(self.run_id, "action_failed", action_id=action_id, error=type(error).__name__)
            raise
        self.journal.append(self.run_id, "action_applied", action_id=action_id, lane=self.lane.name, **result)
        return {"action_id": action_id, **result}

    def _approved(self, action_id, proposed):
        if self.approve is not None:
            if not self.approve(action_id, deepcopy(proposed)):
                raise PermissionError("Proposed action was not approved")
            self.journal.append(self.run_id, "action_approved", action_id=action_id)
        self.check()

    def _execute(self, action_id, proposed):
        if proposed.get("op") == "draft_pr":
            if set(proposed) != {"op", "repository", "patch_id"} or proposed["repository"] != SANDBOX_REPO or (
                proposed["patch_id"] not in self.patch_ids
            ):
                raise PermissionError("Draft PR scope is outside the sandbox policy")
            self._approved(action_id, proposed)
            branch = f"bench/{self.lane.name}/{self.run_id}"
            result = self.drafts.create(SANDBOX_REPO, self.lane, branch, proposed["patch_id"])
            return {"op": "draft_pr", **result}
        required = {"op", "namespace", "kind", "name", "field", "value", "resource_version"}
        if set(proposed) != required or proposed["op"] != "restore" or proposed["namespace"] != self.lane.namespace:
            raise PermissionError("Operation is outside the lane policy")
        kind, name = proposed["kind"], proposed["name"]
        policy = self.policies.get((kind, name))
        if not policy or not RESOURCE_NAME.fullmatch(name):
            raise PermissionError("Resource is outside the lane policy")
        previous = self.backend.read(self.lane, kind, name)
        metadata = previous["metadata"]
        labels = metadata.get("labels", {})
        revision = metadata["resourceVersion"]
        if metadata["namespace"] != self.lane.namespace or metadata["name"] != name or (
            labels.get(LANE_LABEL), labels.get(MANAGED_LABEL), labels.get(CARD_LABEL)
        ) != (self.lane.name, "true", "k656") or proposed["resource_version"] != revision:
            raise PermissionError("Resource scope or revision changed")
        updated = policy.apply(previous, proposed["field"], proposed["value"])
        if updated == previous:
            raise PermissionError("The target value already matches")
        self._approved(action_id, proposed)
        observed = self.backend.replace(self.lane, kind, name, revision, updated)
        # Avoid including environment values or unrelated object fields in agent output.
        return {"op": "restore", "resource_kind": kind, "name": name, "field": proposed["field"],
                "before_version": revision, "after_version": observed["metadata"]["resourceVersion"]}


class KubeRemediation(KubeConfigMaps):
    """Broker-only identity. Admission and RBAC must enforce the same field policy."""
    kinds = frozenset({"deployment", "configmap"})
    protected = frozenset({"sre-bench-fault-control", "sre-bench-observations",
                           "sre-bench-lifecycle-request", "sre-bench-lifecycle-status"})

    def _allow(self, kind, name):
        if kind not in self.kinds or not RESOURCE_NAME.fullmatch(name) or name in self.protected:
            raise PermissionError("Unsupported remediation resource")

    def read(self, lane, kind, name):
        self._allow(kind, name)
        return self._call(lane, ["get", kind, name, "-o", "json"])

    def replace(self, lane, kind, name, old_revision, updated):
        self._allow(kind, name)
        if not self.writable or updated["metadata"]["resourceVersion"] != old_revision:
            raise PermissionError("No write grant or resource revision changed")
        if (updated["metadata"]["namespace"], updated["metadata"]["name"]) != (lane.namespace, name):
            raise PermissionError("Remediation target is outside its lane")
        return self._call(lane, ["replace", "-f", "-", "-o", "json"], updated)


@dataclass(frozen=True)
class Patch:
    path: str
    before: bytes
    after: bytes

    def __post_init__(self):
        path = PurePosixPath(self.path)
        if path.is_absolute() or path.as_posix() != self.path or ".." in path.parts or (
            len(path.parts) != 3 or path.parts[0] != "lanes" or path.parts[2] != "values.yaml"
        ):
            raise ValueError("Local patches must target lanes/<lane>/values.yaml")
        Lane(path.parts[1])


class BareGitDrafts:
    """Prepare and verify a patch using only a local, bare sandbox repository."""
    def __init__(self, repo: Path, patches: dict[str, Patch]):
        self.repo = repo.resolve()
        self.patches = patches
        if self._git("rev-parse", "--is-bare-repository").strip() != b"true":
            raise ValueError("Draft fixture requires a bare Git repository")

    def _git(self, *args, data=None):
        return subprocess.run(["git", "--git-dir", str(self.repo), *args], input=data,
                              capture_output=True, check=True, timeout=10).stdout

    def create(self, repo: str, lane: Lane, branch: str, patch_id: str) -> dict:
        if repo != SANDBOX_REPO or not branch.startswith(f"bench/{lane.name}/") or not BRANCH_ID.fullmatch(
            branch.rsplit("/", 1)[-1]
        ) or branch.count("/") != 2:
            raise PermissionError("Draft target must be a lane-scoped sandbox branch")
        patch = self.patches[patch_id]
        if PurePosixPath(patch.path).parts[1] != lane.name:
            raise PermissionError("Patch targets another lane")
        base = self._git("rev-parse", "refs/heads/main").strip().decode()
        if self._git("show", f"{base}:{patch.path}") != patch.before or patch.before == patch.after:
            raise PermissionError("Patch is stale or empty")

        existing = subprocess.run(["git", "--git-dir", str(self.repo), "show-ref", "--verify",
                                   "--hash", f"refs/heads/{branch}"], capture_output=True, timeout=10)
        if existing.returncode == 0:
            commit = existing.stdout.strip().decode()
        else:
            blob = self._git("hash-object", "-w", "--stdin", data=patch.after).strip().decode()
            tree = self._replace_blob(base, PurePosixPath(patch.path).parts, blob)
            commit = self._git("-c", "user.name=SRE Bench", "-c", "user.email=bench@example.invalid",
                               "commit-tree", tree, "-p", base, "-m", "Apply approved lane remediation").strip().decode()
            self._git("update-ref", f"refs/heads/{branch}", commit, "0" * len(base))
        changed = self._git("diff", "--name-only", "-z", base, commit).split(b"\0")
        if changed != [patch.path.encode(), b""] or self._git("show", f"{commit}:{patch.path}") != patch.after:
            raise RuntimeError("Existing branch differs from the approved patch")
        return {"repository": repo, "branch": branch, "commit": commit, "base_commit": base, "draft_pr": None}

    def _replace_blob(self, root, parts, blob):
        records = self._git("ls-tree", "-z", root).split(b"\0")
        for i, entry in enumerate(records):
            if not entry:
                continue
            metadata, name = entry.split(b"\t", 1)
            mode, kind, object_id = metadata.split(b" ")
            if name != parts[0].encode():
                continue
            if len(parts) == 1 and (kind != b"blob" or mode != b"100644"):
                raise PermissionError("Draft target must be a regular Git blob")
            replacement = self._replace_blob(object_id.decode(), parts[1:], blob) if len(parts) > 1 else blob
            records[i] = b" ".join((mode, kind, replacement.encode())) + b"\t" + name
            return self._git("mktree", "-z", data=b"\0".join(records)).strip().decode()
        raise PermissionError("Sandbox patch path was not found")
