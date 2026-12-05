#!/usr/bin/env python3
"""Project the pinned public mechanisms and private holdout into a demo catalogue."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile


def mechanics(row):
    fault = row["inject"]
    return f"{fault['target']} · " + " ".join(fault["steps"])


def project(public_bytes, suite):
    if suite["catalog_sha256"] != hashlib.sha256(public_bytes).hexdigest():
        raise ValueError("Holdout catalogue digest does not match the public mechanisms")
    public = json.loads(public_bytes)
    if public["version"] != 1 or suite["version"] != 1:
        raise ValueError("Unsupported catalogue version")
    mechanisms = {row["id"]: row for row in public["mechanisms"]}
    cases = [{
        "id": ident,
        "dataset": "public",
        "title": row["title"],
        "description": row["verifier"]["check"],
        "injection": mechanics(row),
        "signals": row["verifier"]["signals"],
        "qualification": "mechanism",
    } for ident, row in mechanisms.items()]
    for group, count in (("formal", 432), ("replacement", 144)):
        if len(suite[group]) != count:
            raise ValueError(f"Expected {count} cases in {group}")
        for row in suite[group]:
            mechanism = mechanisms[row["fault_id"]]
            variant = mechanism["variants"]
            cases.append({
                "id": row["id"],
                "dataset": group,
                "title": mechanism["title"],
                "description": row["symptoms"],
                "injection": f"{mechanics(mechanism)} {row['condition']} · {row['intensity']} {variant['intensity_unit']} · {row['traffic']} · {row['phase']}",
                "signals": mechanism["verifier"]["signals"],
                "qualification": row["qualification"],
            })
    if len({row["id"] for row in cases}) != len(cases):
        raise ValueError("Demo case IDs must be unique")
    return {"version": 1, "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mechanisms", type=Path, required=True)
    parser.add_argument("--holdout-repo", type=Path, required=True)
    parser.add_argument("--holdout-ref", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.holdout_ref):
        parser.error("Use an exact Git commit for the private holdout")
    try:
        suite_bytes = subprocess.run(
            ["git", "-C", str(args.holdout_repo), "show", f"{args.holdout_ref}:suite.json"],
            capture_output=True, check=True,
        ).stdout
        document = project(args.mechanisms.read_bytes(), json.loads(suite_bytes))
        payload = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
        if len(payload) > 900_000:
            raise ValueError("Projected data exceeds the demo Secret upload limit")
        with NamedTemporaryFile(dir=args.output.parent, delete=False) as output:
            path = Path(output.name)
            output.write(payload)
        path.replace(args.output)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "Could not generate the demo catalogue from the selected revisions\n")
    print(f"Projected {len(document['cases'])} demo entries")


if __name__ == "__main__":
    main()
