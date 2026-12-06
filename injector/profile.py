"""Versioned wire identifiers for profiles stored in a lane ConfigMap."""

from functools import cache
from hashlib import sha256

from catalog.loader import load_catalog


def profile_code(name):
    digest = sha256(("sre-bench-profile-v1:" + name).encode()).hexdigest()
    return f"p1-{digest[:16]}"


@cache
def names_by_code():
    names = [entry["inject"]["profile"] for entry in load_catalog().values()]
    registry = {profile_code(name): name for name in names}
    if len(registry) != len(names):
        raise RuntimeError("Profile codes must be unique")
    return registry


def encode_profile(profile):
    if profile is None:
        return None
    code = profile_code(profile["profile"])
    if code not in names_by_code():
        raise ValueError("Unknown lane profile")
    return profile | {"profile": code}


def decode_profile(profile):
    if profile is None or not profile["profile"].startswith("p1-"):
        return profile
    name = names_by_code().get(profile["profile"])
    if name is None:
        raise ValueError("Unknown lane profile code")
    return profile | {"profile": name}
