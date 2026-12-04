"""Read only the synthetic receipts needed by this lane's verifier."""
import json
import re

from .deploy import command

TRACE_ID = re.compile(r"6546560[ab][0-9a-f]{24}")
GENERATION = re.compile(r"[0-9a-f]{32}")
READ_RECEIPTS = """
import json, sqlite3, sys

traces, generation = json.loads(sys.argv[1])
with sqlite3.connect("file:/data/payment.sqlite3?mode=ro", uri=True, timeout=2) as db:
    if generation:
        for tenant in ("6546560a", "6546560b"):
            prefix = tenant + generation[:8]
            if db.execute("SELECT 1 FROM payments WHERE trace_id >= ? AND trace_id < ? LIMIT 1",
                          (prefix, prefix + "g")).fetchone():
                print("true")
                break
        else:
            print("false")
    else:
        found = []
        for offset in range(0, len(traces), 500):
            batch = traces[offset:offset + 500]
            markers = ",".join("?" for _ in batch)
            found.extend(trace for trace, in db.execute(
                f"SELECT trace_id FROM payments WHERE trace_id IN ({markers})", batch))
        print(json.dumps(found))
"""


def read_receipts(client, lane, traces=(), *, generation=None):
    traces = sorted(set(traces))
    if len(traces) > 1500 or any(TRACE_ID.fullmatch(trace) is None for trace in traces) or (
        generation is not None and (traces or GENERATION.fullmatch(generation) is None)
    ):
        raise ValueError("Receipt query is outside the synthetic generation")
    owner = command(client, lane, [
        "get", "deployment", "payment-mock", "-o",
        'jsonpath={.metadata.labels.sre-bench}{"|"}{.metadata.labels.sre-bench-card}{"|"}'
        '{.metadata.labels.sre-bench-lane}{"|"}{.spec.template.spec.containers[*].name}',
    ])
    if owner != f"true|k656|{lane.name}|payment-mock":
        raise PermissionError("Unexpected K656 payment fixture")
    return json.loads(command(client, lane, [
        "exec", "deploy/payment-mock", "--", "python", "-c", READ_RECEIPTS,
        json.dumps([traces, generation]),
    ]))
