"""Source pins and checks for immutable product images."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

SOURCES = {
    "opensre": ("https://github.com/Tracer-Cloud/opensre.git", "214e4a4c6d4756092687378dd41b7841398bf0ad"),
    "nuphos-claude": ("https://github.com/nuphos/nuphos.git", "3575b08463fda1ab1a8daad7a272fd30b32ce464"),
    "signoz-agent": ("https://github.com/SigNoz/signoz-mcp-server.git", "bfa8835ed77fa774b8dd55fb72775604d2620749"),
    "holmesgpt": ("https://github.com/HolmesGPT/holmesgpt.git", "b213f8741f4eee52b5f1a25ef93ab160931c560c"),
}
VERSIONS = {
    "opensre": {"opensre": "0.1"},
    "nuphos-claude": {"@agentclientprotocol/claude-agent-acp": "0.74.0", "@anthropic-ai/claude-agent-sdk": "0.3.336"},
    "signoz-agent": {"go": "go1.26.11"},
    "holmesgpt": {"holmesgpt": "0.0.0"},
}
ENTRIES = {
    "opensre": ("venv/bin/opensre",),
    "nuphos-claude": ("bin/node", "acp/node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js"),
    "signoz-agent": ("bin/signoz-mcp-server",),
    "holmesgpt": ("venv/bin/python",),
}
ARTIFACTS = {
    **ENTRIES,
    "nuphos-claude": (*ENTRIES["nuphos-claude"], "bin/claude",
                     "acp/node_modules/@agentclientprotocol/claude-agent-acp/dist/acp-agent.js"),
    "holmesgpt": ("venv/lib/python3.13/site-packages/holmes/config.py", "../runner/demo_products/holmes_entry.py"),
}
ROOT = Path("/opt/product")


def verify_identity(product, identity):
    if (not isinstance(identity, dict) or set(identity) != {"product", "commit", "versions", "sha256"}
            or identity["product"] != product or identity["commit"] != SOURCES[product][1]
            or identity["versions"] != VERSIONS[product] or not isinstance(identity["sha256"], dict)
            or identity["sha256"].keys() != set(ARTIFACTS[product])
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in identity["sha256"].values())):
        raise ValueError("Unexpected product runtime identity")


def output(*args):
    return subprocess.check_output(args, text=True, timeout=10).strip()


def package_versions(product, *, signoz_go=None, root=ROOT):
    if product == "signoz-agent":
        # A minimal Go image need not ship the toolchain. Its binary hash covers the build info.
        return {"go": signoz_go}
    if product == "nuphos-claude":
        modules = root / "acp/node_modules"
        return {name: json.loads((modules / name / "package.json").read_text())["version"]
                for name in VERSIONS[product]}
    return {name: output(root / "venv/bin/python", "-I", "-c",
                         "from importlib.metadata import version; import sys; print(version(sys.argv[1]))", name)
            for name in VERSIONS[product]}


def fingerprints(product, root=ROOT):
    hashes = {}
    for path in ARTIFACTS[product]:
        with (root / path).open("rb") as artifact:
            hashes[path] = hashlib.file_digest(artifact, "sha256").hexdigest()
    return hashes


def build_identity(product, source, root=ROOT):
    commit = output("git", "-C", source, "rev-parse", "HEAD")
    go_version = None
    if product == "signoz-agent":
        info, *settings = output("go", "version", "-m", root / ENTRIES[product][0]).splitlines()
        go_version = info.split()[-1]
        if not any(line.strip() == f"build\tvcs.revision={commit}" for line in settings):
            raise ValueError("SigNoz binary was built from another revision")
    identity = {"product": product, "commit": commit, "versions": package_versions(product, signoz_go=go_version, root=root),
                "sha256": fingerprints(product, root)}
    verify_identity(product, identity)
    return identity


def installed(root=ROOT):
    identity = json.loads((root / "identity.json").read_text())
    product = identity["product"]
    verify_identity(product, identity)
    if (identity["versions"] != package_versions(product, signoz_go=identity["versions"].get("go"), root=root)
            or identity["sha256"] != fingerprints(product, root)):
        raise ValueError("Installed product does not match its build identity")
    return identity, [str(root / entry) for entry in ENTRIES[product]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("product", choices=SOURCES)
    parser.add_argument("source", nargs="?")
    args = parser.parse_args()
    if args.source:
        (ROOT / "identity.json").write_text(json.dumps(build_identity(args.product, args.source)) + "\n")
    else:
        print(*SOURCES[args.product])


if __name__ == "__main__":
    main()
