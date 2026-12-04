"""Seeded case and product ordering for fully paired benchmark runs."""
from itertools import groupby
import random

from .adapters import ADAPTERS


def case_order(cases, seed):
    rng = random.Random(seed)
    stratum = lambda case: (case["category"], case["difficulty"], case["condition"])
    strata = []
    for _, group in groupby(sorted(cases, key=lambda case: (stratum(case), case["id"])), key=stratum):
        block = list(group)
        rng.shuffle(block)
        strata.append(block)
    while strata:
        rng.shuffle(strata)
        for block in strata:
            yield block.pop()
        strata = [block for block in strata if block]


def runs(cases, lanes, seed, pilot=False):
    lanes = tuple(lanes)
    if not lanes or len(set(lanes)) != len(lanes):
        raise ValueError("Schedule requires unique, provisioned lanes")
    products = list(ADAPTERS)
    rng = random.Random(seed)
    rng.shuffle(products)
    for index, case in enumerate(case_order(cases, seed)):
        if case["fault_id"]:
            yield case["id"], "oracle", None, 1, lanes[index % len(lanes)]
        for track in ("common", "native"):
            repeats = range(1, 3) if track == "common" and case["fault_id"] and not pilot else (1,)
            offset = index % len(products)
            order = products[offset:] + products[:offset]
            if track == "native":
                order = order[::-1]
            for repeat in repeats:
                for slot, product in enumerate(order):
                    lane = lanes[index % len(lanes)] if track == "common" else lanes[(index + slot) % len(lanes)]
                    yield case["id"], track, product, repeat, lane
