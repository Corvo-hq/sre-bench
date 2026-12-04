"""Read and validate the public mechanism catalog."""
from collections import Counter
import json
from pathlib import Path

from jsonschema import Draft202012Validator

DIRECTORY = Path(__file__).resolve().parent
CATEGORIES = dict(zip("CRNDTVKI", (
    "configuration", "resources", "network", "dependency", "data", "deployment",
    "cascade", "intermittent",
)))


def load_catalog(path: Path = DIRECTORY / "mechanisms.json") -> dict:
    schema = json.loads((DIRECTORY / "schema.json").read_text())
    data = json.loads(path.read_text())
    Draft202012Validator(schema).validate(data)
    entries = data["mechanisms"]
    if len({entry["inject"]["profile"] for entry in entries}) != 36:
        raise ValueError("Fault profiles must be unique")
    if [int(entry["id"][1:]) for entry in entries] != list(range(1, 37)):
        raise ValueError("Mechanisms must have ascending, contiguous IDs")
    if any(CATEGORIES[entry["id"][0]] != entry["category"] for entry in entries):
        raise ValueError("Mechanism ID and category disagree")
    if Counter(entry["category"] for entry in entries if entry["pilot"]) != dict.fromkeys(
        CATEGORIES.values(), 2
    ):
        raise ValueError("The pilot must contain two mechanisms in each category")
    return {entry["id"]: entry for entry in entries}


if __name__ == "__main__":
    catalog = load_catalog()
    print(f"Validated {len(catalog)} mechanisms and {sum(e['pilot'] for e in catalog.values())} pilot entries")
