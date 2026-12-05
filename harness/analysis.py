"""Analyze first-repeat common-track outcomes at the mechanism level."""
import argparse
from collections import defaultdict
import csv
from itertools import combinations
import json
import math
import random
from statistics import mean, stdev

from scipy.stats import t as student


def wilson(successes: int, total: int, confidence=0.95) -> tuple[float, float] | None:
    if not 0 <= successes <= total:
        raise ValueError("Invalid proportion")
    if total == 0:
        return None
    from scipy.stats import norm

    z = norm.ppf((1 + confidence) / 2)
    p = successes / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return max(0.0, float(center - half)), min(1.0, float(center + half))


def paired_t(differences: list[float], confidence=0.95) -> dict:
    n = len(differences)
    if n < 2:
        raise ValueError("Comparison needs at least two Mechanism blocks")
    estimate = mean(differences)
    se = stdev(differences) / math.sqrt(n)
    if se == 0:
        # A degenerate pilot sample provides no estimate of within-block variability.
        return {"difference": estimate, "p": 1.0 if estimate == 0 else None,
                "ci": [estimate, estimate], "df": n - 1, "degenerate": True}
    critical = float(student.ppf((1 + confidence) / 2, n - 1))
    return {"difference": estimate, "p": float(2 * student.sf(abs(estimate / se), n - 1)),
            "ci": [max(-1, estimate - critical * se), min(1, estimate + critical * se)], "df": n - 1,
            "degenerate": False}


def holm(p_values: list[float | None]) -> list[float | None]:
    adjusted = [None] * len(p_values)
    upper = 0.0
    for rank, (index, p_value) in enumerate(sorted(
        ((i, p) for i, p in enumerate(p_values) if p is not None), key=lambda pair: pair[1]
    )):
        upper = max(upper, min(1.0, p_value * (len(p_values) - rank)))
        adjusted[index] = upper
    return adjusted


def bootstrap(blocks: list[float], draws: int, seed: int) -> list[float]:
    if not blocks or draws < 100:
        raise ValueError("Bootstrap requires blocks and at least 100 draws")
    rng = random.Random(seed)
    estimates = sorted(mean(rng.choices(blocks, k=len(blocks))) for _ in range(draws))
    return [estimates[int(0.025 * (draws - 1))], estimates[math.ceil(0.975 * (draws - 1))]]


def cohen_kappa(ratings: list[tuple[str, str]]) -> float | None:
    if not ratings:
        return None
    categories = {label for pair in ratings for label in pair}
    n = len(ratings)
    observed = sum(left == right for left, right in ratings) / n
    expected = sum(sum(left == label for left, _ in ratings) * sum(right == label for _, right in ratings)
                   for label in categories) / (n * n)
    return (observed - expected) / (1 - expected) if expected < 1 else None


def time_to_event(samples: list[tuple[float, bool]], horizon: float) -> dict:
    if horizon <= 0 or not samples or any(not 0 <= stamp <= horizon for stamp, _ in samples):
        raise ValueError("Invalid time-to-event horizon or sample")
    if max(stamp for stamp, _ in samples) < horizon and not all(success for _, success in samples):
        raise ValueError("Cannot estimate the requested horizon with no remaining observations")
    grouped = defaultdict(list)
    for stamp, success in samples:
        grouped[stamp].append(success)
    remaining, survival, area, previous = len(samples), 1.0, 0.0, 0.0
    curve = []
    for stamp, group in sorted(grouped.items()):
        area += (stamp - previous) * survival
        survival *= 1 - sum(group) / remaining
        remaining -= len(group)
        previous = stamp
        curve.append({"seconds": stamp, "cumulative_success": 1 - survival})
    area += (horizon - previous) * survival
    return {"curve": curve, "restricted_mean_seconds": area, "horizon_seconds": horizon}


def primary(rows, draws=4000, seed=0) -> dict:
    pairs = defaultdict(dict)
    products = set()
    for row in rows:
        if row["track"] != "common" or int(row["repeat"]) != 1 or not row["mechanism"]:
            continue
        key = (row["mechanism"], row["case_id"])
        product = row["product"]
        if product in pairs[key]:
            raise ValueError("Duplicate first-repeat result")
        value = row["rca_success"]
        if value not in {"0", "1", "unknown"}:
            raise ValueError("Retain product failures as 0; use unknown for verified infrastructure interruptions")
        pairs[key][product] = None if value == "unknown" else int(value)
        products.add(product)
    if len(products) != 4 or any(set(pair) != products for pair in pairs.values()):
        raise ValueError("Primary analysis requires the same four products for every case")
    cases = {key: pair for key, pair in pairs.items() if None not in pair.values()}
    if not cases:
        raise ValueError("No fully paired cases")
    comparisons = []
    product_pairs = list(combinations(sorted(products), 2))
    for left, right in product_pairs:
        blocks = defaultdict(list)
        for (mechanism, _), results in cases.items():
            blocks[mechanism].append(results[left] - results[right])
        observation = [mean(blocks[mechanism]) for mechanism in sorted(blocks)]
        report = paired_t(observation)
        adjusted = paired_t(observation, 1 - 0.05 / len(product_pairs))
        comparisons.append({
            "left": left, "right": right, **report, "bonferroni_ci": adjusted["ci"],
            "block_bootstrap_ci": bootstrap(observation, draws, seed), "n_blocks": len(observation),
        })
    for comparison, p in zip(comparisons, holm([row["p"] for row in comparisons])):
        comparison["holm_p"] = p
    return {
        "paired_cases": len(cases),
        "excluded_verified_interruptions": [
            {"mechanism": mechanism, "case_id": case_id} for mechanism, case_id in sorted(pairs.keys() - cases.keys())
        ],
        "products": {product: {
            "denominator": len(cases), "successes": sum(case[product] for case in cases.values()),
            "wilson_ci": wilson(sum(case[product] for case in cases.values()), len(cases)),
        } for product in sorted(products)},
        "comparisons": comparisons,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_csv", type=argparse.FileType())
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--bootstrap-draws", type=int, default=4000)
    args = parser.parse_args()
    print(json.dumps(primary(csv.DictReader(args.results_csv), args.bootstrap_draws, args.seed), indent=2))


if __name__ == "__main__":
    main()
