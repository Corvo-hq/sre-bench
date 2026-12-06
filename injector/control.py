"""Fault profile submission for owned, preprovisioned synthetic lanes."""
from copy import deepcopy
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import subprocess
from typing import Protocol

from .fence import run_write
from .profile import decode_profile, encode_profile

PROJECT = "corvo-qa"
CONTROL = "sre-bench-runtime-state"
OBSERVATIONS = "sre-bench-observations"
LANE_LABEL = "sre-bench-lane"
MANAGED_LABEL = "sre-bench"
CARD_LABEL = "sre-bench-card"
CONTEXT_PREFIX = "gke_corvo-qa_"
PROFILE_KEY = "profile.json"
IMAGE_REF = re.compile(r"[^\s@]+@sha256:[a-f0-9]{64}")


@dataclass(frozen=True)
class Lane:
    name: str

    def __post_init__(self):
        if re.fullmatch(r"lane-[a-z0-9](?:[a-z0-9-]{0,23}[a-z0-9])?", self.name) is None:
            raise ValueError("Expected a provisioned lane name beginning with lane-")

    @property
    def namespace(self) -> str:
        return f"sre-bench-{self.name}"


@dataclass(frozen=True)
class ImageAttestation:
    image: str
    built: bool
    healthy_smoke: bool

    def validate(self):
        if IMAGE_REF.fullmatch(self.image) is None or not self.built or not self.healthy_smoke:
            raise ValueError("A built digest with a successful healthy-traffic smoke is required")


def attest_baseline(images, event):
    """Bind every immutable digest to the same completed healthy run baseline."""
    start, end = event.get("start"), event.get("confirmed_at")
    if (not images or event.get("variant_images") != images
            or not all(type(stamp) in (int, float) and math.isfinite(stamp) for stamp in (start, end))
            or end - start < 600):
        raise ValueError("The exact staged images need a verified 600-second baseline")
    attestations = {workload: ImageAttestation(digest, True, True) for workload, digest in images.items()}
    for attestation in attestations.values():
        attestation.validate()
    return attestations


class ControlStore(Protocol):
    def read(self, lane: Lane) -> tuple[str, dict | None]: ...
    def replace(self, lane: Lane, revision: str, profile: dict | None) -> None: ...


class FaultDriver(Protocol):
    def inject(self, lane: Lane, run_id: str, intensity: int) -> None: ...
    def restore(self, lane: Lane, run_id: str) -> None: ...


class Injector:
    def __init__(self, store: ControlStore, catalog: dict, drivers: dict[str, FaultDriver] | None = None):
        self.store = store
        self.catalog = catalog
        self.drivers = dict(drivers or {})

    def inject(self, lane: Lane, run_id: str, fault_id: str, condition: str, intensity: int,
               attestation: ImageAttestation | dict[str, ImageAttestation] | None = None, *, traffic="steady", phase="early") -> None:
        entry = self.catalog[fault_id]
        variants = entry["variants"]
        if (condition not in variants["conditions"] or type(intensity) is not int
                or intensity not in variants["intensity"] or traffic not in variants["traffic"]
                or phase not in variants["phases"]):
            raise ValueError("Variant is outside the catalog")
        spec = entry["inject"]
        profile = {
            "run_id": run_id,
            "profile": spec["profile"],
            "target": spec["target"],
            "condition": condition,
            "intensity": intensity,
            "traffic": traffic,
            "phase": phase,
        }
        if spec["requires_image_smoke"]:
            if attestation is None:
                raise ValueError("Missing image attestation")
        if isinstance(attestation, dict):
            if not attestation:
                raise ValueError("Missing workload image attestations")
            for proof in attestation.values():
                proof.validate()
            profile["images"] = {workload: proof.image for workload, proof in attestation.items()}
        elif attestation is not None:
            attestation.validate()
            profile["image"] = attestation.image

        driver = self.drivers.get(spec["profile"])
        if driver:
            profile["executor"] = "runner"
        revision, active = self.store.read(lane)
        if active is not None and active != profile:
            raise RuntimeError("A different fault profile already owns this lane")
        if active is None:
            self.store.replace(lane, revision, profile)
        if driver:
            driver.inject(lane, run_id, intensity)

    def restore(self, lane: Lane, run_id: str) -> None:
        revision, active = self.store.read(lane)
        if active is None:
            return
        if active["run_id"] != run_id:
            raise RuntimeError("Cannot clear another run's profile")
        if active.get("executor") == "runner":
            driver = self.drivers.get(active["profile"])
            if driver is None:
                raise RuntimeError("The fault driver is required to restore its profile")
            driver.restore(lane, run_id)
        self.store.replace(lane, revision, None)


class MemoryControl:
    """Versioned fixture store for integration tests."""
    def __init__(self):
        self.records = {}

    def read(self, lane: Lane) -> tuple[str, dict | None]:
        revision, profile = self.records.get(lane, (0, None))
        return str(revision), deepcopy(profile)

    def replace(self, lane: Lane, revision: str, profile: dict | None) -> None:
        current, _ = self.read(lane)
        if current != revision:
            raise RuntimeError("Control revision changed")
        self.records[lane] = int(revision) + 1, deepcopy(profile)


class KubeConfigMaps:
    """Use a dedicated, explicitly selected context and fixed ConfigMap names."""
    def __init__(self, kubeconfig: Path, context: str, *, writable: bool = False):
        if not kubeconfig.is_absolute() or not (
            context.startswith(CONTEXT_PREFIX) and context.endswith("_sre-bench-k656")
        ):
            raise ValueError(f"An absolute kubeconfig and explicit {PROJECT} context are required")
        self.command = ["kubectl", "--kubeconfig", str(kubeconfig), "--context", context,
                        "--request-timeout=15s"]
        self.writable = writable
        self.profile_format = os.environ.get("SRE_BENCH_PROFILE_FORMAT", "legacy")
        if self.profile_format not in {"legacy", "opaque-v1"}:
            raise ValueError("Unknown lane profile format")

    def _call(self, lane: Lane, args: list[str], payload: dict | None = None) -> dict:
        argv = [*self.command, "--namespace", lane.namespace, *args]
        if args[0] == "get":
            result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        else:
            result = run_write(lane, argv, input=json.dumps(payload) if payload is not None else None, timeout=20)
        if result.returncode:
            raise RuntimeError("Lane ConfigMap operation failed")
        return json.loads(result.stdout)

    def _get(self, lane: Lane, name: str) -> dict:
        args = ["get", "configmap", name, "-o", "json"]
        try:
            obj = self._call(lane, args)
        except subprocess.TimeoutExpired:
            obj = self._call(lane, args)
        metadata = obj["metadata"]
        labels = metadata.get("labels", {})
        if (metadata["namespace"], metadata["name"]) != (lane.namespace, name) or (
            labels.get(LANE_LABEL), labels.get(MANAGED_LABEL), labels.get(CARD_LABEL)
        ) != (lane.name, "true", "k656"):
            raise RuntimeError("ConfigMap is outside the managed lane")
        return obj

    def read(self, lane: Lane) -> tuple[str, dict | None]:
        obj = self._get(lane, CONTROL)
        profile = json.loads(obj.get("data", {}).get(PROFILE_KEY, "null"))
        return obj["metadata"]["resourceVersion"], decode_profile(profile)

    def replace(self, lane: Lane, revision: str, profile: dict | None) -> None:
        if not self.writable:
            raise PermissionError("This kubeconfig client is read-only")
        obj = self._get(lane, CONTROL)
        if obj["metadata"]["resourceVersion"] != revision:
            raise RuntimeError("Control revision changed")
        payload = encode_profile(profile) if self.profile_format == "opaque-v1" else profile
        obj.setdefault("data", {})[PROFILE_KEY] = json.dumps(payload, sort_keys=True)
        self._call(lane, ["replace", "-f", "-", "-o", "json"], obj)

    def observations(self, lane: Lane) -> list[dict]:
        return json.loads(self._get(lane, OBSERVATIONS)["data"]["windows.json"])
